# -*- coding: utf-8 -*-
"""browser_fetch.py — получение товаров из магазинов, закрытых антиботом,
через настоящий Chrome (Playwright, постоянный профиль chrome_profile/).

Работает вживую:
  * Wildberries — поиск + страница распродажи /sale (карточки article.product-card);
  * Ozon — поиск + главная страница (карточки a[href*="/product/"]);
  * Citilink — поиск + главная страница (карточки a[href*="/product/"]);
  * М.Видео — поиск + главная страница (карточки mvid-product-info);
  * Яндекс Маркет, AliExpress и Лента — браузерный поиск по каталогу.
Остальные (Купер, Мегамаркет, DNS) блокируют даже браузер — для них источник
честно сообщает «недоступен».
"""
import asyncio
import logging
import os
import re
from urllib.parse import quote

from playwright.async_api import async_playwright

log = logging.getLogger("deals.browser")

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(HERE, "chrome_profile")

STEALTH = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['ru-RU','ru','en-US','en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
window.chrome = { runtime: {} };
"""

_pw = None
_ctx = None
_ctx_lock = asyncio.Lock()
_search_lock = asyncio.Lock()


BROWSER_TIMEOUT = 75  # сек на один браузерный поиск (включая ожидание очереди)


def _is_closed_error(e) -> bool:
    name = type(e).__name__
    msg = str(e).lower()
    return (
        name in ("TargetClosedError", "BrowserClosedError")
        or "has been closed" in msg
        or "target closed" in msg
        or "browser closed" in msg
        or "connection closed" in msg
    )


async def _bounded(coro, timeout, label: str):
    """Ждёт корутину не дольше timeout и не зависает на её отмене.

    asyncio.wait_for в ряде случаев ждёт завершения отменяемой корутины
    бесконечно (например, если завис вызов Playwright). Здесь по таймауту
    задача отменяется и бросается, а вызывающий код получает TimeoutError.
    """
    task = asyncio.ensure_future(coro)
    done, _pending = await asyncio.wait({task}, timeout=timeout)
    if task in done:
        return task.result()
    task.cancel()
    log.warning("%s: не завершилось за %.0f с — бросаю задачу", label, timeout)
    raise asyncio.TimeoutError


async def _reset_context():
    global _pw, _ctx
    ctx, pw = _ctx, _pw
    _ctx = None
    _pw = None
    if ctx is not None:
        try:
            await _bounded(ctx.close(), 10, "Закрытие Chrome-контекста")
        except Exception:
            pass
    if pw is not None:
        try:
            await _bounded(pw.stop(), 10, "Остановка Playwright")
        except Exception:
            pass


async def _on_ctx_close(*_):
    log.warning("Chrome-контекст закрылся — пересоздам при следующем запросе")
    await _reset_context()


async def _ctx_alive(ctx) -> bool:
    try:
        await _bounded(ctx.cookies(), 5, "Проверка Chrome-контекста")
        return True
    except Exception:
        return False


async def _reset_context_safe():
    try:
        await asyncio.wait_for(_ctx_lock.acquire(), timeout=5)
    except asyncio.TimeoutError:
        log.warning("Не дождался блокировки Chrome-контекста для сброса")
        return
    try:
        await _reset_context()
    finally:
        _ctx_lock.release()


def _serialized(fn):
    """Магазины идут по очереди в одном Chrome-контексте, чтобы не мешать друг другу.
    Таймаут гарантирует, что зависшая вкладка не заблокирует очередь навсегда.
    Если Chrome умер/был закрыт — пересоздаём контекст и повторяем запрос один раз."""
    async def wrapper(*args, **kwargs):
        for attempt in range(2):
            try:
                return await _locked_call(fn, args, kwargs)
            except BrowserBlocked:
                raise
            except Exception as e:
                if attempt == 0 and _is_closed_error(e):
                    log.warning("%s: контекст закрыт (%s) — перезапускаю Chrome и пробую снова", fn.__name__, e)
                    await _reset_context_safe()
                    continue
                raise
    wrapper.__name__ = fn.__name__
    return wrapper


async def _locked_call(fn, args, kwargs):
    try:
        await asyncio.wait_for(_search_lock.acquire(), timeout=BROWSER_TIMEOUT)
    except asyncio.TimeoutError:
        raise BrowserBlocked(f"Магазин не ответил за {BROWSER_TIMEOUT} секунд — попробуй ещё раз")
    try:
        try:
            return await _bounded(fn(*args, **kwargs), BROWSER_TIMEOUT, fn.__name__)
        except asyncio.TimeoutError:
            # Сбрасываем зависший контекст, пока держим очередь: другой запрос
            # не успеет начать работу со старым Chrome-контекстом.
            await _reset_context_safe()
            raise BrowserBlocked(f"Магазин не ответил за {BROWSER_TIMEOUT} секунд — попробуй ещё раз")
    finally:
        _search_lock.release()


class BrowserBlocked(Exception):
    """Магазин не отдал данные даже в браузере (капча/челлендж)."""


async def _get_context():
    global _pw, _ctx
    if _ctx is not None and await _ctx_alive(_ctx):
        return _ctx
    async with _ctx_lock:
        if _ctx is not None:
            if await _ctx_alive(_ctx):
                return _ctx
            await _reset_context()
        if not os.path.isdir(PROFILE_DIR):
            os.makedirs(PROFILE_DIR, exist_ok=True)
        try:
            _pw = await async_playwright().start()
            _ctx = await _pw.chromium.launch_persistent_context(
                PROFILE_DIR,
                channel="chrome",
                headless=False,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--window-position=-32000,-32000",
                    "--window-size=1366,900",
                    "--lang=ru-RU",
                ],
                locale="ru-RU",
                viewport={"width": 1366, "height": 850},
                timeout=30000,
            )
            await _ctx.add_init_script(STEALTH)
            _ctx.on("close", _on_ctx_close)
        except Exception:
            try:
                if _pw is not None:
                    await _bounded(_pw.stop(), 10, "Остановка Playwright после ошибки запуска")
            except Exception:
                pass
            _ctx = None
            _pw = None
            raise
        log.info("Chrome-контекст запущен")
    return _ctx


async def warmup():
    """Прогревает Chrome при старте бота, чтобы первая категория открывалась быстрее."""
    try:
        await _get_context()
        log.info("Chrome-контекст прогрет")
    except Exception as e:
        log.warning("Chrome warmup не удался: %s", e)


async def close():
    global _pw, _ctx
    try:
        if _ctx is not None:
            await _ctx.close()
    except Exception:
        pass
    try:
        if _pw is not None:
            await _pw.stop()
    except Exception:
        pass
    _ctx = None
    _pw = None


def _price_to_float(s: str):
    raw = re.sub(r"[^\d,.]", "", s or "")
    if not raw:
        return None
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        if raw.count(",") == 1 and len(raw.split(",")[1]) <= 2:
            raw = raw.replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "." in raw:
        parts = raw.split(".")
        if len(parts) > 2:
            head, tail = "".join(parts[:-1]), parts[-1]
            raw = head + ("." + tail if len(tail) <= 2 else tail)
        elif len(parts) == 2 and len(parts[1]) == 3:
            raw = "".join(parts)
    try:
        return float(raw)
    except ValueError:
        return None


_PRICE_NUM = r"\d[\d \u00a0\u2009]*(?:[.,]\d{1,2})?"
_PRICE_RE = re.compile(r"(" + _PRICE_NUM + r")[ \u00a0\u2009]*₽")
_PERCENT_RE = re.compile(r"[−–—\-]\s*(\d+)\s*%")
_PERCENT_TOKEN_RE = re.compile(r"^[−–—\-]?\s*\d+(?:[.,]\d+)?\s*%$")


def _discount(price, old) -> int:
    if price and old and old > price > 0:
        return int(round((1 - price / old) * 100))
    return 0


# ============================================================
# Wildberries
# ============================================================
_WB_CARDS_JS = """els => els.slice(0, 40).map(e => {
    const a = e.querySelector('a[data-testid=product-card-link]') || e.querySelector('a.j-card-link');
    const p = e.querySelector('ins');
    const o = e.querySelector('del');
    return {
        nm: e.getAttribute('data-nm-id') || '',
        href: a ? a.href : '',
        name: a ? (a.getAttribute('aria-label') || a.textContent.trim()) : '',
        price: p ? p.textContent.trim() : '',
        old: o ? o.textContent.trim() : '',
        text: e.innerText.slice(0, 400),
    };
})"""


def _wb_parse(cards, limit):
    out = []
    for c in cards:
        price = _price_to_float(c.get("price"))
        if not price:
            m_price = _PRICE_RE.search(c.get("text") or "")
            price = _price_to_float(m_price.group(1)) if m_price else None
        old = _price_to_float(c.get("old"))
        name = (c.get("name") or "").strip()
        href = c.get("href") or (f"https://www.wildberries.ru/catalog/{c['nm']}/detail.aspx" if c.get("nm") else "")
        if not name or not price or not href:
            continue
        out.append({
            "title": name,
            "url": href,
            "price": price,
            "old_price": old if old and old > price else None,
            "discount": _discount(price, old),
            "image": None,
        })
    out.sort(key=lambda d: d["discount"], reverse=True)
    return out[:limit]


async def _wb_at(url: str, limit: int) -> list[dict]:
    ctx = await _get_context()
    page = await ctx.new_page()
    try:
        await page.goto(url, timeout=45000, wait_until="domcontentloaded")
        try:
            await page.wait_for_selector("article.product-card", timeout=12000)
        except Exception:
            await page.wait_for_timeout(4000)
        cards = await page.eval_on_selector_all("article.product-card", _WB_CARDS_JS)
        if not cards:
            html = await page.content()
            if "captch" in html.lower() or "challenge" in html.lower() or len(html) < 30000:
                raise BrowserBlocked("Wildberries: не пройдена проверка сайта")
            raise BrowserBlocked("Wildberries: на странице нет товаров")
        return _wb_parse(cards, limit)
    finally:
        try:
            await page.close()
        except Exception:
            pass


@_serialized
async def wb_search(query: str, limit: int = 10) -> list[dict]:
    if not (query or "").strip():
        return []
    return await _wb_at("https://www.wildberries.ru/catalog/0/search.aspx?search=" + quote(query.strip()), limit)


@_serialized
async def wb_hot(limit: int = 10) -> list[dict]:
    return await _wb_at("https://www.wildberries.ru/sale", limit)


# ============================================================
# Citilink
# ============================================================
_CITILINK_CARDS_JS = """() => {
    const seen = new Set(); const out = [];
    for (const a of document.querySelectorAll('a[href*="/product/"]')) {
        const href = a.href.split('?')[0];
        if (seen.has(href) || href.includes('/otzyvy/')) continue;
        let el = a;
        for (let i = 0; i < 6 && el; i++) {
            el = el.parentElement;
            if (el && /₽/.test(el.innerText) && el.innerText.length < 2500) break;
        }
        if (el && /₽/.test(el.innerText)) {
            seen.add(href);
            out.push({
                href: href,
                name: (a.title || a.textContent || '').trim(),
                text: el.innerText.replace(/\\n+/g, ' | ').slice(0, 500),
            });
        }
    }
    return out;
}"""


def _citilink_parse(cards, limit):
    out = []
    for c in cards:
        text = c.get("text") or ""
        m_prices = _PRICE_RE.findall(text)
        if not m_prices:
            continue
        price = _price_to_float(m_prices[0])
        if not price:
            continue
        m_disc = _PERCENT_RE.search(text)
        disc = int(m_disc.group(1)) if m_disc else 0
        old = None
        m_old = re.search(r"₽[ \u00a0\u2009]*\|[ \u00a0\u2009]*(" + _PRICE_NUM + r")", text)
        if m_old:
            cand = _price_to_float(m_old.group(1))
            if cand and cand > price:
                old = cand
        if not old:
            m_old2 = re.match(r"\s*(" + _PRICE_NUM + r")\s*(?:\||$)", text)
            if m_old2:
                cand = _price_to_float(m_old2.group(1))
                if cand and cand > price:
                    old = cand
        if not old and disc and disc < 100:
            old = round(price / (1 - disc / 100))
        name = " ".join((c.get("name") or "").split())
        name = re.sub(r"\s*\[[^\]]{1,80}\]\s*$", "", name).strip()
        if not name:
            parts = [p.strip() for p in text.split("|")]
            cands = [p for p in parts if len(p) >= 8 and "₽" not in p
                     and not _PERCENT_TOKEN_RE.match(p)
                     and not re.match(r"^[\d,.\s]+$", p) and "отзыв" not in p.lower()
                     and p not in ("В корзину", "·")]
            name = max(cands, key=len) if cands else ""
        if not name or not c.get("href"):
            continue
        out.append({
            "title": name[:200],
            "url": c["href"],
            "price": price,
            "old_price": old if old and old > price else None,
            "discount": disc if disc else _discount(price, old),
            "image": None,
        })
    out.sort(key=lambda d: d["discount"], reverse=True)
    return out[:limit]


async def _citilink_at(url: str, limit: int) -> list[dict]:
    ctx = await _get_context()
    page = await ctx.new_page()
    try:
        await page.goto(url, timeout=45000, wait_until="domcontentloaded")
        try:
            await page.wait_for_selector('a[href*="/product/"]', timeout=15000)
        except Exception:
            await page.wait_for_timeout(5000)
        await page.wait_for_timeout(2500)
        cards = await page.evaluate(_CITILINK_CARDS_JS)
        if not cards:
            html = await page.content()
            if "captch" in html.lower() or "challenge" in html.lower() or len(html) < 30000:
                raise BrowserBlocked("Citilink: не пройдена проверка сайта")
            raise BrowserBlocked("Citilink: на странице нет товаров")
        return _citilink_parse(cards, limit)
    finally:
        try:
            await page.close()
        except Exception:
            pass


@_serialized
async def citilink_search(query: str, limit: int = 10) -> list[dict]:
    if not (query or "").strip():
        return []
    return await _citilink_at("https://www.citilink.ru/search/?text=" + quote(query.strip()), limit)


@_serialized
async def citilink_hot(limit: int = 10) -> list[dict]:
    return await _citilink_at("https://www.citilink.ru/", limit)


# ============================================================
# Ozon
# ============================================================
_OZON_CARDS_JS = """() => {
    const seen = new Set(); const out = [];
    for (const a of document.querySelectorAll('a[href*="/product/"]')) {
        const href = a.href.split('?')[0];
        if (seen.has(href)) continue;
        let el = a;
        for (let i = 0; i < 8 && el; i++) {
            el = el.parentElement;
            if (el && /₽/.test(el.innerText) && el.innerText.length < 3000) break;
        }
        if (el && /₽/.test(el.innerText)) {
            seen.add(href);
            const nameEl = el.querySelector('span.tsBody500Medium');
            out.push({
                href: href,
                name: nameEl ? nameEl.textContent.trim() : '',
                text: el.innerText.replace(/\\n+/g, ' | ').slice(0, 500),
            });
            if (out.length >= 40) break;
        }
    }
    return out;
}"""


def _ozon_parse(cards, limit):
    out = []
    for c in cards:
        text = c.get("text") or ""
        m_prices = _PRICE_RE.findall(text)
        if not m_prices:
            continue
        price = _price_to_float(m_prices[0])
        if not price:
            continue
        old = None
        if len(m_prices) > 1:
            cand = _price_to_float(m_prices[1])
            if cand and cand > price:
                old = cand
        m_disc = _PERCENT_RE.search(text)
        disc = int(m_disc.group(1)) if m_disc else 0
        if not disc and old:
            disc = _discount(price, old)
        name = " ".join((c.get("name") or "").split())
        if len(name) < 6:
            parts = [p.strip() for p in text.split("|")]
            cands = [p for p in parts if len(p) > 10 and "₽" not in p
                     and not _PERCENT_TOKEN_RE.match(p)
                     and not re.match(r"^[\d\s,.\u00a0]+$", p) and "отзыв" not in p.lower()
                     and "осталось" not in p.lower() and "проверен" not in p.lower()]
            name = max(cands, key=len) if cands else ""
        if len(name) < 6 or not c.get("href"):
            continue
        out.append({
            "title": name[:200],
            "url": c["href"],
            "price": price,
            "old_price": old,
            "discount": disc,
            "image": None,
        })
    out.sort(key=lambda d: d["discount"], reverse=True)
    return out[:limit]


async def _ozon_at(url: str, limit: int) -> list[dict]:
    ctx = await _get_context()
    page = await ctx.new_page()
    try:
        await page.goto(url, timeout=45000, wait_until="domcontentloaded")
        await page.wait_for_timeout(9000)
        cards = await page.evaluate(_OZON_CARDS_JS)
        if not cards:
            html = await page.content()
            if "Похоже, нет соединения" in html or "challenge" in html.lower() or len(html) < 30000:
                raise BrowserBlocked("Ozon: не пройдена проверка сайта")
            raise BrowserBlocked("Ozon: на странице нет товаров")
        return _ozon_parse(cards, limit)
    finally:
        try:
            await page.close()
        except Exception:
            pass


@_serialized
async def ozon_search(query: str, limit: int = 10) -> list[dict]:
    if not (query or "").strip():
        return []
    return await _ozon_at("https://www.ozon.ru/search/?text=" + quote(query.strip()), limit)


@_serialized
async def ozon_hot(limit: int = 10) -> list[dict]:
    return await _ozon_at("https://www.ozon.ru/", limit)


# ============================================================
# М.Видео
# ============================================================
_MVIDEO_CARDS_JS = """() => {
    const out = [];
    for (const info of document.querySelectorAll('mvid-product-info')) {
        const a = info.closest('a');
        if (!a) continue;
        const saleEl = info.querySelector('mvid-sale-price');
        const priceBox = info.querySelector('.price');
        out.push({
            href: a.getAttribute('href') || '',
            sale: saleEl ? saleEl.innerText.trim() : '',
            priceText: priceBox ? priceBox.innerText.replace(/\\n+/g, ' | ') : '',
            text: info.innerText.replace(/\\n+/g, ' | ').slice(0, 500),
        });
        if (out.length >= 40) break;
    }
    return out;
}"""


def _mvideo_parse(cards, limit):
    out = []
    seen = set()
    for c in cards:
        href = c.get("href") or ""
        if not href or href in seen:
            continue
        text = c.get("text") or ""
        parts = [p.strip() for p in text.split("|")]
        price_text = c.get("priceText") or ""
        raw = price_text or text
        m_prices = _PRICE_RE.findall(raw)
        if m_prices:
            price = _price_to_float(m_prices[0])
            old = _price_to_float(m_prices[1]) if len(m_prices) > 1 else None
        else:
            price = _price_to_float(c.get("sale"))
            old = None
        if not price:
            continue
        m_disc = re.search(r"(\d+)\s*%", raw)
        disc = int(m_disc.group(1)) if m_disc else _discount(price, old)
        if old is not None and old <= price:
            old = None
        name = ""
        for p in parts:
            if "₽" in p or _PERCENT_TOKEN_RE.match(p):
                continue
            if p in ("·", "В корзину", "Добавить в избранное") or "отзыв" in p.lower():
                continue
            if re.match(r"^[\d,.\s]+$", p):
                continue
            if len(p) >= 8:
                name = p
                break
        if not name:
            continue
        full = href if href.startswith("http") else "https://www.mvideo.ru" + href
        seen.add(href)
        out.append({
            "title": name[:200],
            "url": full,
            "price": price,
            "old_price": old,
            "discount": disc,
            "image": None,
        })
    out.sort(key=lambda d: d["discount"], reverse=True)
    return out[:limit]


async def _mvideo_at(url: str, limit: int) -> list[dict]:
    ctx = await _get_context()
    page = await ctx.new_page()
    try:
        await page.goto(url, timeout=45000, wait_until="domcontentloaded")
        await page.wait_for_timeout(7000)
        cards = await page.evaluate(_MVIDEO_CARDS_JS)
        if not cards:
            html = await page.content()
            if "captch" in html.lower() or len(html) < 20000:
                raise BrowserBlocked("М.Видео: не пройдена проверка сайта")
            raise BrowserBlocked("М.Видео: на странице нет товаров")
        return _mvideo_parse(cards, limit)
    finally:
        try:
            await page.close()
        except Exception:
            pass


@_serialized
async def mvideo_search(query: str, limit: int = 10) -> list[dict]:
    if not (query or "").strip():
        return []
    return await _mvideo_at("https://www.mvideo.ru/search?q=" + quote(query.strip()), limit)


@_serialized
async def mvideo_hot(limit: int = 10) -> list[dict]:
    return await _mvideo_at("https://www.mvideo.ru/", limit)


# ============================================================
# Яндекс Маркет (браузер)
# ============================================================
_YANDEX_CARDS_JS = r"""() => {
    const seen = new Set(); const out = [];
    const anchors = document.querySelectorAll('a[href*="/product--"], a[href*="/product/"]');
    for (const a of anchors) {
        const href = (a.href || '').split('?')[0];
        if (!href || seen.has(href)) continue;
        let e = a;
        for (let i = 0; i < 10 && e; i++) {
            const t = e.innerText || '';
            if (/₽/.test(t) && t.length < 3000) break;
            e = e.parentElement;
        }
        if (!e || !/₽/.test(e.innerText || '')) continue;
        seen.add(href);
        const price = e.querySelector('[data-baobab-name="price"], span[class*="price"], div[class*="price"]');
        const name = e.querySelector('[class*="snippet-card-title"], [class*="serp-item__title"], [class*="title"]') || a;
        out.push({
            href: href,
            name: name ? (name.textContent || '').trim() : '',
            price: price ? price.textContent.trim() : '',
            text: (e.innerText || '').slice(0, 500),
        });
        if (out.length >= 40) break;
    }
    return out;
}"""


def _yandex_parse(cards, limit):
    out = []
    for c in cards:
        if not c.get("href") or not c.get("name"):
            continue
        name = " ".join((c.get("name") or "").split())
        m_prices = _PRICE_RE.findall((c.get("text") or "") + " " + (c.get("price") or ""))
        if not m_prices:
            continue
        price = _price_to_float(m_prices[0])
        if not price:
            continue
        old = None
        if len(m_prices) > 1:
            cand = _price_to_float(m_prices[1])
            if cand and cand > price:
                old = cand
        disc = _discount(price, old)
        if not old and disc == 0:
            m_disc = _PERCENT_RE.search(c.get("text") or "")
            disc = int(m_disc.group(1)) if m_disc else 0
            if disc:
                disc = min(disc, 99)
                old = round(price / (1 - disc / 100))
        out.append({
            "title": name[:200], "url": c["href"], "price": price,
            "old_price": old if old and old > price else None,
            "discount": disc if disc else _discount(price, old), "image": None,
        })
    out.sort(key=lambda d: d["discount"], reverse=True)
    return out[:limit]


async def _yandex_at(url: str, limit: int) -> list[dict]:
    ctx = await _get_context()
    page = await ctx.new_page()
    try:
        await page.goto(url, timeout=45000, wait_until="domcontentloaded")
        await page.wait_for_timeout(6500)
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await page.wait_for_timeout(2500)
        cards = await page.evaluate(_YANDEX_CARDS_JS)
        if not cards:
            html = await page.content()
            if "captch" in html.lower() or "challenge" in html.lower() or len(html) < 20000:
                raise BrowserBlocked("Яндекс Маркет: не пройдена проверка сайта")
            raise BrowserBlocked("Яндекс Маркет: на странице нет товаров")
        return _yandex_parse(cards, limit)
    finally:
        try:
            await page.close()
        except Exception:
            pass


@_serialized
async def yandex_search(query: str, limit: int = 10) -> list[dict]:
    if not (query or "").strip():
        return []
    return await _yandex_at(
        "https://market.yandex.ru/search?text=" + quote(query.strip()), limit)


@_serialized
async def yandex_hot(limit: int = 10) -> list[dict]:
    return await _yandex_at("https://market.yandex.ru/catalog--elektronika/54440/list", limit)


# ============================================================
# AliExpress (браузер)
# ============================================================
_ALI_CARDS_JS = r"""() => {
    const seen = new Set(); const out = [];
    for (const a of document.querySelectorAll('a[href*="/item/"]')) {
        const href = (a.href || '').split('?')[0];
        if (!href || seen.has(href)) continue;
        let e = a;
        for (let i = 0; i < 8 && e; i++) {
            const t = e.innerText || '';
            const hasPrice = /₽|€/.test(t) || t.indexOf('$') >= 0 ||
                !!e.querySelector('[class*="price"], [class*="Price"]');
            if (hasPrice && t.length < 2500) break;
            e = e.parentElement;
        }
        if (!e) continue;
        const img = e.querySelector('img') || a.querySelector('img');
        const price = e.querySelector('[class*="current-price"], [class*="price"], s[class*="price"]');
        const name = e.querySelector('[itemprop="name"], [class*="title"]') || a;
        let nm = name ? ((name.getAttribute && name.getAttribute('alt')) || name.textContent || '').trim() : '';
        if (nm.length < 5 && img) nm = (img.alt || '').trim();
        seen.add(href);
        out.push({
            href: href,
            name: nm,
            price: price ? price.textContent.trim() : '',
            text: (e.innerText || '').slice(0, 500),
            img: img ? (img.src || '') : '',
        });
        if (out.length >= 40) break;
    }
    return out;
}"""


def _ali_parse(cards, limit):
    out = []
    for c in cards:
        if not c.get("href"):
            continue
        text = (c.get("text") or "") + " " + (c.get("price") or "")
        name = " ".join((c.get("name") or "").split())
        if not name:
            parts = [p.strip() for p in re.split(r"\n+|\|", c.get("text") or "")]
            cands = [p for p in parts if len(p) >= 5 and "₽" not in p and "$" not in p
                     and not _PERCENT_TOKEN_RE.match(p)
                     and not re.match(r"^[\d,.\s]+$", p)]
            name = max(cands, key=len) if cands else ""
        if len(name) < 5:
            continue
        m_usd = re.search(r"US\s*\$\s*([\d][\d.,]*)", text)
        m_ru = _PRICE_RE.findall(text)
        m_eur = re.search(r"€\s*([\d][\d\s.,]*)|([\d][\d\s.,]*)\s*€", text)
        price = None
        currency = "₽"
        if m_ru:
            price = _price_to_float(m_ru[0])
        elif m_usd:
            price = _price_to_float(m_usd.group(1))
            currency = "$"
        elif m_eur:
            price = _price_to_float(m_eur.group(1) or m_eur.group(2))
            currency = "€"
        if not price:
            continue
        # На Ali больших «старых цен» часто нет — берём скидку если есть
        m_disc = _PERCENT_RE.search(text)
        old = None
        disc = int(m_disc.group(1)) if m_disc else 0
        if disc:
            old = round(price / (1 - min(disc, 90) / 100))
        out.append({
            "title": name[:200], "url": c["href"], "price": price,
            "old_price": old if old and old > price else None,
            "discount": disc if disc else _discount(price, old),
            "image": c.get("img") or None,
            "currency": currency,
        })
    out.sort(key=lambda d: d["discount"], reverse=True)
    return out[:limit]


async def _ali_at(url: str, limit: int) -> list[dict]:
    ctx = await _get_context()
    page = await ctx.new_page()
    try:
        await page.goto(url, timeout=50000, wait_until="domcontentloaded")
        await page.wait_for_timeout(9000)
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await page.wait_for_timeout(3000)
        cards = await page.evaluate(_ALI_CARDS_JS)
        if not cards:
            html = await page.content()
            if "captch" in html.lower() or "challenge" in html.lower() or len(html) < 15000:
                raise BrowserBlocked("AliExpress: не пройдена проверка сайта")
            raise BrowserBlocked("AliExpress: на странице нет товаров")
        return _ali_parse(cards, limit)
    finally:
        try:
            await page.close()
        except Exception:
            pass


@_serialized
async def ali_search(query: str, limit: int = 10) -> list[dict]:
    if not (query or "").strip():
        return []
    return await _ali_at(
        "https://www.aliexpress.ru/wholesale?SearchText=" + quote(query.strip()), limit)


@_serialized
async def ali_hot(limit: int = 10) -> list[dict]:
    return await _ali_at("https://www.aliexpress.ru/", limit)


# ============================================================
# Лента (браузер)
# ============================================================
_LENTA_CARDS_JS = r"""() => {
    const seen = new Set(); const out = [];
    for (const a of document.querySelectorAll('a[href*="/product/"], a[href*="/goods/"]')) {
        const href = (a.href || '').split('?')[0];
        if (!href || seen.has(href) || href.includes('/reviews/')) continue;
        let e = a;
        for (let i = 0; i < 8 && e; i++) {
            const t = e.innerText || '';
            if (/₽/.test(t) && t.length < 2500) break;
            e = e.parentElement;
        }
        if (!e || !/₽/.test(e.innerText || '')) continue;
        seen.add(href);
        const name = (a.getAttribute('aria-label') || a.textContent || '').trim();
        out.push({ href: href, name: name, text: (e.innerText || '').slice(0, 600) });
        if (out.length >= 40) break;
    }
    return out;
}"""


def _lenta_parse(cards, limit):
    out = []
    for c in cards:
        if not c.get("href"):
            continue
        text = c.get("text") or ""
        # Лента: цена часто «Цена 123 ₽», с картой дешевле
        m_prices = _PRICE_RE.findall(text)
        if not m_prices:
            continue
        price = _price_to_float(m_prices[0])
        if not price:
            continue
        old = None
        disc = 0
        # старая цена (перечёркнутая) обычно выше среди найденных
        for cand_txt in m_prices[1:]:
            cand = _price_to_float(cand_txt)
            if cand and cand > price:
                old = cand
                disc = _discount(price, old)
                break
        name = " ".join((c.get("name") or "").split())
        if not name:
            parts = [p.strip() for p in text.split("\n")]
            weight_re = re.compile(r"^\d+(?:[.,]\d+)?\s*г\.?$", re.I)
            cands = [p for p in parts if len(p) >= 6 and "₽" not in p
                     and not weight_re.match(p) and "мало" not in p.lower()
                     and not re.match(r"^[\d,.\s]+$", p)]
            name = max(cands, key=len) if cands else ""
        if not name:
            continue
        out.append({
            "title": name[:200], "url": c["href"], "price": price,
            "old_price": old if old and old > price else None,
            "discount": disc if disc else _discount(price, old), "image": None,
        })
    out.sort(key=lambda d: d["discount"], reverse=True)
    return out[:limit]


async def _lenta_at(url: str, limit: int) -> list[dict]:
    ctx = await _get_context()
    page = await ctx.new_page()
    try:
        await page.goto(url, timeout=45000, wait_until="domcontentloaded")
        await page.wait_for_timeout(6000)
        cards = await page.evaluate(_LENTA_CARDS_JS)
        if not cards:
            html = await page.content()
            if "captch" in html.lower() or "challenge" in html.lower() or len(html) < 20000:
                raise BrowserBlocked("Лента: не пройдена проверка сайта")
            raise BrowserBlocked("Лента: на странице нет товаров")
        return _lenta_parse(cards, limit)
    finally:
        try:
            await page.close()
        except Exception:
            pass


@_serialized
async def lenta_search(query: str, limit: int = 10) -> list[dict]:
    if not (query or "").strip():
        return []
    return await _lenta_at(
        "https://lenta.com/search/?searchText=" + quote(query.strip()), limit)


@_serialized
async def lenta_hot(limit: int = 10) -> list[dict]:
    return await _lenta_at("https://lenta.com/catalog/", limit)
