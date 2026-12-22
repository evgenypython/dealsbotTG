# -*- coding: utf-8 -*-
"""promos.py — парсер новых промокодов с promokod.pikabu.ru.

Данные лежат в HTML страницы магазина в JSON-массиве "coupons":[...].
Проверено: WB, Ozon, Купер (sbermarket), М.Видео, Мегамаркет, Citilink, Самокат.
"""
import asyncio
import json
import logging
from dataclasses import dataclass

import aiohttp

log = logging.getLogger("deals.promos")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TIMEOUT = aiohttp.ClientTimeout(total=25)
BASE = "https://promokod.pikabu.ru"

# (slug на сайте, ключ магазина для подписок, отображаемое имя)
PROMO_SHOPS = [
    ("wildberries", "wildberries", "Wildberries"),
    ("ozon", "ozon", "Ozon"),
    ("sbermarket", "kuper", "Купер"),
    ("mvideo", "mvideo", "М.Видео"),
    ("megamarket", "megamarket", "Мегамаркет"),
    ("citilink", "citilink", "Citilink"),
    ("samokat", "samokat", "Самокат"),
]
PROMO_SHOP_MAP = {key: (slug, title) for slug, key, title in PROMO_SHOPS}

_EMPTY_CODES = {"не требуется", "не нужен", "без промокода", "нет", "-"}


@dataclass
class Promo:
    uid: str
    shop_key: str
    shop_title: str
    title: str
    code: str
    discount: str = ""
    description: str = ""
    url: str = ""
    expires_at: int = 0
    days_left: int = 0
    source: str = "pikabu"


def _fmt_discount(c: dict) -> str:
    pct = c.get("discountPercent")
    amt = c.get("discountAmount")
    try:
        p = int(pct)
    except (TypeError, ValueError):
        p = 0
    if p > 0:
        return f"−{p}%"
    try:
        a = float(str(amt).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        a = 0
    if a > 0:
        return f"−{int(a)} ₽" if a == int(a) else f"−{a:.2f} ₽"
    return ""


def parse_shop_page(html: str, shop_key: str, shop_title: str) -> list[Promo]:
    idx = html.find('"coupons":[')
    if idx < 0:
        return []
    start = html.index("[", idx)
    try:
        arr, _ = json.JSONDecoder().raw_decode(html[start:])
    except ValueError:
        return []
    out: list[Promo] = []
    for c in arr:
        if not isinstance(c, dict):
            continue
        code = str(c.get("promoCode") or "").strip()
        if not code or code.lower() in _EMPTY_CODES:
            continue
        title = str(c.get("title") or "").strip()
        if not title:
            continue
        url = str(c.get("url") or "").replace("\\/", "/").strip()
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            url = BASE + url
        if not url.startswith(("http://", "https://")):
            url = ""
        try:
            expires_at = int(c.get("endDate") or 0)
        except (TypeError, ValueError):
            expires_at = 0
        if expires_at > 10**11:
            expires_at //= 1000
        try:
            days_left = int(c.get("daysLeft") or 0)
        except (TypeError, ValueError):
            days_left = 0
        cid = c.get("couponId") or code
        out.append(Promo(
            uid=f"pikabu:{shop_key}:{cid}",
            shop_key=shop_key,
            shop_title=shop_title,
            title=title,
            code=code,
            discount=_fmt_discount(c),
            description=str(c.get("description") or "").strip(),
            url=url,
            expires_at=expires_at,
            days_left=days_left,
        ))
    return out


class PromoError(Exception):
    pass


async def fetch_shop_promos(session: aiohttp.ClientSession, slug: str, shop_key: str, shop_title: str) -> list[Promo]:
    headers = {"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9"}
    async with session.get(f"{BASE}/shops/{slug}", headers=headers, timeout=TIMEOUT) as r:
        if r.status != 200:
            raise PromoError(f"{shop_title}: HTTP {r.status}")
        html = await r.text(errors="ignore")
    return parse_shop_page(html, shop_key, shop_title)


async def fetch_all_promos(session: aiohttp.ClientSession | None = None) -> tuple[list[Promo], dict[str, tuple[bool, str]]]:
    own = session is None
    if own:
        session = aiohttp.ClientSession(trust_env=True)
    try:
        tasks = [fetch_shop_promos(session, slug, key, title) for slug, key, title in PROMO_SHOPS]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        promos: list[Promo] = []
        statuses: dict[str, tuple[bool, str]] = {}
        for (slug, key, title), res in zip(PROMO_SHOPS, results):
            if isinstance(res, Exception):
                statuses[key] = (False, str(res))
            else:
                promos.extend(res)
                statuses[key] = (True, f"найдено {len(res)}")
        return promos, statuses
    finally:
        if own:
            await session.close()
