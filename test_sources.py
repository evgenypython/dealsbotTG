# -*- coding: utf-8 -*-
"""Живой прогон парсеров по одному запросу. Запуск: python test_sources.py [запрос]"""
import asyncio
import sys

import aiohttp

from sources import SOURCES, search_all


async def main(query: str):
    async with aiohttp.ClientSession(trust_env=True) as session:
        deals, statuses = await search_all(session, query, limit_per_source=5)
    for src in SOURCES:
        ok, msg = statuses.get(src.key, (False, "нет данных"))
        print(f"{src.key:12} {'OK ' if ok else 'ERR'} {msg}")
    print(f"--- всего сделок: {len(deals)} ---")
    for d in deals[:20]:
        print(f"[{d.source}] {d.title[:60]} | {d.price} {d.currency} (было {d.old_price}) -{d.discount}% | {d.url}")


if __name__ == "__main__":
    q = sys.argv[1] if len(sys.argv) > 1 else "наушники"
    asyncio.run(main(q))
