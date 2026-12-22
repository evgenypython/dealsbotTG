# -*- coding: utf-8 -*-
"""
sources.py — модульные парсеры скидок: Wildberries, Ozon, Купер, Мегамаркет,
М.Видео, DNS, Citilink, Яндекс Маркет, AliExpress, Лента (через браузер
Playwright) + CheapShark, Steam и GOG (открытые API).

Часть магазинов закрыта антибот-защитой (ServicePipe/корпоративные блокировки):
такие источники выбрасывают SourceBlocked с понятным текстом, а бот показывает,
что магазин временно недоступен. Для Купера можно задать cookie через KUPER_COOKIE,
для остальных — использовать прокси через HTTPS_PROXY (aiohttp trust_env=True).
"""
import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import quote

import aiohttp

import browser_fetch
from browser_fetch import BrowserBlocked

log = logging.getLogger("deals.sources")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TIMEOUT = aiohttp.ClientTimeout(total=15)
SEARCH_TIMEOUT = float(os.getenv("SEARCH_TIMEOUT_SECONDS", "90"))


class SourceError(Exception):
    """Ошибка источника."""


class SourceBlocked(SourceError):
    """Источник заблокировал запрос (антибот/регион/частота)."""


@dataclass
class Deal:
    source: str
    source_title: str
    title: str
    url: str
    price: Optional[float] = None
    old_price: Optional[float] = None
    discount: int = 0
    image: Optional[str] = None
    currency: str = "₽"

    @property
    def uid(self) -> str:
        return f"{self.source}:{self.url}"


def _to_float(x) -> Optional[float]:
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).replace("\u00a0", " ").replace(" ", "")
    s = re.sub(r"[^\d.,]", "", s).replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _discount(price: Optional[float], old: Optional[float], fallback: int = 0) -> int:
    if price and old and old > price > 0:
        return int(round((1 - price / old) * 100))
    return int(fallback or 0)


class BaseSource:
    key = ""
    title = ""
    notes = ""

    async def search(self, session: aiohttp.ClientSession, query: str, limit: int = 15) -> list[Deal]:
        raise NotImplementedError


# ============================================================
# Wildberries — публичный поисковый JSON API
# ============================================================
class WildberriesSource(BaseSource):
    key = "wildberries"
    title = "Wildberries"

    _URLS = (
        "https://search.wb.ru/exactmatch/ru/common/v4/search",
        "https://search.wb.ru/exactmatch/ru/common/v5/search",
        "https://search.wb.ru/exactmatch/ru/common/v13/search",
    )

    async def search(self, session, query, limit=15):
        if not (query or "").strip():
            return []
        try:
            items = await browser_fetch.wb_search(query, limit=limit)
        except BrowserBlocked as e:
            raise SourceBlocked(str(e))
        except Exception as e:
            raise SourceBlocked(f"Wildberries: браузер не смог загрузить ({type(e).__name__})")
        return [
            Deal(
                source=self.key, source_title=self.title, title=it["title"], url=it["url"],
                price=it["price"], old_price=it["old_price"], discount=it["discount"],
                image=it.get("image"),
            )
            for it in items
        ]


# ============================================================
# Ozon — composer JSON API (нужен cookie при 403)
# ============================================================
class OzonSource(BaseSource):
    key = "ozon"
    title = "Ozon"
    URL = "https://www.ozon.ru/api/composer-api.bx/page/json/v2"

    async def search(self, session, query, limit=15):
        if not (query or "").strip():
            return []
        try:
            items = await browser_fetch.ozon_search(query, limit=limit)
        except BrowserBlocked as e:
            raise SourceBlocked(str(e))
        except Exception as e:
            raise SourceBlocked(f"Ozon: браузер не смог загрузить ({type(e).__name__})")
        return [
            Deal(
                source=self.key, source_title=self.title, title=it["title"], url=it["url"],
                price=it["price"], old_price=it["old_price"], discount=it["discount"],
                image=it.get("image"),
            )
            for it in items
        ]


# ============================================================
# Купер (ex-СберМаркет) — HTML, ServicePipe
# ============================================================
class KuperSource(BaseSource):
    key = "kuper"
    title = "Купер"
    URL = "https://kuper.ru/search"

    async def search(self, session, query, limit=15):
        headers = {"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9"}
        cookie = os.getenv("KUPER_COOKIE", "").strip()
        if cookie:
            headers["Cookie"] = cookie
        try:
            async with session.get(self.URL, params={"keywords": query}, headers=headers, timeout=TIMEOUT) as r:
                status = r.status
                text = await r.text(errors="ignore")
        except Exception as e:
            raise SourceBlocked(f"Купер: недоступен ({type(e).__name__})")
        if status in (401, 403, 429):
            raise SourceBlocked(f"Купер: антибот (HTTP {status})")
        if status != 200:
            raise SourceError(f"Купер: HTTP {status}")
        low = text.lower()
        if "servicepipe" in low or len(text) < 6000:
            raise SourceBlocked("Купер: капча-слайдер на сайте (нужно пройти проверку вручную)")
        out = []
        # Пытаемся вытащить товары из встроенного JSON (Next.js)
        m = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.S)
        if m:
            try:
                data = json.loads(m.group(1))
                out = _walk_products(data, self.key, self.title, limit, base="https://kuper.ru")
            except Exception:
                pass
        if not out:
            raise SourceBlocked("Купер: данные не найдены в HTML (нужен браузер/cookie)")
        return out[:limit]


def _walk_products(data, key, title, limit, base=""):
    """Универсальный обход JSON: ищем объекты с названием и ценой."""
    out, seen = [], set()

    def walk(obj):
        if isinstance(obj, dict):
            t = obj.get("name") or obj.get("title")
            if isinstance(t, dict):
                t = t.get("text") or t.get("value")
            price = None
            old = None
            for pk in ("price", "finalPrice", "salePrice", "min_price", "cardPrice"):
                if pk in obj:
                    p = obj[pk]
                    if isinstance(p, dict):
                        p = p.get("price") or p.get("value") or p.get("amount")
                    price = _to_float(p)
                    if price:
                        break
            for ok in ("oldPrice", "old_price", "originalPrice", "priceBefore"):
                if ok in obj:
                    old = _to_float(obj.get(ok))
                    break
            link = obj.get("url") or obj.get("link") or obj.get("href")
            pid = obj.get("id") or obj.get("sku") or obj.get("productId")
            if isinstance(t, str) and len(t) >= 3 and price and price > 0 and (link or pid):
                url = link if isinstance(link, str) and link.startswith("http") else (
                    base + link if isinstance(link, str) and link.startswith("/") else
                    f"{base}/product/{pid}" if pid else base
                )
                if url not in seen:
                    seen.add(url)
                    out.append(Deal(
                        source=key, source_title=title, title=t.strip()[:200], url=url,
                        price=price, old_price=old if old and old > price else None,
                        discount=_discount(price, old),
                    ))
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    walk(data)
    return out[:limit]


# ============================================================
# Мегамаркет
# ============================================================
class MegamarketSource(BaseSource):
    key = "megamarket"
    title = "Мегамаркет"
    URL = "https://megamarket.ru/catalog/page-1/"

    async def search(self, session, query, limit=15):
        headers = {"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9"}
        try:
            async with session.get(self.URL, params={"q": query}, headers=headers, timeout=TIMEOUT) as r:
                status = r.status
                text = await r.text(errors="ignore")
        except Exception as e:
            raise SourceBlocked(f"Мегамаркет: недоступен ({type(e).__name__})")
        if status in (401, 403, 429):
            raise SourceBlocked(f"Мегамаркет: антибот (HTTP {status})")
        if status != 200 or len(text) < 8000 or "servicepipe" in text.lower():
            raise SourceBlocked("Мегамаркет: капча-слайдер на сайте (нужно пройти проверку вручную)")
        out = _walk_products_html(text, self.key, self.title, limit, base="https://megamarket.ru")
        if not out:
            raise SourceBlocked("Мегамаркет: данные не найдены")
        return out[:limit]


# ============================================================
# М.Видео
# ============================================================
class MVideoSource(BaseSource):
    key = "mvideo"
    title = "М.Видео"
    URL = "https://www.mvideo.ru/products/search"

    async def search(self, session, query, limit=15):
        if not (query or "").strip():
            return []
        try:
            items = await browser_fetch.mvideo_search(query, limit=limit)
        except BrowserBlocked as e:
            raise SourceBlocked(str(e))
        except Exception as e:
            raise SourceBlocked(f"М.Видео: браузер не смог загрузить ({type(e).__name__})")
        return [
            Deal(
                source=self.key, source_title=self.title, title=it["title"], url=it["url"],
                price=it["price"], old_price=it["old_price"], discount=it["discount"],
                image=it.get("image"),
            )
            for it in items
        ]


# ============================================================
# DNS
# ============================================================
class DNSSource(BaseSource):
    key = "dns"
    title = "DNS"
    URL = "https://www.dns-shop.ru/search/"

    async def search(self, session, query, limit=15):
        headers = {"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9"}
        try:
            async with session.get(self.URL, params={"q": query}, headers=headers, timeout=TIMEOUT) as r:
                status = r.status
                text = await r.text(errors="ignore")
        except Exception as e:
            raise SourceBlocked(f"DNS: недоступен ({type(e).__name__})")
        if status in (401, 403, 429):
            raise SourceBlocked(f"DNS: сайт блокирует IP (HTTP {status})")
        if status != 200:
            raise SourceError(f"DNS: HTTP {status}")
        out = _walk_products_html(text, self.key, self.title, limit, base="https://www.dns-shop.ru")
        if not out:
            raise SourceBlocked("DNS: данные не найдены")
        return out[:limit]


# ============================================================
# Citilink
# ============================================================
class CitilinkSource(BaseSource):
    key = "citilink"
    title = "Citilink"
    URL = "https://www.citilink.ru/search/"

    async def search(self, session, query, limit=15):
        if not (query or "").strip():
            return []
        try:
            items = await browser_fetch.citilink_search(query, limit=limit)
        except BrowserBlocked as e:
            raise SourceBlocked(str(e))
        except Exception as e:
            raise SourceBlocked(f"Citilink: браузер не смог загрузить ({type(e).__name__})")
        return [
            Deal(
                source=self.key, source_title=self.title, title=it["title"], url=it["url"],
                price=it["price"], old_price=it["old_price"], discount=it["discount"],
                image=it.get("image"),
            )
            for it in items
        ]


def _walk_products_html(html, key, title, limit, base=""):
    """Грубый парсер HTML: ищем JSON-фрагменты с товарами (title/name + price)."""
    out = []
    for m in re.finditer(r'\{[^{}]*"(?:name|title)"\s*:\s*"[^"]{3,120}"[^{}]*\}', html):
        frag = "{" + m.group(0)[1:]
        try:
            obj = json.loads(frag)
        except Exception:
            continue
        t = obj.get("name") or obj.get("title")
        price = _to_float(obj.get("price") or obj.get("finalPrice") or obj.get("salePrice"))
        old = _to_float(obj.get("oldPrice") or obj.get("old_price"))
        link = obj.get("url") or obj.get("link")
        pid = obj.get("id") or obj.get("sku")
        if isinstance(t, str) and price and price > 0:
            url = link if isinstance(link, str) and link.startswith("http") else (
                base + link if isinstance(link, str) and link.startswith("/") else
                f"{base}/product/{pid}" if pid else base
            )
            out.append(Deal(source=key, source_title=title, title=t.strip()[:200], url=url,
                            price=price, old_price=old if old and old > price else None,
                            discount=_discount(price, old)))
    return out[:limit]


# ============================================================
# CheapShark — открытый API скидок на игры (работает без антибота)
# ============================================================
class CheapSharkSource(BaseSource):
    key = "cheapshark"
    title = "CheapShark (игры)"
    URL = "https://www.cheapshark.com/api/1.0/deals"

    async def search(self, session, query, limit=10):
        headers = {
            "User-Agent": "DealsBot/1.0 (+https://t.me/dealsbot)",
            "Accept": "application/json",
        }
        q = (query or "").strip()
        params = {"pageSize": "60", "onSale": "1"}
        if q:
            params["title"] = q
        else:
            params["lowerPrice"] = "1"
            params["upperPrice"] = "999"
        try:
            async with session.get(self.URL, params=params, headers=headers, timeout=TIMEOUT) as r:
                if r.status != 200:
                    raise SourceBlocked(f"CheapShark: HTTP {r.status}")
                data = await r.json(content_type=None)
        except SourceError:
            raise
        except Exception as e:
            raise SourceBlocked(f"CheapShark: недоступен ({type(e).__name__})")
        ql = q.lower()
        out = []
        for it in data:
            t = it.get("title") or ""
            if ql and ql not in t.lower():
                continue
            price = _to_float(it.get("salePrice"))
            old = _to_float(it.get("normalPrice"))
            disc = _discount(price, old, _to_float(it.get("savings")) or 0)
            if disc <= 0 or not price:
                continue
            deal_id = str(it.get("dealID") or "").strip()
            if not deal_id:
                continue
            out.append(Deal(
                source=self.key, source_title=self.title, title=t, currency="$",
                url=f"https://www.cheapshark.com/redirect?dealID={deal_id}",
                price=price, old_price=old if old and old > price else None,
                discount=disc,
                image=it.get("thumb"),
            ))
        out.sort(key=lambda d: d.discount, reverse=True)
        return out[:limit]


# ============================================================
# Steam — официальный API скидок (работает без антибота)
# ============================================================
class SteamSource(BaseSource):
    key = "steam"
    title = "Steam (игры)"
    URL = "https://store.steampowered.com/api/featuredcategories"

    async def search(self, session, query, limit=10):
        try:
            async with session.get(self.URL, timeout=TIMEOUT) as r:
                if r.status != 200:
                    raise SourceBlocked(f"Steam: HTTP {r.status}")
                data = await r.json(content_type=None)
        except SourceError:
            raise
        except Exception as e:
            raise SourceBlocked(f"Steam: недоступен ({type(e).__name__})")
        spec = data.get("specials", {})
        items = spec.get("items") or []
        ql = (query or "").strip().lower()
        out = []
        for it in items:
            name = (it.get("name") or "").strip()
            price = _to_float(it.get("final_price"))
            old = _to_float(it.get("original_price"))
            if price is None:
                continue
            if ql and ql not in name.lower():
                continue
            disc = _discount(price, old, it.get("discount_percent") or 0)
            if disc <= 0:
                continue
            appid = str(it.get("id") or "")
            if not appid:
                continue
            cur_raw = (it.get("currency") or "RUB").upper()
            currency = {"RUB": "₽", "USD": "$", "EUR": "€", "GBP": "£"}.get(cur_raw, cur_raw)
            out.append(Deal(
                source=self.key, source_title=self.title, title=name, currency=currency,
                url=f"https://store.steampowered.com/app/{appid}",
                price=price / 100.0,
                old_price=old / 100.0 if old is not None and old > price else None,
                discount=disc,
                image=it.get("header_image"),
            ))
        out.sort(key=lambda d: d.discount, reverse=True)
        return out[:limit]


# ============================================================
# GOG — файл скидок (работает без антибота)
# ============================================================
class GOGSource(BaseSource):
    key = "gog"
    title = "GOG (игры)"
    URL = "https://catalog.gog.com/v1/catalog"

    async def search(self, session, query, limit=10):
        q = (query or "").strip()
        params = {
            "limit": "48",
            "page": "1",
            "countryCode": "RU",
            "locale": "ru-RU",
            "currencyCode": "RUB",
            "productType": "in:game,pack",
            "order": "desc:trending" if q else "desc:discount",
        }
        if q:
            params["query"] = q
        headers = {"User-Agent": UA, "Accept": "application/json"}
        try:
            async with session.get(self.URL, params=params, headers=headers, timeout=TIMEOUT) as r:
                if r.status != 200:
                    raise SourceBlocked(f"GOG: HTTP {r.status}")
                data = await r.json(content_type=None)
        except SourceError:
            raise
        except Exception as e:
            raise SourceBlocked(f"GOG: недоступен ({type(e).__name__})")
        out = []
        for it in (data.get("products") or []):
            name = (it.get("title") or "").strip()
            price_info = it.get("price") or {}
            final_money = price_info.get("finalMoney") or {}
            base_money = price_info.get("baseMoney") or {}
            price = _to_float(final_money.get("amount"))
            old = _to_float(base_money.get("amount"))
            m_disc = re.search(r"\d+", str(price_info.get("discount") or ""))
            fallback = int(m_disc.group(0)) if m_disc else 0
            disc = _discount(price, old, fallback)
            if disc <= 0 or not price:
                continue
            url = (it.get("storeLink") or "").strip()
            if not url:
                slug = (it.get("slug") or "").strip()
                url = f"https://www.gog.com/game/{slug}" if slug else ""
            if not url:
                continue
            cur_raw = (final_money.get("currency") or "RUB").upper()
            currency = {"RUB": "₽", "USD": "$", "EUR": "€", "GBP": "£"}.get(cur_raw, cur_raw)
            image = it.get("coverVertical") or it.get("coverHorizontal") or ""
            out.append(Deal(
                source=self.key, source_title=self.title, title=name, currency=currency,
                url=url, price=price, old_price=old if old and old > price else None,
                discount=disc, image=image,
            ))
        out.sort(key=lambda d: d.discount, reverse=True)
        return out[:limit]


# ============================================================
# Яндекс Маркет (браузер)
# ============================================================
class YandexMarketSource(BaseSource):
    key = "yandex"
    title = "Яндекс Маркет"

    async def search(self, session, query, limit=15):
        if not (query or "").strip():
            return []
        try:
            items = await browser_fetch.yandex_search(query, limit=limit)
        except BrowserBlocked as e:
            raise SourceBlocked(str(e))
        except Exception as e:
            raise SourceBlocked(f"Яндекс Маркет: браузер не смог загрузить ({type(e).__name__})")
        return [
            Deal(
                source=self.key, source_title=self.title, title=it["title"], url=it["url"],
                price=it["price"], old_price=it["old_price"], discount=it["discount"],
                image=it.get("image"),
            )
            for it in items
        ]


# ============================================================
# AliExpress (браузер)
# ============================================================
class AliExpressSource(BaseSource):
    key = "aliexpress"
    title = "AliExpress"

    async def search(self, session, query, limit=15):
        if not (query or "").strip():
            return []
        try:
            items = await browser_fetch.ali_search(query, limit=limit)
        except BrowserBlocked as e:
            raise SourceBlocked(str(e))
        except Exception as e:
            raise SourceBlocked(f"AliExpress: браузер не смог загрузить ({type(e).__name__})")
        return [
            Deal(
                source=self.key, source_title=self.title, title=it["title"], url=it["url"],
                price=it["price"], old_price=it["old_price"], discount=it["discount"],
                image=it.get("image"), currency=it.get("currency") or "₽",
            )
            for it in items
        ]


# ============================================================
# Лента (браузер)
# ============================================================
class LentaSource(BaseSource):
    key = "lenta"
    title = "Лента"

    async def search(self, session, query, limit=15):
        if not (query or "").strip():
            return []
        try:
            items = await browser_fetch.lenta_search(query, limit=limit)
        except BrowserBlocked as e:
            raise SourceBlocked(str(e))
        except Exception as e:
            raise SourceBlocked(f"Лента: браузер не смог загрузить ({type(e).__name__})")
        return [
            Deal(
                source=self.key, source_title=self.title, title=it["title"], url=it["url"],
                price=it["price"], old_price=it["old_price"], discount=it["discount"],
                image=it.get("image"),
            )
            for it in items
        ]


# ============================================================
# Реестр источников и агрегатор
# ============================================================
SOURCES: list[BaseSource] = [
    WildberriesSource(),
    OzonSource(),
    KuperSource(),
    MegamarketSource(),
    MVideoSource(),
    DNSSource(),
    CitilinkSource(),
    YandexMarketSource(),
    AliExpressSource(),
    LentaSource(),
    CheapSharkSource(),
    SteamSource(),
    GOGSource(),
]
SOURCE_MAP = {s.key: s for s in SOURCES}


async def search_all(session, query, enabled=None, limit_per_source=10):
    """Параллельный поиск по источникам.

    Возвращает (deals, statuses): deals — список Deal, statuses — dict key -> (ok, message).
    Общий таймаут SEARCH_TIMEOUT гарантирует, что поиск вернёт частичный результат,
    даже если один из магазинов завис.
    """
    if enabled is None:
        enabled = [s.key for s in SOURCES]
    task_by_src = {}
    for src in SOURCES:
        if src.key not in enabled:
            continue
        task_by_src[asyncio.create_task(src.search(session, query, limit=limit_per_source))] = src
    if not task_by_src:
        return [], {}
    started = time.monotonic()
    done, pending = await asyncio.wait(task_by_src, timeout=SEARCH_TIMEOUT)

    def _consume_result(t):
        if not t.cancelled():
            try:
                t.exception()
            except Exception:
                pass

    deals, statuses = [], {}
    for task, src in task_by_src.items():
        if task in pending:
            task.cancel()
            task.add_done_callback(_consume_result)
            statuses[src.key] = (False, f"{src.title}: не ответил за {int(SEARCH_TIMEOUT)} с")
            continue
        try:
            res = task.result()
        except SourceBlocked as e:
            statuses[src.key] = (False, str(e))
        except Exception as e:
            statuses[src.key] = (False, f"{src.title}: ошибка ({type(e).__name__})")
        else:
            deals.extend(res or [])
            statuses[src.key] = (True, f"найдено {len(res or [])}")
    log.info("search_all %r: %s/%s sources done, deals=%s in %.1fs",
             query, len(done), len(task_by_src), len(deals), time.monotonic() - started)
    return deals, statuses
