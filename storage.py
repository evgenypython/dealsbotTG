# -*- coding: utf-8 -*-
"""storage.py — SQLite-хранилище бота скидок: пользователи, подписки, отслеживаемые
запросы, кэш сделок и дедупликация отправленного."""
import hashlib
import os
import sqlite3
import time

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deals.db")

_CONN = None


def _conn() -> sqlite3.Connection:
    global _CONN
    if _CONN is None:
        _CONN = sqlite3.connect(DB_PATH, check_same_thread=False)
        _CONN.row_factory = sqlite3.Row
    return _CONN


def init_db():
    c = _conn()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS subs (
            user_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            PRIMARY KEY (user_id, source)
        );
        CREATE TABLE IF NOT EXISTS watches (
            user_id INTEGER NOT NULL,
            query TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, query)
        );
        CREATE TABLE IF NOT EXISTS seen (
            user_id INTEGER NOT NULL,
            uid TEXT NOT NULL,
            sent_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, uid)
        );
        CREATE TABLE IF NOT EXISTS settings (
            user_id INTEGER PRIMARY KEY,
            min_discount INTEGER NOT NULL DEFAULT 15
        );
        CREATE TABLE IF NOT EXISTS cache (
            uid TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            price REAL,
            old_price REAL,
            discount INTEGER,
            currency TEXT,
            image TEXT,
            fetched_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS promos (
            uid TEXT PRIMARY KEY,
            shop_key TEXT NOT NULL,
            shop_title TEXT NOT NULL,
            title TEXT NOT NULL,
            code TEXT NOT NULL,
            discount TEXT,
            description TEXT,
            url TEXT,
            expires_at INTEGER DEFAULT 0,
            first_seen INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS promo_seen (
            user_id INTEGER NOT NULL,
            uid TEXT NOT NULL,
            sent_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, uid)
        );
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY,
            added_by INTEGER,
            added_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            event TEXT NOT NULL,
            detail TEXT,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS product_views (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            uid TEXT NOT NULL,
            source TEXT,
            title TEXT,
            url TEXT,
            shown_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS link_tokens (
            token TEXT PRIMARY KEY,
            uid TEXT,
            source TEXT,
            title TEXT,
            url TEXT,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS link_clicks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token TEXT,
            uid TEXT,
            source TEXT,
            title TEXT,
            url TEXT,
            clicked_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS store_clicks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            clicked_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS donations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            currency TEXT NOT NULL DEFAULT 'XTR',
            payload TEXT,
            charge_id TEXT UNIQUE,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chat_messages (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            user_id INTEGER,
            kind TEXT DEFAULT 'bot',
            created_at INTEGER NOT NULL,
            PRIMARY KEY (chat_id, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_events_time ON events(created_at);
        CREATE INDEX IF NOT EXISTS idx_views_time ON product_views(shown_at);
        CREATE INDEX IF NOT EXISTS idx_link_clicks_time ON link_clicks(clicked_at);
        CREATE INDEX IF NOT EXISTS idx_donations_time ON donations(created_at);
        """
    )
    c.commit()


def ensure_user(user_id: int):
    c = _conn()
    c.execute("INSERT OR IGNORE INTO users(user_id, created_at) VALUES (?, ?)",
              (user_id, int(time.time())))
    c.execute("INSERT OR IGNORE INTO settings(user_id, min_discount) VALUES (?, 15)", (user_id,))
    c.commit()


def all_user_ids() -> list[int]:
    cur = _conn().execute("SELECT user_id FROM users")
    return [r["user_id"] for r in cur.fetchall()]


# ---------------- подписки на магазины ----------------
def get_subs(user_id: int) -> list[str]:
    cur = _conn().execute("SELECT source FROM subs WHERE user_id=?", (user_id,))
    return [r["source"] for r in cur.fetchall()]


def toggle_sub(user_id: int, source: str) -> bool:
    c = _conn()
    cur = c.execute("SELECT 1 FROM subs WHERE user_id=? AND source=?", (user_id, source))
    if cur.fetchone():
        c.execute("DELETE FROM subs WHERE user_id=? AND source=?", (user_id, source))
        c.commit()
        return False
    c.execute("INSERT INTO subs(user_id, source) VALUES (?, ?)", (user_id, source))
    c.commit()
    return True


# ---------------- отслеживаемые запросы ----------------
def get_watches(user_id: int) -> list[str]:
    cur = _conn().execute("SELECT query FROM watches WHERE user_id=? ORDER BY created_at", (user_id,))
    return [r["query"] for r in cur.fetchall()]


def add_watch(user_id: int, query: str) -> bool:
    c = _conn()
    try:
        c.execute("INSERT INTO watches(user_id, query, created_at) VALUES (?, ?, ?)",
                  (user_id, query, int(time.time())))
        c.commit()
        return True
    except sqlite3.IntegrityError:
        c.rollback()
        return False


def remove_watch(user_id: int, query: str) -> bool:
    c = _conn()
    cur = c.execute("DELETE FROM watches WHERE user_id=? AND query=?", (user_id, query))
    c.commit()
    return cur.rowcount > 0


# ---------------- настройки ----------------
def get_min_discount(user_id: int) -> int:
    row = _conn().execute("SELECT min_discount FROM settings WHERE user_id=?", (user_id,)).fetchone()
    return int(row["min_discount"]) if row else 15


def set_min_discount(user_id: int, value: int):
    c = _conn()
    c.execute("INSERT INTO settings(user_id, min_discount) VALUES (?, ?) "
              "ON CONFLICT(user_id) DO UPDATE SET min_discount=excluded.min_discount",
              (user_id, int(value)))
    c.commit()


# ---------------- кэш и дедупликация ----------------
def save_cache(deals):
    c = _conn()
    now = int(time.time())
    c.executemany(
        "INSERT INTO cache(uid, source, title, url, price, old_price, discount, currency, image, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(uid) DO UPDATE SET title=excluded.title, price=excluded.price, "
        "old_price=excluded.old_price, discount=excluded.discount, fetched_at=excluded.fetched_at",
        [(d.uid, d.source, d.title, d.url, d.price, d.old_price, d.discount, d.currency, d.image, now)
         for d in deals],
    )
    c.commit()


def is_seen(user_id: int, uid: str) -> bool:
    row = _conn().execute("SELECT 1 FROM seen WHERE user_id=? AND uid=?", (user_id, uid)).fetchone()
    return row is not None


def mark_seen(user_id: int, uids):
    c = _conn()
    now = int(time.time())
    c.executemany("INSERT OR IGNORE INTO seen(user_id, uid, sent_at) VALUES (?, ?, ?)",
                  [(user_id, u, now) for u in uids])
    c.commit()


def cleanup_seen(days: int = 14):
    c = _conn()
    c.execute("DELETE FROM seen WHERE sent_at < ?", (int(time.time()) - days * 86400,))
    c.execute("DELETE FROM cache WHERE fetched_at < ?", (int(time.time()) - 7 * 86400,))
    c.commit()


# ---------------- промокоды ----------------
def save_promos(promos) -> list:
    """Сохраняет промокоды; возвращает список uid, которых раньше не было."""
    c = _conn()
    now = int(time.time())
    existing = {r["uid"] for r in c.execute("SELECT uid FROM promos").fetchall()}
    new_uids = []
    for p in promos:
        if p.uid not in existing:
            new_uids.append(p.uid)
        c.execute(
            "INSERT INTO promos(uid, shop_key, shop_title, title, code, discount, description, url, "
            "expires_at, first_seen, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(uid) DO UPDATE SET shop_title=excluded.shop_title, title=excluded.title, "
            "code=excluded.code, discount=excluded.discount, description=excluded.description, "
            "url=excluded.url, expires_at=excluded.expires_at, updated_at=excluded.updated_at",
            (p.uid, p.shop_key, p.shop_title, p.title, p.code, p.discount, p.description,
             p.url, p.expires_at, now, now),
        )
    c.commit()
    return new_uids


def promo_count() -> int:
    row = _conn().execute("SELECT COUNT(*) AS n FROM promos").fetchone()
    return int(row["n"]) if row else 0


def get_promos(shop_key: str | None = None, limit: int = 30):
    q = "SELECT * FROM promos"
    args = []
    if shop_key:
        q += " WHERE shop_key=?"
        args.append(shop_key)
    q += " ORDER BY updated_at DESC, rowid DESC LIMIT ?"
    args.append(limit)
    return _conn().execute(q, args).fetchall()


def get_promo_shops():
    return _conn().execute(
        "SELECT shop_key, shop_title, COUNT(*) AS n FROM promos GROUP BY shop_key, shop_title ORDER BY n DESC"
    ).fetchall()


def unseen_promos_for_user(user_id: int):
    return _conn().execute(
        "SELECT p.* FROM promos p WHERE NOT EXISTS "
        "(SELECT 1 FROM promo_seen s WHERE s.user_id=? AND s.uid=p.uid) "
        "ORDER BY p.updated_at DESC",
        (user_id,),
    ).fetchall()


def mark_promos_seen(user_id: int, uids):
    c = _conn()
    now = int(time.time())
    c.executemany("INSERT OR IGNORE INTO promo_seen(user_id, uid, sent_at) VALUES (?, ?, ?)",
                  [(user_id, u, now) for u in uids])
    c.commit()


def cleanup_promos(days: int = 30):
    c = _conn()
    now = int(time.time())
    cutoff = now - days * 86400
    c.execute(
        "DELETE FROM promo_seen WHERE uid IN "
        "(SELECT uid FROM promos WHERE expires_at > 0 AND expires_at < ?)",
        (now,),
    )
    c.execute("DELETE FROM promos WHERE expires_at > 0 AND expires_at < ?", (now,))
    c.execute("DELETE FROM promo_seen WHERE sent_at < ?", (cutoff,))
    c.commit()


def get_meta(key: str, default: str | None = None):
    row = _conn().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(key: str, value: str):
    c = _conn()
    c.execute("INSERT INTO meta(key, value) VALUES (?, ?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    c.commit()


# ---------------- админы и аналитика ----------------
def ensure_admin(user_id: int, added_by: int = 0):
    c = _conn()
    c.execute("INSERT OR IGNORE INTO admins(user_id, added_by, added_at) VALUES (?, ?, ?)",
              (int(user_id), int(added_by), int(time.time())))
    c.commit()


def add_admin(user_id: int, added_by: int) -> bool:
    c = _conn()
    try:
        c.execute("INSERT INTO admins(user_id, added_by, added_at) VALUES (?, ?, ?)",
                  (int(user_id), int(added_by), int(time.time())))
        c.commit()
        return True
    except sqlite3.IntegrityError:
        c.rollback()
        return False


def remove_admin(user_id: int) -> bool:
    c = _conn()
    cur = c.execute("DELETE FROM admins WHERE user_id=?", (int(user_id),))
    c.commit()
    return cur.rowcount > 0


def is_admin(user_id: int) -> bool:
    row = _conn().execute("SELECT 1 FROM admins WHERE user_id=?", (int(user_id),)).fetchone()
    return row is not None


def list_admins() -> list[int]:
    cur = _conn().execute("SELECT user_id FROM admins ORDER BY added_at, user_id")
    return [r["user_id"] for r in cur.fetchall()]


def log_event(user_id: int, event: str, detail: str | None = None):
    c = _conn()
    c.execute("INSERT INTO events(user_id, event, detail, created_at) VALUES (?, ?, ?, ?)",
              (int(user_id), event, detail, int(time.time())))
    c.commit()


def link_token(uid: str, url: str) -> str:
    return hashlib.sha1(f"{uid}|{url}".encode("utf-8")).hexdigest()[:20]


def register_links(deals):
    if not deals:
        return
    c = _conn()
    now = int(time.time())
    c.executemany(
        "INSERT INTO link_tokens(token, uid, source, title, url, created_at) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(token) DO UPDATE SET source=excluded.source, title=excluded.title, url=excluded.url",
        [(link_token(d.uid, d.url), d.uid, d.source, d.title, d.url, now) for d in deals],
    )
    c.commit()


def get_link(token: str):
    return _conn().execute("SELECT * FROM link_tokens WHERE token=?", (token,)).fetchone()


def log_product_views(user_id: int, deals):
    if not deals:
        return
    c = _conn()
    now = int(time.time())
    c.executemany(
        "INSERT INTO product_views(user_id, uid, source, title, url, shown_at) VALUES (?, ?, ?, ?, ?, ?)",
        [(int(user_id), d.uid, d.source, d.title, d.url, now) for d in deals],
    )
    c.commit()


def log_link_click(user_id: int, token: str | None = None, link=None) -> bool:
    c = _conn()
    if link is None and token:
        link = c.execute("SELECT * FROM link_tokens WHERE token=?", (token,)).fetchone()
    if not link:
        return False
    c.execute(
        "INSERT INTO link_clicks(user_id, token, uid, source, title, url, clicked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (int(user_id), token, link["uid"], link["source"], link["title"], link["url"], int(time.time())),
    )
    c.commit()
    return True


def log_store_click(user_id: int, source: str):
    c = _conn()
    c.execute("INSERT INTO store_clicks(user_id, source, clicked_at) VALUES (?, ?, ?)",
              (int(user_id), source, int(time.time())))
    c.commit()


def add_donation(user_id: int, amount: int, currency: str = "XTR",
                 payload: str | None = None, charge_id: str | None = None) -> bool:
    c = _conn()
    cur = c.execute(
        "INSERT OR IGNORE INTO donations(user_id, amount, currency, payload, charge_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (int(user_id), int(amount), currency or "XTR", payload, charge_id, int(time.time())),
    )
    c.commit()
    return cur.rowcount > 0


def donation_stats(days: int = 7) -> dict:
    c = _conn()
    days = max(1, int(days))
    since = int(time.time()) - days * 86400

    def one(sql: str, args=()):
        row = c.execute(sql, args).fetchone()
        return row[0] if row else 0

    return {
        "stars": int(one(
            "SELECT COALESCE(SUM(amount),0) FROM donations WHERE currency='XTR' AND created_at >= ?",
            (since,))),
        "count": int(one(
            "SELECT COUNT(*) FROM donations WHERE currency='XTR' AND created_at >= ?",
            (since,))),
        "donors": int(one(
            "SELECT COUNT(DISTINCT user_id) FROM donations WHERE currency='XTR' AND created_at >= ?",
            (since,))),
        "stars_total": int(one(
            "SELECT COALESCE(SUM(amount),0) FROM donations WHERE currency='XTR'")),
        "count_total": int(one(
            "SELECT COUNT(*) FROM donations WHERE currency='XTR'")),
        "donors_total": int(one(
            "SELECT COUNT(DISTINCT user_id) FROM donations WHERE currency='XTR'")),
        "top_donors": [dict(r) for r in c.execute(
            "SELECT user_id, SUM(amount) AS stars, COUNT(*) AS n FROM donations "
            "WHERE currency='XTR' GROUP BY user_id ORDER BY stars DESC, user_id LIMIT 5"
        ).fetchall()],
    }


def admin_stats(days: int = 7) -> dict:
    c = _conn()
    now = int(time.time())
    days = max(1, int(days))
    since = now - days * 86400

    def one(sql: str, args=()):
        row = c.execute(sql, args).fetchone()
        return row[0] if row else 0

    activity_union = (
        "SELECT user_id, created_at AS ts FROM events WHERE created_at >= ? "
        "UNION ALL SELECT user_id, clicked_at FROM link_clicks WHERE clicked_at >= ? "
        "UNION ALL SELECT user_id, clicked_at FROM store_clicks WHERE clicked_at >= ? "
        "UNION ALL SELECT user_id, shown_at FROM product_views WHERE shown_at >= ?"
    )
    activity_args = (since, since, since, since)

    total_users = one("SELECT COUNT(*) FROM users")
    new_users = one("SELECT COUNT(*) FROM users WHERE created_at >= ?", (since,))
    active_users = one(f"SELECT COUNT(DISTINCT user_id) FROM ({activity_union})", activity_args)
    repeat_users = one(
        "SELECT COUNT(*) FROM ("
        "SELECT user_id FROM ("
        f"  SELECT user_id, date(ts, 'unixepoch', 'localtime') AS d FROM ({activity_union})"
        ") GROUP BY user_id HAVING COUNT(DISTINCT d) >= 2)",
        activity_args,
    )
    starts_period = one("SELECT COUNT(*) FROM events WHERE event='start' AND created_at >= ?", (since,))
    starts_total = one("SELECT COUNT(*) FROM events WHERE event='start'")
    searches = one("SELECT COUNT(*) FROM events WHERE event='search' AND created_at >= ?", (since,))
    category_views = one("SELECT COUNT(*) FROM events WHERE event='category_view' AND created_at >= ?", (since,))
    views = one("SELECT COUNT(*) FROM product_views WHERE shown_at >= ?", (since,))
    view_users = one("SELECT COUNT(DISTINCT user_id) FROM product_views WHERE shown_at >= ?", (since,))
    unique_products = one("SELECT COUNT(DISTINCT uid) FROM product_views WHERE shown_at >= ?", (since,))
    clicks = one("SELECT COUNT(*) FROM link_clicks WHERE clicked_at >= ?", (since,))
    click_users = one("SELECT COUNT(DISTINCT user_id) FROM link_clicks WHERE clicked_at >= ?", (since,))
    click_products = one("SELECT COUNT(DISTINCT uid) FROM link_clicks WHERE clicked_at >= ?", (since,))
    store_clicks = one("SELECT COUNT(*) FROM store_clicks WHERE clicked_at >= ?", (since,))

    top_views = [dict(r) for r in c.execute(
        "SELECT uid, title, source, COUNT(*) AS views, COUNT(DISTINCT user_id) AS users "
        "FROM product_views WHERE shown_at >= ? GROUP BY uid, title, source "
        "ORDER BY views DESC, title LIMIT 8",
        (since,),
    ).fetchall()]
    for p in top_views:
        p["clicks"] = one("SELECT COUNT(*) FROM link_clicks WHERE uid=? AND clicked_at >= ?",
                          (p["uid"], since))
        p["ctr"] = round(p["clicks"] / p["views"] * 100, 1) if p["views"] else 0.0

    top_clicks = [dict(r) for r in c.execute(
        "SELECT uid, title, source, COUNT(*) AS clicks, COUNT(DISTINCT user_id) AS users "
        "FROM link_clicks WHERE clicked_at >= ? GROUP BY uid, title, source "
        "ORDER BY clicks DESC, title LIMIT 8",
        (since,),
    ).fetchall()]
    top_searches = [dict(r) for r in c.execute(
        "SELECT detail AS query, COUNT(*) AS n, COUNT(DISTINCT user_id) AS users "
        "FROM events WHERE event='search' AND created_at >= ? "
        "AND detail IS NOT NULL AND trim(detail) <> '' "
        "GROUP BY detail ORDER BY n DESC, query LIMIT 6",
        (since,),
    ).fetchall()]
    top_categories = [dict(r) for r in c.execute(
        "SELECT detail AS category, COUNT(*) AS n, COUNT(DISTINCT user_id) AS users "
        "FROM events WHERE event='category_view' AND created_at >= ? AND detail IS NOT NULL "
        "GROUP BY detail ORDER BY n DESC, category LIMIT 6",
        (since,),
    ).fetchall()]
    top_stores = [dict(r) for r in c.execute(
        "SELECT source, COUNT(*) AS n FROM store_clicks WHERE clicked_at >= ? "
        "GROUP BY source ORDER BY n DESC, source LIMIT 6",
        (since,),
    ).fetchall()]
    ds = donation_stats(days)

    return {
        "days": days,
        "total_users": total_users,
        "new_users": new_users,
        "active_users": active_users,
        "repeat_users": repeat_users,
        "repeat_rate": round(repeat_users / active_users * 100, 1) if active_users else 0.0,
        "starts_period": starts_period,
        "starts_total": starts_total,
        "searches": searches,
        "category_views": category_views,
        "views": views,
        "view_users": view_users,
        "unique_products": unique_products,
        "clicks": clicks,
        "click_users": click_users,
        "click_products": click_products,
        "ctr": round(clicks / views * 100, 1) if views else 0.0,
        "click_user_rate": round(click_users / view_users * 100, 1) if view_users else 0.0,
        "store_clicks": store_clicks,
        "views_total": one("SELECT COUNT(*) FROM product_views"),
        "clicks_total": one("SELECT COUNT(*) FROM link_clicks"),
        "unique_products_total": one("SELECT COUNT(DISTINCT uid) FROM product_views"),
        "top_views": top_views,
        "top_clicks": top_clicks,
        "top_searches": top_searches,
        "top_categories": top_categories,
        "top_stores": top_stores,
        "donations_stars": ds["stars"],
        "donations_count": ds["count"],
        "donation_donors": ds["donors"],
        "donations_stars_total": ds["stars_total"],
        "donations_count_total": ds["count_total"],
        "top_donors": ds["top_donors"],
    }


# ---------------- сообщения чата для очистки по кнопке «Меню» ----------------
def track_message(chat_id: int, message_id: int, user_id: int | None = None, kind: str = "bot"):
    c = _conn()
    c.execute(
        "INSERT OR REPLACE INTO chat_messages(chat_id, message_id, user_id, kind, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (int(chat_id), int(message_id), user_id, kind, int(time.time())),
    )
    c.commit()


def get_chat_message_ids(chat_id: int) -> list[int]:
    rows = _conn().execute(
        "SELECT message_id FROM chat_messages WHERE chat_id=? ORDER BY message_id",
        (int(chat_id),),
    ).fetchall()
    return [r["message_id"] for r in rows]


def clear_chat_messages(chat_id: int):
    c = _conn()
    c.execute("DELETE FROM chat_messages WHERE chat_id=?", (int(chat_id),))
    c.commit()
