# -*- coding: utf-8 -*-
"""Офлайн-юнит-тесты deals_bot (stdlib unittest).

Запуск из папки проекта:
    python -m unittest tests_deals_unit.py -v

Никаких сетевых запросов, запуска браузера и обращений к рабочей deals.db:
* bot.py только импортируется (main не запускается);
* browser_fetch проверяется на чистых функциях парсинга;
* storage работает с временной БД через tempfile (storage.DB_PATH и storage._CONN
  подменяются и восстанавливаются после каждого теста).
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bot  # noqa: E402
import browser_fetch  # noqa: E402
import promos  # noqa: E402
import sources  # noqa: E402
import storage  # noqa: E402

MINUS = "\u2212"


# ============================================================================
# 1. bot.py
# ============================================================================
class TestBotImport(unittest.TestCase):
    def test_import_does_not_run_main(self):
        """Импорт bot.py безопасен: main() не запускается (нет polling/сети)."""
        src = (HERE / "bot.py").read_text(encoding="utf-8")
        self.assertIn('if __name__ == "__main__":', src)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        for var in ("DEALS_BOT_TOKEN",):
            env.pop(var, None)
        proc = subprocess.run(
            [sys.executable, "-c", "import bot; print('IMPORT_OK')"],
            cwd=str(HERE), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=90,
        )
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}")
        self.assertIn("IMPORT_OK", proc.stdout)
        self.assertNotIn("Deals bot started", proc.stdout + proc.stderr)
        self.assertTrue(callable(bot.main))


class TestBotCategories(unittest.TestCase):
    def _iter_cats(self):
        for gid, gtitle, cats in list(bot.GROUPS) + [bot.PC_GROUP]:
            for ck, title, q in cats:
                yield gid, ck, title, q

    def test_category_codes_unique(self):
        codes = [ck for _, ck, _, _ in self._iter_cats()]
        self.assertEqual(len(codes), len(set(codes)), "дублирующиеся коды категорий")

    def test_non_subgroup_queries_nonempty(self):
        checked = 0
        for gid, ck, title, q in self._iter_cats():
            if q is None:
                self.assertTrue(ck.startswith("__sub__:"),
                                f"категория {ck} без запроса, но это не подгруппа")
                continue
            checked += 1
            self.assertIsInstance(q, str, f"{gid}/{ck}: запрос не строка")
            self.assertTrue(q.strip(), f"{gid}/{ck}: пустой поисковый запрос")
        self.assertGreater(checked, 30)
        # подгруппа-ссылка в электронике существует
        self.assertTrue(any(ck.startswith("__sub__:") and ck.split(":", 1)[1] == bot.PC_GROUP[0]
                            for _, ck, _, q in self._iter_cats() if q is None))

    def test_no_mixed_script_inside_word(self):
        bad = []
        for gid, ck, title, q in self._iter_cats():
            if not q:
                continue
            for tok in q.split():
                has_cyr = re.search(r"[А-Яа-яЁё]", tok)
                has_lat = re.search(r"[A-Za-z]", tok)
                if has_cyr and has_lat:
                    bad.append(f"{gid}/{ck}: {q!r} (слово {tok!r})")
        self.assertEqual(bad, [], "латинские буквы внутри русских слов: " + "; ".join(bad))

    def test_tire_query_is_shina(self):
        found = bot._find_cat("wildberries", "tire")
        self.assertIsNotNone(found, "категория tire не найдена")
        self.assertEqual(found[4], "шина", f"запрос категории tire должен быть 'шина', получено {found[4]!r}")

    def test_groups_for_games(self):
        """Для игровых площадок возвращаются игровые группы, а не бытовые GROUPS.

        cheapshark — полный CHEAP_GROUPS; steam/gog — игровая группа «games»
        (SIMPLE_GAME_GROUPS, если она определена в bot.py, иначе CHEAP_GROUPS).
        """
        cheap = bot._groups_for("cheapshark")
        self.assertEqual(cheap, bot.CHEAP_GROUPS)
        for key in ("steam", "gog"):
            with self.subTest(key=key):
                groups = bot._groups_for(key)
                self.assertNotEqual(groups, bot.GROUPS,
                                    f"_groups_for({key!r}) вернул неигровые GROUPS")
                self.assertTrue(groups, f"_groups_for({key!r}) пуст")
                self.assertTrue(all(g[1] == "🎮 Игровые товары" or g[0] in ("games", "pc", "pc_game")
                                    for g in groups),
                                f"_groups_for({key!r}) содержит неигровые группы: "
                                f"{[g[0] for g in groups]}")
                game = [g for g in groups if g[0] == "games"]
                self.assertTrue(game, f"_groups_for({key!r}) не содержит группу games")
                self.assertTrue(game[0][2], f"_groups_for({key!r}): у группы games нет категорий")
                allowed = [bot.CHEAP_GROUPS]
                simple = getattr(bot, "SIMPLE_GAME_GROUPS", None)
                if simple is not None:
                    allowed.append(simple)
                self.assertIn(list(groups), [list(a) for a in allowed],
                              f"_groups_for({key!r}) должен возвращать игровые группы "
                              f"(CHEAP_GROUPS или SIMPLE_GAME_GROUPS)")

    def test_groups_for_wildberries(self):
        self.assertEqual(bot._groups_for("wildberries"), bot.GROUPS)

    def test_all_groups_wildberries_includes_pc_group(self):
        groups = bot._all_groups("wildberries")
        self.assertIn(bot.PC_GROUP, groups)
        self.assertTrue(any(g[0] == "pc" for g in groups))

    def test_find_cat_pc_mouse(self):
        found = bot._find_cat("wildberries", "pc_mouse")
        self.assertIsNotNone(found)
        gid, gtitle, ck, title, q = found
        self.assertEqual(gid, "pc")
        self.assertEqual(ck, "pc_mouse")
        self.assertTrue(q and q.strip())

    def test_cats_kb_electronics_has_pc_subgroup_button(self):
        kb = bot.cats_kb("wildberries", "electronics")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn("grp:wildberries:pc", cbs)
        self.assertIn("cat:wildberries:iphone", cbs)

    def test_cats_kb_pc_has_back_to_electronics(self):
        kb = bot.cats_kb("wildberries", "pc")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn("cat:wildberries:pc_mouse", cbs)
        self.assertIn("grp:wildberries:electronics", cbs)
        self.assertIn("menu", cbs)

    def test_category_sections_cover_all_groups(self):
        sections = getattr(bot, "CATEGORY_SECTIONS", None)
        self.assertTrue(sections, "в bot.py не заданы CATEGORY_SECTIONS")
        sids = [sid for sid, stitle, gids in sections]
        self.assertEqual(len(sids), len(set(sids)), "дублирующиеся коды разделов")
        group_ids = [g[0] for g in bot.GROUPS]
        seen = []
        for sid, stitle, gids in sections:
            self.assertTrue(stitle.strip())
            self.assertTrue(gids)
            for gid in gids:
                self.assertIn(gid, group_ids, f"раздел {sid}: неизвестная группа {gid}")
                seen.append(gid)
        self.assertEqual(sorted(seen), sorted(group_ids),
                         "каждая группа должна входить ровно в один раздел")

    def test_sections_only_for_regular_stores(self):
        for key in ("cheapshark", "steam", "gog"):
            self.assertEqual(bot._sections_for(key), [],
                             f"{key}: у игровых магазинов не должно быть разделов")
        self.assertEqual(bot._sections_for("wildberries"), bot.CATEGORY_SECTIONS)

    def test_groups_kb_regular_store_shows_sections(self):
        kb = bot.groups_kb("wildberries")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        for sid in ("games", "food", "electronics", "goods"):
            self.assertIn(f"sect:wildberries:{sid}", cbs)
        self.assertIn("menu", cbs)

    def test_groups_kb_game_store_shows_groups(self):
        kb = bot.groups_kb("cheapshark")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn("grp:cheapshark:games", cbs)
        self.assertNotIn("sect:cheapshark:games", cbs)

    def test_section_groups_kb_food(self):
        kb = bot.section_groups_kb("wildberries", "food")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn("grp:wildberries:food_west", cbs)
        self.assertIn("grp:wildberries:food_east", cbs)
        self.assertIn("hot_src:wildberries", cbs)
        self.assertIn("menu", cbs)

    def test_cats_kb_back_for_food_group_goes_to_section(self):
        kb = bot.cats_kb("wildberries", "food_west")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn("sect:wildberries:food", cbs)
        self.assertIn("cat:wildberries:prime", cbs)

    def test_single_group_section_back_goes_to_sections(self):
        kb = bot.cats_kb("wildberries", "games")
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        self.assertIn("hot_src:wildberries", cbs)
        self.assertNotIn("sect:wildberries:games", cbs)


class TestBotFormatting(unittest.TestCase):
    def _deal(self, **kw):
        base = dict(source="wildberries", source_title="Wildberries & Co",
                    title="Наушники <Sony> & «pro»", url="https://example.com/1",
                    price=5990.0, old_price=7990.0, discount=25)
        base.update(kw)
        return sources.Deal(**base)

    def test_esc(self):
        self.assertEqual(bot._esc("a & b <c> > d"), "a &amp; b &lt;c&gt; &gt; d")
        self.assertEqual(bot._esc(""), "")
        self.assertEqual(bot._esc(None), "")
        self.assertEqual(bot._esc("обычный текст"), "обычный текст")

    def test_format_deal_html_escaping_and_prices(self):
        d = self._deal()
        text = bot.format_deal(d, 1)
        self.assertIn("<b>1. Наушники &lt;Sony&gt; &amp; «pro»</b>", text)
        self.assertNotIn("<Sony>", text)
        self.assertNotIn("& Co", text.replace("&amp; Co", ""))
        self.assertIn("Wildberries &amp; Co", text)
        self.assertIn("5 990", text)
        self.assertIn("7 990", text)
        self.assertIn("<s>7 990", text)
        self.assertIn("₽", text)
        self.assertIn("25%", text)

    def test_format_deal_no_index(self):
        text = bot.format_deal(self._deal())
        self.assertIn("<b>Наушники &lt;Sony&gt;", text)
        self.assertNotIn("<b>1.", text)

    def test_format_deal_without_old_price_and_discount(self):
        text = bot.format_deal(self._deal(old_price=None, discount=0), 2)
        self.assertNotIn("<s>", text)
        self.assertNotIn("%", text)
        self.assertIn("5 990", text)

    def test_format_deal_old_price_not_greater_is_hidden(self):
        text = bot.format_deal(self._deal(price=5000.0, old_price=4000.0, discount=0), 3)
        self.assertNotIn("<s>", text)

    def test_deals_keyboard_limits_and_menu(self):
        deals = [self._deal(title=f"Товар номер {i}", url=f"https://example.com/{i}")
                 for i in range(bot.MAX_DEALS_PER_MESSAGE + 4)]
        kb = bot.deals_keyboard(deals)
        self.assertIsNotNone(kb)
        rows = kb.inline_keyboard
        # не больше MAX_DEALS_PER_MESSAGE строк товаров + строка меню
        self.assertLessEqual(len(rows), bot.MAX_DEALS_PER_MESSAGE + 1)
        self.assertEqual(len(rows), bot.MAX_DEALS_PER_MESSAGE + 1)
        menu_buttons = [b for row in rows for b in row if b.callback_data == "menu"]
        self.assertEqual(len(menu_buttons), 1)
        self.assertIn(menu_buttons[0], rows[-1])
        buy_buttons = [b for row in rows for b in row if (b.callback_data or "").startswith("buy:")]
        store_buttons = [b for row in rows for b in row if (b.callback_data or "").startswith("storego:")]
        self.assertEqual(len(buy_buttons), bot.MAX_DEALS_PER_MESSAGE)
        self.assertEqual(len(store_buttons), bot.MAX_DEALS_PER_MESSAGE)
        for b in buy_buttons + store_buttons:
            self.assertLessEqual(len(b.callback_data.encode("utf-8")), 64)

    def test_deals_keyboard_few_deals(self):
        kb = bot.deals_keyboard([self._deal(), self._deal(url="https://example.com/2")])
        rows = kb.inline_keyboard
        self.assertEqual(len(rows), 3)
        self.assertTrue(any(b.callback_data == "menu" for b in rows[-1]))

    def test_donate_keyboard_and_menu(self):
        kb = bot.donate_kb()
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
        for amount in bot.DONATE_OPTIONS:
            self.assertIn(f"donate:{amount}", cbs)
        self.assertIn("menu", cbs)
        menu_cbs = [b.callback_data for row in bot.main_menu().inline_keyboard
                    for b in row if b.callback_data]
        self.assertIn("donate", menu_cbs)
        self.assertIn("donate", [c.command for c in bot.BASE_COMMANDS])


# ============================================================================
# 2. browser_fetch.py — чистые функции парсинга
# ============================================================================
class TestBrowserHelpers(unittest.TestCase):
    def test_price_to_float(self):
        cases = {
            "1 299 ₽": 1299.0,
            "1\u00a0299 ₽": 1299.0,
            "1 299,50 ₽": 1299.5,
            "12,34": 12.34,
            "US $ 12.34": 12.34,
            "2 490": 2490.0,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertAlmostEqual(browser_fetch._price_to_float(raw), expected, places=2)
        self.assertIsNone(browser_fetch._price_to_float(""))
        self.assertIsNone(browser_fetch._price_to_float(None))
        self.assertIsNone(browser_fetch._price_to_float("мало"))

    def test_discount(self):
        self.assertEqual(browser_fetch._discount(80, 100), 20)
        self.assertEqual(browser_fetch._discount(5990, 7990), 25)
        self.assertEqual(browser_fetch._discount(100, 100), 0)
        self.assertEqual(browser_fetch._discount(100, 80), 0)
        self.assertEqual(browser_fetch._discount(None, 100), 0)
        self.assertEqual(browser_fetch._discount(0, 100), 0)
        self.assertEqual(browser_fetch._discount(50, None), 0)


class TestWbParse(unittest.TestCase):
    def test_typical_card(self):
        cards = [{
            "nm": "123456789",
            "href": "https://www.wildberries.ru/catalog/123456789/detail.aspx",
            "name": "Наушники TWS",
            "price": "2 490 ₽",
            "old": "3 990 ₽",
            "text": "",
        }]
        res = browser_fetch._wb_parse(cards, 10)
        self.assertEqual(len(res), 1)
        item = res[0]
        self.assertEqual(item["title"], "Наушники TWS")
        self.assertEqual(item["url"], "https://www.wildberries.ru/catalog/123456789/detail.aspx")
        self.assertEqual(item["price"], 2490.0)
        self.assertEqual(item["old_price"], 3990.0)
        self.assertEqual(item["discount"], 38)

    def test_url_from_nm_when_href_missing(self):
        cards = [{
            "nm": "555",
            "href": "",
            "name": "Клавиатура",
            "price": "1 000 ₽",
            "old": "",
            "text": "",
        }]
        res = browser_fetch._wb_parse(cards, 10)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["url"], "https://www.wildberries.ru/catalog/555/detail.aspx")
        self.assertIsNone(res[0]["old_price"])
        self.assertEqual(res[0]["discount"], 0)

    def test_skips_incomplete_and_respects_limit_and_sort(self):
        cards = [
            {"nm": "1", "href": "", "name": "Без цены", "price": "", "old": "", "text": ""},
            {"nm": "2", "href": "", "name": "Без ссылки и без nm", "price": "", "old": "", "text": ""},
            {"nm": "", "href": "", "name": "", "price": "100 ₽", "old": "", "text": ""},
            {"nm": "3", "href": "https://www.wildberries.ru/catalog/3/detail.aspx",
             "name": "Товар А", "price": "900 ₽", "old": "1000 ₽", "text": ""},
            {"nm": "4", "href": "https://www.wildberries.ru/catalog/4/detail.aspx",
             "name": "Товар Б", "price": "500 ₽", "old": "1000 ₽", "text": ""},
        ]
        res = browser_fetch._wb_parse(cards, 10)
        self.assertEqual([r["title"] for r in res], ["Товар Б", "Товар А"])
        self.assertEqual(res[0]["discount"], 50)
        self.assertEqual(len(browser_fetch._wb_parse(cards, 1)), 1)


class TestCitilinkParse(unittest.TestCase):
    def test_typical_card(self):
        cards = [{
            "href": "https://www.citilink.ru/product/naushniki-123/",
            "name": "Наушники Sony WH-1000XM5 [WH1000XM5B]",
            "text": "5 990 ₽ | 7 990 ₽ | -25% | В корзину",
        }]
        res = browser_fetch._citilink_parse(cards, 10)
        self.assertEqual(len(res), 1)
        item = res[0]
        self.assertEqual(item["title"], "Наушники Sony WH-1000XM5")
        self.assertEqual(item["url"], "https://www.citilink.ru/product/naushniki-123/")
        self.assertEqual(item["price"], 5990.0)
        self.assertEqual(item["old_price"], 7990.0)
        self.assertEqual(item["discount"], 25)

    def test_name_fallback_from_text(self):
        cards = [{
            "href": "https://www.citilink.ru/product/monitor-456/",
            "name": "",
            "text": "Монитор LG UltraGear 27 | 24 990 ₽ | 31 990 ₽ | В корзину | ·",
        }]
        res = browser_fetch._citilink_parse(cards, 10)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["title"], "Монитор LG UltraGear 27")
        self.assertEqual(res[0]["price"], 24990.0)
        self.assertEqual(res[0]["old_price"], 31990.0)
        self.assertEqual(res[0]["discount"], browser_fetch._discount(24990.0, 31990.0))

    def test_skips_cards_without_price_or_href(self):
        cards = [
            {"href": "", "name": "Без ссылки", "text": "100 ₽"},
            {"href": "https://www.citilink.ru/product/x/", "name": "Без цены", "text": "цена скоро"},
        ]
        self.assertEqual(browser_fetch._citilink_parse(cards, 10), [])


class TestOzonParse(unittest.TestCase):
    def test_typical_card_with_name(self):
        cards = [{
            "href": "https://www.ozon.ru/product/123/",
            "name": "Наушники Sony WH-1000XM5",
            "text": "Наушники Sony WH-1000XM5 | 5 990 ₽ | 7 990 ₽ | −25% | 120 отзывов",
        }]
        res = browser_fetch._ozon_parse(cards, 10)
        self.assertEqual(len(res), 1)
        item = res[0]
        self.assertEqual(item["title"], "Наушники Sony WH-1000XM5")
        self.assertEqual(item["url"], "https://www.ozon.ru/product/123/")
        self.assertEqual(item["price"], 5990.0)
        self.assertEqual(item["old_price"], 7990.0)
        self.assertEqual(item["discount"], 25)

    def test_name_fallback_from_text(self):
        cards = [{
            "href": "https://www.ozon.ru/product/456/",
            "name": "",
            "text": "Пылесос Dyson V15 Detect | 49 990 ₽ | 59 990 ₽ | 120 отзывов | Осталось 3 шт.",
        }]
        res = browser_fetch._ozon_parse(cards, 10)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["title"], "Пылесос Dyson V15 Detect")
        self.assertEqual(res[0]["price"], 49990.0)
        self.assertEqual(res[0]["old_price"], 59990.0)
        self.assertEqual(res[0]["discount"], browser_fetch._discount(49990.0, 59990.0))

    def test_skips_short_name_and_no_price(self):
        cards = [
            {"href": "https://www.ozon.ru/product/1/", "name": "abc", "text": "100 ₽"},
            {"href": "https://www.ozon.ru/product/2/", "name": "Нормальное название товара", "text": "нет цены"},
            {"href": "", "name": "Нормальное название товара", "text": "100 ₽"},
        ]
        self.assertEqual(browser_fetch._ozon_parse(cards, 10), [])


class TestMvideoParse(unittest.TestCase):
    def test_typical_card(self):
        cards = [{
            "href": "/products/2001",
            "sale": "",
            "priceText": "5 990 ₽ | 7 990 ₽",
            "text": "Наушники Sony WH-1000XM5 | 5 990 ₽ | 7 990 ₽ | В корзину",
        }]
        res = browser_fetch._mvideo_parse(cards, 10)
        self.assertEqual(len(res), 1)
        item = res[0]
        self.assertEqual(item["title"], "Наушники Sony WH-1000XM5")
        self.assertEqual(item["url"], "https://www.mvideo.ru/products/2001")
        self.assertEqual(item["price"], 5990.0)
        self.assertEqual(item["old_price"], 7990.0)
        self.assertEqual(item["discount"], 25)

    def test_dedup_and_absolute_url(self):
        cards = [
            {"href": "https://www.mvideo.ru/products/3001", "sale": "",
             "priceText": "2 000 ₽", "text": "Телевизор Samsung 55 | 2 000 ₽"},
            {"href": "https://www.mvideo.ru/products/3001", "sale": "",
             "priceText": "2 000 ₽", "text": "Телевизор Samsung 55 | 2 000 ₽"},
        ]
        res = browser_fetch._mvideo_parse(cards, 10)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["url"], "https://www.mvideo.ru/products/3001")
        self.assertEqual(res[0]["price"], 2000.0)
        self.assertIsNone(res[0]["old_price"])
        self.assertEqual(res[0]["discount"], 0)


class TestYandexParse(unittest.TestCase):
    def test_typical_card(self):
        cards = [{
            "href": "https://market.yandex.ru/product--naushniki/123",
            "name": "Наушники Sony WH-1000XM5",
            "price": "5 990 ₽",
            "text": "Наушники Sony WH-1000XM5 | 5 990 ₽ | 7 990 ₽ | −25%",
        }]
        res = browser_fetch._yandex_parse(cards, 10)
        self.assertEqual(len(res), 1)
        item = res[0]
        self.assertEqual(item["title"], "Наушники Sony WH-1000XM5")
        self.assertEqual(item["url"], "https://market.yandex.ru/product--naushniki/123")
        self.assertEqual(item["price"], 5990.0)
        self.assertEqual(item["old_price"], 7990.0)
        self.assertEqual(item["discount"], 25)

    def test_skips_without_href_or_name_or_price(self):
        cards = [
            {"href": "", "name": "Товар", "price": "", "text": "100 ₽"},
            {"href": "https://market.yandex.ru/product--x/1", "name": "", "price": "", "text": "100 ₽"},
            {"href": "https://market.yandex.ru/product--y/2", "name": "Товар без цены", "price": "", "text": "скоро"},
        ]
        self.assertEqual(browser_fetch._yandex_parse(cards, 10), [])

    def test_minus_100_percent_no_zero_division(self):
        """Скидка −100% при наличии цены не должна приводить к ZeroDivisionError."""
        for dash in ("\u2212", "-", "\u2013"):
            with self.subTest(dash=hex(ord(dash))):
                cards = [{
                    "href": "https://market.yandex.ru/product--test/555",
                    "name": "Наушники HyperX Cloud",
                    "price": "",
                    "text": f"Наушники HyperX Cloud | 1 000 ₽ | {dash}100%",
                }]
                try:
                    res = browser_fetch._yandex_parse(cards, 10)
                except ZeroDivisionError:
                    self.fail(f"_yandex_parse упал с ZeroDivisionError при '{dash}100%'")
                self.assertIsInstance(res, list)
                self.assertLessEqual(len(res), 1)
                if res:
                    self.assertEqual(res[0]["price"], 1000.0)
                    self.assertTrue(res[0]["old_price"] is None or res[0]["old_price"] > res[0]["price"])


class TestAliParse(unittest.TestCase):
    def test_usd_price_currency_dollar(self):
        cards = [{
            "href": "https://www.aliexpress.ru/item/100500.html",
            "name": "Беспроводные наушники TWS",
            "price": "US $ 12.34",
            "text": "Беспроводные наушники TWS | US $ 12.34",
            "img": "",
        }]
        res = browser_fetch._ali_parse(cards, 10)
        self.assertEqual(len(res), 1)
        item = res[0]
        self.assertEqual(item["title"], "Беспроводные наушники TWS")
        self.assertEqual(item["url"], "https://www.aliexpress.ru/item/100500.html")
        self.assertAlmostEqual(item["price"], 12.34, places=2)
        self.assertIn("currency", item, "в результате _ali_parse нет поля currency")
        self.assertEqual(item["currency"], "$")

    def test_rub_price_currency_ruble(self):
        cards = [{
            "href": "https://www.aliexpress.ru/item/100501.html",
            "name": "Беспроводные наушники TWS",
            "price": "",
            "text": "Беспроводные наушники TWS | 1 299 ₽",
            "img": "",
        }]
        res = browser_fetch._ali_parse(cards, 10)
        self.assertEqual(len(res), 1)
        item = res[0]
        self.assertEqual(item["price"], 1299.0)
        self.assertIn("currency", item, "в результате _ali_parse нет поля currency")
        self.assertEqual(item["currency"], "₽")

    def test_discount_and_skip_rules(self):
        cards = [
            {"href": "", "name": "Беспроводные наушники TWS", "price": "US $ 5", "text": "", "img": ""},
            {"href": "https://www.aliexpress.ru/item/1.html", "name": "abc", "price": "US $ 5", "text": "", "img": ""},
            {"href": "https://www.aliexpress.ru/item/2.html", "name": "Умные часы Xiaomi",
             "price": "", "text": "Умные часы Xiaomi | 2 000 ₽ | -50%", "img": ""},
        ]
        res = browser_fetch._ali_parse(cards, 10)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["discount"], 50)
        self.assertEqual(res[0]["old_price"], 4000.0)


class TestLentaParse(unittest.TestCase):
    def test_typical_card(self):
        cards = [{
            "href": "https://lenta.com/product/moloko-123/",
            "name": "Молоко Простоквашино 2,5%",
            "text": "Молоко Простоквашино 2,5%\n90 ₽\n120 ₽",
        }]
        res = browser_fetch._lenta_parse(cards, 10)
        self.assertEqual(len(res), 1)
        item = res[0]
        self.assertEqual(item["title"], "Молоко Простоквашино 2,5%")
        self.assertEqual(item["url"], "https://lenta.com/product/moloko-123/")
        self.assertEqual(item["price"], 90.0)
        self.assertEqual(item["old_price"], 120.0)
        self.assertEqual(item["discount"], 25)

    def test_empty_name_with_cyrillic_ge_in_title(self):
        """Название с буквой «г» должно извлекаться, даже если name пустой."""
        cards = [{
            "href": "https://lenta.com/product/naushniki-123/",
            "name": "",
            "text": "Игровые наушники HyperX Cloud Gaming\n2 999 ₽\n3 499 ₽",
        }]
        res = browser_fetch._lenta_parse(cards, 10)
        self.assertEqual(len(res), 1, "карточка с буквой «г» в названии пропущена")
        item = res[0]
        self.assertEqual(item["title"], "Игровые наушники HyperX Cloud Gaming")
        self.assertEqual(item["price"], 2999.0)
        self.assertEqual(item["old_price"], 3499.0)
        self.assertEqual(item["discount"], browser_fetch._discount(2999.0, 3499.0))

    def test_skips_without_href_or_price(self):
        cards = [
            {"href": "", "name": "Товар", "text": "100 ₽"},
            {"href": "https://lenta.com/product/x/", "name": "Товар", "text": "скоро в продаже"},
        ]
        self.assertEqual(browser_fetch._lenta_parse(cards, 10), [])


# ============================================================================
# 3. sources.py
# ============================================================================
class TestSources(unittest.TestCase):
    def test_deal_uid(self):
        d = sources.Deal(source="wildberries", source_title="Wildberries",
                         title="Наушники", url="https://www.wildberries.ru/catalog/1/detail.aspx",
                         price=100.0)
        self.assertEqual(d.uid, "wildberries:https://www.wildberries.ru/catalog/1/detail.aspx")
        self.assertEqual(d.currency, "₽")
        self.assertIsNone(d.old_price)
        self.assertEqual(d.discount, 0)

    def test_to_float(self):
        self.assertAlmostEqual(sources._to_float("1 299 ₽"), 1299.0)
        self.assertAlmostEqual(sources._to_float("1 299,50 ₽"), 1299.5)
        self.assertAlmostEqual(sources._to_float("1\u00a0299"), 1299.0)
        self.assertEqual(sources._to_float(12), 12.0)
        self.assertEqual(sources._to_float(12.5), 12.5)
        self.assertIsNone(sources._to_float(None))
        self.assertIsNone(sources._to_float(""))
        self.assertIsNone(sources._to_float("abc"))

    def test_discount(self):
        self.assertEqual(sources._discount(80, 100), 20)
        self.assertEqual(sources._discount(100, 100), 0)
        self.assertEqual(sources._discount(100, 80), 0)
        self.assertEqual(sources._discount(None, 100), 0)
        self.assertEqual(sources._discount(0, 100), 0)
        self.assertEqual(sources._discount(100, 80, fallback=30), 30)
        self.assertEqual(sources._discount(80, 100, fallback=30), 20)
        self.assertEqual(sources._discount(None, None, fallback=None), 0)

    def test_source_map_contains_all_expected_keys(self):
        expected = {
            "wildberries", "ozon", "kuper", "megamarket", "mvideo", "dns", "citilink",
            "yandex", "aliexpress", "lenta", "cheapshark", "steam", "gog",
        }
        self.assertTrue(expected.issubset(set(sources.SOURCE_MAP.keys())),
                        f"нет ключей: {expected - set(sources.SOURCE_MAP.keys())}")
        for key in expected:
            self.assertEqual(sources.SOURCE_MAP[key].key, key)
            self.assertTrue(sources.SOURCE_MAP[key].title.strip())
        self.assertEqual({s.key for s in sources.SOURCES}, set(sources.SOURCE_MAP.keys()))
        self.assertEqual(len(sources.SOURCES), len(sources.SOURCE_MAP))


# ============================================================================
# 4. promos.py
# ============================================================================
class TestPromos(unittest.TestCase):
    def _html(self, items):
        return ('<html><head><script>window.__DATA__ = {"shop":{"slug":"wildberries"},'
                '"coupons":' + json.dumps(items, ensure_ascii=False) +
                ',"total":5};</script></head><body>ok</body></html>')

    def test_fmt_discount(self):
        self.assertEqual(promos._fmt_discount({"discountPercent": 20}), MINUS + "20%")
        self.assertEqual(promos._fmt_discount({"discountPercent": "15"}), MINUS + "15%")
        self.assertEqual(promos._fmt_discount({"discountPercent": 0, "discountAmount": "500"}),
                         MINUS + "500 ₽")
        self.assertEqual(promos._fmt_discount({"discountPercent": 0, "discountAmount": "1 500"}),
                         MINUS + "1500 ₽")
        self.assertEqual(promos._fmt_discount({"discountAmount": "100,5"}),
                         MINUS + "100.50 ₽")
        self.assertEqual(promos._fmt_discount({}), "")
        self.assertEqual(promos._fmt_discount({"discountPercent": None, "discountAmount": ""}), "")
        self.assertEqual(promos._fmt_discount({"discountPercent": "abc", "discountAmount": "abc"}), "")

    def test_parse_shop_page_filters_and_normalizes(self):
        items = [
            {
                "couponId": 101,
                "promoCode": "SALE20",
                "title": "Скидка 20% на всё",
                "discountPercent": 20,
                "discountAmount": None,
                "description": "  Описание промокода  ",
                "url": "\\/shops\\/wildberries\\/coupon\\/101",
                "endDate": 1900000000,
                "daysLeft": 5,
            },
            {
                "couponId": 102,
                "promoCode": "500RUB",
                "title": "500 рублей скидка",
                "discountPercent": 0,
                "discountAmount": "500",
                "url": "/coupon/102",
            },
            {"promoCode": "   ", "title": "Пустой код"},
            {"promoCode": "не требуется", "title": "Без кода"},
            {"promoCode": "Не требуется", "title": "Без кода 2"},
            {"promoCode": "NOHASH", "title": ""},
            {"promoCode": "URL2", "title": "Невалидная ссылка", "url": "javascript:alert(1)"},
            "not-a-dict",
            {"promoCode": "FULLURL", "title": "Абсолютная ссылка",
             "url": "https://promokod.pikabu.ru/shops/ozon/5"},
        ]
        html = self._html(items)
        res = promos.parse_shop_page(html, "wildberries", "Wildberries")
        self.assertEqual(len(res), 4, f"ожидалось 4 промокода, получено {len(res)}")
        self.assertTrue(all(isinstance(p, promos.Promo) for p in res))

        p1, p2, p3, p4 = res

        self.assertEqual(p1.uid, "pikabu:wildberries:101")
        self.assertEqual(p1.shop_key, "wildberries")
        self.assertEqual(p1.shop_title, "Wildberries")
        self.assertEqual(p1.title, "Скидка 20% на всё")
        self.assertEqual(p1.code, "SALE20")
        self.assertEqual(p1.discount, MINUS + "20%")
        self.assertEqual(p1.description, "Описание промокода")
        self.assertEqual(p1.url, "https://promokod.pikabu.ru/shops/wildberries/coupon/101")
        self.assertEqual(p1.expires_at, 1900000000)
        self.assertEqual(p1.days_left, 5)
        self.assertEqual(p1.source, "pikabu")

        self.assertEqual(p2.uid, "pikabu:wildberries:102")
        self.assertEqual(p2.code, "500RUB")
        self.assertEqual(p2.discount, MINUS + "500 ₽")
        self.assertEqual(p2.url, "https://promokod.pikabu.ru/coupon/102")
        self.assertEqual(p2.expires_at, 0)
        self.assertEqual(p2.days_left, 0)

        self.assertEqual(p3.uid, "pikabu:wildberries:URL2")
        self.assertEqual(p3.url, "")
        self.assertEqual(p4.uid, "pikabu:wildberries:FULLURL")
        self.assertEqual(p4.url, "https://promokod.pikabu.ru/shops/ozon/5")

    def test_parse_shop_page_no_coupons(self):
        self.assertEqual(promos.parse_shop_page("<html>нет данных</html>", "ozon", "Ozon"), [])
        self.assertEqual(promos.parse_shop_page("", "ozon", "Ozon"), [])

    def test_parse_shop_page_corrupted_json(self):
        html = '<script>"coupons":[{"promoCode":"X","title":"Y"</script>'
        self.assertEqual(promos.parse_shop_page(html, "ozon", "Ozon"), [])


# ============================================================================
# 5. storage.py — временная БД
# ============================================================================
class TestStorage(unittest.TestCase):
    def setUp(self):
        self._old_db_path = storage.DB_PATH
        self._old_conn = storage._CONN
        self._tmpdir = tempfile.mkdtemp(prefix="deals_bot_test_")
        storage.DB_PATH = os.path.join(self._tmpdir, "deals_test.db")
        storage._CONN = None
        self.assertNotEqual(os.path.normcase(os.path.abspath(storage.DB_PATH)),
                            os.path.normcase(os.path.abspath(self._old_db_path)))
        storage.init_db()

    def tearDown(self):
        conn = storage._CONN
        storage._CONN = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        storage.DB_PATH = self._old_db_path
        storage._CONN = self._old_conn
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_init_db_is_idempotent(self):
        storage.init_db()
        storage.init_db()
        storage.ensure_user(1)
        self.assertIn(1, storage.all_user_ids())

    def test_ensure_user_defaults(self):
        storage.ensure_user(42)
        storage.ensure_user(42)
        self.assertEqual(storage.all_user_ids(), [42])
        self.assertEqual(storage.get_min_discount(42), 15)
        self.assertEqual(storage.get_min_discount(999), 15)

    def test_min_discount_get_set(self):
        storage.ensure_user(42)
        storage.set_min_discount(42, 30)
        self.assertEqual(storage.get_min_discount(42), 30)
        storage.set_min_discount(42, 0)
        self.assertEqual(storage.get_min_discount(42), 0)
        storage.set_min_discount(777, 50)
        self.assertEqual(storage.get_min_discount(777), 50)

    def test_watch_add_duplicate_remove(self):
        self.assertTrue(storage.add_watch(42, "наушники"))
        self.assertFalse(storage.add_watch(42, "наушники"))
        self.assertEqual(storage.get_watches(42), ["наушники"])
        self.assertTrue(storage.add_watch(42, "пылесос"))
        self.assertEqual(set(storage.get_watches(42)), {"наушники", "пылесос"})
        self.assertTrue(storage.remove_watch(42, "наушники"))
        self.assertFalse(storage.remove_watch(42, "наушники"))
        self.assertEqual(storage.get_watches(42), ["пылесос"])
        self.assertEqual(storage.get_watches(999), [])

    def test_toggle_sub_and_get_subs(self):
        self.assertEqual(storage.get_subs(42), [])
        self.assertTrue(storage.toggle_sub(42, "ozon"))
        self.assertTrue(storage.toggle_sub(42, "wildberries"))
        self.assertEqual(set(storage.get_subs(42)), {"ozon", "wildberries"})
        self.assertFalse(storage.toggle_sub(42, "ozon"))
        self.assertEqual(storage.get_subs(42), ["wildberries"])

    def test_save_cache_and_seen(self):
        deals = [
            sources.Deal(source="ozon", source_title="Ozon", title="Товар 1",
                         url="https://www.ozon.ru/product/1/", price=100.0, old_price=200.0,
                         discount=50, currency="₽"),
            sources.Deal(source="ozon", source_title="Ozon", title="Товар 2",
                         url="https://www.ozon.ru/product/2/", price=50.0, discount=10),
        ]
        storage.save_cache(deals)
        storage.save_cache([sources.Deal(source="ozon", source_title="Ozon", title="Товар 1 (обновлён)",
                                         url="https://www.ozon.ru/product/1/", price=90.0, discount=55)])
        row = storage._conn().execute(
            "SELECT title, price, discount FROM cache WHERE uid=?", (deals[0].uid,)).fetchone()
        self.assertEqual(row["title"], "Товар 1 (обновлён)")
        self.assertEqual(row["price"], 90.0)
        self.assertEqual(row["discount"], 55)

        self.assertFalse(storage.is_seen(42, deals[0].uid))
        storage.mark_seen(42, [deals[1].uid])
        self.assertTrue(storage.is_seen(42, deals[1].uid))
        storage.mark_seen(42, [deals[1].uid])
        self.assertFalse(storage.is_seen(43, deals[1].uid))

    def test_save_promos_returns_only_new_uids(self):
        p1 = promos.Promo(uid="pikabu:wildberries:1", shop_key="wildberries",
                          shop_title="Wildberries", title="Скидка 20%", code="SALE20",
                          discount=MINUS + "20%", description="d", url="https://example.com/1")
        p2 = promos.Promo(uid="pikabu:ozon:2", shop_key="ozon", shop_title="Ozon",
                          title="300 рублей", code="OZON300", discount=MINUS + "300 ₽",
                          url="https://example.com/2", expires_at=0)

        self.assertEqual(storage.save_promos([p1]), [p1.uid])
        self.assertEqual(storage.promo_count(), 1)
        self.assertEqual(storage.save_promos([p1]), [], "повторное сохранение не должно давать новых")

        p1_new = promos.Promo(uid=p1.uid, shop_key="wildberries", shop_title="Wildberries",
                              title="Скидка 25% (обновлено)", code="SALE25", discount=MINUS + "25%",
                              url="https://example.com/1")
        self.assertEqual(storage.save_promos([p1_new]), [])
        self.assertEqual(storage.promo_count(), 1)

        self.assertEqual(storage.save_promos([p1_new, p2]), [p2.uid])
        self.assertEqual(storage.promo_count(), 2)

        all_rows = storage.get_promos()
        self.assertEqual({r["uid"] for r in all_rows}, {p1.uid, p2.uid})
        ozon_rows = storage.get_promos(shop_key="ozon")
        self.assertEqual(len(ozon_rows), 1)
        self.assertEqual(ozon_rows[0]["uid"], p2.uid)
        self.assertEqual(ozon_rows[0]["title"], "300 рублей")
        self.assertEqual(ozon_rows[0]["code"], "OZON300")

        updated = [r for r in storage.get_promos(limit=10) if r["uid"] == p1.uid][0]
        self.assertEqual(updated["title"], "Скидка 25% (обновлено)")
        self.assertEqual(updated["code"], "SALE25")
        self.assertEqual(len(storage.get_promos(limit=1)), 1)
        self.assertEqual(storage.get_promos(shop_key="nonexistent"),
                         [])

    def test_meta_get_set(self):
        self.assertIsNone(storage.get_meta("missing_key"))
        self.assertEqual(storage.get_meta("missing_key", "def"), "def")
        storage.set_meta("promos_seeded", "1")
        self.assertEqual(storage.get_meta("promos_seeded"), "1")
        storage.set_meta("promos_seeded", "0")
        self.assertEqual(storage.get_meta("promos_seeded", "x"), "0")

    def test_cleanup_seen_does_not_raise_and_removes_old(self):
        storage.ensure_user(42)
        d = sources.Deal(source="ozon", source_title="Ozon", title="Товар",
                         url="https://www.ozon.ru/product/9/", price=10.0)
        storage.save_cache([d])
        storage.mark_seen(42, [d.uid])
        storage.cleanup_seen()
        self.assertTrue(storage.is_seen(42, d.uid), "свежая запись seen не должна удаляться")

        old_ts = int(time.time()) - 40 * 86400
        c = storage._conn()
        c.execute("UPDATE seen SET sent_at=?", (old_ts,))
        c.execute("UPDATE cache SET fetched_at=?", (old_ts,))
        c.commit()
        storage.cleanup_seen()
        self.assertFalse(storage.is_seen(42, d.uid))
        self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM cache").fetchone()["n"], 0)

    def test_cleanup_promos_does_not_raise_and_removes_expired(self):
        now = int(time.time())
        active = promos.Promo(uid="pikabu:wildberries:10", shop_key="wildberries",
                              shop_title="Wildberries", title="Активный", code="ACTIVE",
                              expires_at=now + 86400 * 30)
        expired = promos.Promo(uid="pikabu:wildberries:11", shop_key="wildberries",
                               shop_title="Wildberries", title="Просроченный", code="OLD",
                               expires_at=now - 100)
        no_expiry = promos.Promo(uid="pikabu:wildberries:12", shop_key="wildberries",
                                 shop_title="Wildberries", title="Бессрочный", code="FOREVER",
                                 expires_at=0)
        storage.save_promos([active, expired, no_expiry])
        storage.cleanup_promos()
        remaining = {r["uid"] for r in storage.get_promos(limit=100)}
        self.assertNotIn(expired.uid, remaining)
        self.assertIn(active.uid, remaining)
        self.assertIn(no_expiry.uid, remaining)
        self.assertEqual(storage.promo_count(), 2)
        storage.cleanup_promos(days=0)
        self.assertEqual(storage.promo_count(), 2)

    def test_admin_add_list_remove(self):
        self.assertFalse(storage.is_admin(1))
        storage.ensure_admin(1)
        self.assertTrue(storage.is_admin(1))
        self.assertEqual(storage.list_admins(), [1])
        self.assertFalse(storage.add_admin(1, added_by=1))
        self.assertTrue(storage.add_admin(2, added_by=1))
        self.assertEqual(storage.list_admins(), [1, 2])
        self.assertTrue(storage.remove_admin(2))
        self.assertFalse(storage.remove_admin(2))
        self.assertEqual(storage.list_admins(), [1])

    def test_analytics_events_views_clicks_stats(self):
        storage.ensure_user(10)
        storage.ensure_user(20)
        storage.log_event(10, "start")
        storage.log_event(20, "start")
        storage.log_event(10, "search", "наушники")
        storage.log_event(10, "category_view", "wildberries:headphones")
        d1 = sources.Deal(source="wildberries", source_title="Wildberries", title="Наушники A",
                          url="https://example.com/a", price=100, old_price=200, discount=50)
        d2 = sources.Deal(source="ozon", source_title="Ozon", title="Наушники B",
                          url="https://example.com/b", price=80, old_price=100, discount=20)
        storage.register_links([d1, d2])
        storage.log_product_views(10, [d1, d2])
        storage.log_product_views(20, [d1])
        token = storage.link_token(d1.uid, d1.url)
        self.assertIsNotNone(storage.get_link(token))
        self.assertTrue(storage.log_link_click(10, token))
        self.assertTrue(storage.log_link_click(20, token))
        self.assertFalse(storage.log_link_click(10, "bad"))
        storage.log_store_click(10, "wildberries")
        stats = storage.admin_stats(7)
        self.assertEqual(stats["total_users"], 2)
        self.assertEqual(stats["active_users"], 2)
        self.assertEqual(stats["searches"], 1)
        self.assertEqual(stats["views"], 3)
        self.assertEqual(stats["clicks"], 2)
        self.assertEqual(stats["store_clicks"], 1)
        self.assertAlmostEqual(stats["ctr"], 66.7, places=1)
        self.assertAlmostEqual(stats["click_user_rate"], 100.0, places=1)
        self.assertEqual(stats["top_views"][0]["uid"], d1.uid)
        self.assertEqual(stats["top_views"][0]["views"], 2)
        self.assertEqual(stats["top_views"][0]["clicks"], 2)
        self.assertEqual(stats["top_views"][0]["ctr"], 100.0)
        self.assertEqual(stats["top_clicks"][0]["uid"], d1.uid)
        self.assertEqual(stats["top_searches"][0]["query"], "наушники")
        self.assertEqual(stats["top_categories"][0]["category"], "wildberries:headphones")
        self.assertEqual(stats["top_stores"][0]["source"], "wildberries")
        text = bot.format_admin_stats(stats)
        self.assertIn("Админ-панель", text)
        self.assertIn("CTR", text)

    def test_admin_ids_parser(self):
        from types import SimpleNamespace
        msg = SimpleNamespace(
            reply_to_message=SimpleNamespace(from_user=SimpleNamespace(id=111)),
            text="/addadmin 222, 333 @name",
        )
        ids, bad = bot._admin_ids_from_message(msg)
        self.assertEqual(ids, [111, 222, 333])
        self.assertEqual(bad, ["@name"])

    def test_donations_record_and_stats(self):
        storage.ensure_user(10)
        storage.ensure_user(20)
        self.assertTrue(storage.add_donation(10, 25, "XTR", "donate:10:25", "charge-1"))
        self.assertFalse(storage.add_donation(10, 25, "XTR", "donate:10:25", "charge-1"))
        self.assertTrue(storage.add_donation(20, 5, "XTR", "donate:20:5", "charge-2"))
        self.assertTrue(storage.add_donation(20, 10, "XTR", "donate:20:10", "charge-3"))
        ds = storage.donation_stats(7)
        self.assertEqual(ds["stars"], 40)
        self.assertEqual(ds["count"], 3)
        self.assertEqual(ds["donors"], 2)
        self.assertEqual(ds["stars_total"], 40)
        self.assertEqual(ds["count_total"], 3)
        self.assertEqual(ds["top_donors"][0]["user_id"], 10)
        self.assertEqual(ds["top_donors"][0]["stars"], 25)
        stats = storage.admin_stats(7)
        self.assertEqual(stats["donations_stars"], 40)
        self.assertEqual(stats["donations_count"], 3)
        self.assertEqual(stats["donation_donors"], 2)
        self.assertEqual(stats["donations_stars_total"], 40)
        text = bot.format_admin_stats(stats)
        self.assertIn("Донаты", text)
        self.assertIn("40", text)

    def test_chat_messages_tracking(self):
        storage.track_message(100, 5, 1, "user")
        storage.track_message(100, 6, None, "bot")
        storage.track_message(200, 7, 2, "user")
        self.assertEqual(storage.get_chat_message_ids(100), [5, 6])
        self.assertEqual(storage.get_chat_message_ids(200), [7])
        storage.clear_chat_messages(100)
        self.assertEqual(storage.get_chat_message_ids(100), [])
        self.assertEqual(storage.get_chat_message_ids(200), [7])


# ============================================================================
# 5b. цикл обновления скидок и промокодов раз в 4 часа
# ============================================================================
class TestRefreshSchedule(unittest.TestCase):
    def test_refresh_interval_is_4_hours(self):
        self.assertEqual(bot.REFRESH_INTERVAL_HOURS, 4)
        self.assertEqual(bot.REFRESH_INTERVAL, 4 * 3600)
        self.assertEqual(bot.DIGEST_INTERVAL, bot.REFRESH_INTERVAL)
        self.assertEqual(bot.PROMO_INTERVAL, bot.REFRESH_INTERVAL)

    def test_refresh_worker_runs_promos_and_deals(self):
        import inspect
        src = inspect.getsource(bot.refresh_worker)
        self.assertIn("run_promos_cycle", src)
        self.assertIn("run_digest_cycle", src)
        self.assertIn("REFRESH_INTERVAL", src)


class TestRefreshCycles(unittest.IsolatedAsyncioTestCase):
    async def test_run_digest_cycle_skips_users_without_watches(self):
        from unittest import mock
        calls = []

        async def fake_send(bot_obj, uid, manual=False):
            calls.append((uid, manual))

        def fake_watches(uid):
            return ["наушники"] if uid in (1, 3) else []

        with mock.patch.object(bot.storage, "cleanup_seen") as cleanup_mock, \
             mock.patch.object(bot.storage, "all_user_ids", return_value=[1, 2, 3]), \
             mock.patch.object(bot.storage, "get_watches", side_effect=fake_watches), \
             mock.patch.object(bot, "send_digest_to", side_effect=fake_send) as send_mock:
            await bot.run_digest_cycle(None)
        self.assertEqual(calls, [(1, False), (3, False)])
        cleanup_mock.assert_called_once()
        send_mock.assert_any_call(None, 1, manual=False)
        send_mock.assert_any_call(None, 3, manual=False)


class TestChatCleanup(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_deletes_tracked_and_extra_and_clears_chat(self):
        from unittest import mock
        deleted = []

        class FakeBot:
            async def delete_message(self, chat_id, message_id):
                deleted.append((chat_id, message_id))
                if message_id == 99:
                    raise RuntimeError("cannot delete")

        with mock.patch.object(bot.storage, "get_chat_message_ids", return_value=[2, 1]) as get_mock, \
             mock.patch.object(bot.storage, "clear_chat_messages") as clear_mock:
            await bot._cleanup_chat_messages(FakeBot(), 100, extra_ids=[99])
        self.assertEqual(deleted, [(100, 1), (100, 2), (100, 99)])
        get_mock.assert_called_once_with(100)
        clear_mock.assert_called_once_with(100)


# ============================================================================
# 6. токен не захардкожен в bot.py
# ============================================================================
class TestTokenNotHardcoded(unittest.TestCase):
    TOKEN_RE = re.compile(r"\d{8,10}:[A-Za-z0-9_-]{30,}")

    def test_bot_py_has_no_hardcoded_token(self):
        src = (HERE / "bot.py").read_text(encoding="utf-8")
        matches = self.TOKEN_RE.findall(src)
        self.assertEqual(matches, [], "в bot.py найден захардкоженный Telegram-токен; "
                                      "его нужно хранить в token.txt или переменной окружения")

    def test_bot_token_attribute_is_tolerant_to_token_txt(self):
        """Тест не требует DEALS_BOT_TOKEN в окружении: BOT_TOKEN может
        подгружаться из token.txt или быть пустым."""
        if hasattr(bot, "BOT_TOKEN"):
            self.assertIsInstance(bot.BOT_TOKEN, str)
        if hasattr(bot, "get_bot_token"):
            val = bot.get_bot_token()
            self.assertIsInstance(val, str)


if __name__ == "__main__":
    unittest.main(verbosity=2)
