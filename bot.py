# -*- coding: utf-8 -*-
"""
bot.py — Telegram-бот-агрегатор скидок (aiogram 3).

Запуск:
    1) вписать токен в переменную окружения DEALS_BOT_TOKEN (или в BOT_TOKEN ниже);
    2) python bot.py

Возможности:
    /start        — меню
    /search <q>   — поиск скидок по включённым магазинам
    /hot          — категории и скидки сейчас
    /promos       — промокоды по магазинам
    /shops        — подписки на магазины
    /watch <q>    — добавить отслеживаемый запрос (для дайджеста)
    /watches      — список отслеживаемых запросов
    /unwatch <q>  — удалить отслеживаемый запрос
    /digest       — прислать дайджест сейчас
    /settings     — минимальная скидка
    /cancel       — отменить ввод
    /help         — справка
"""
import asyncio
import logging
import os
import time

import aiohttp
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    LinkPreviewOptions,
    Message,
    PreCheckoutQuery,
)

import storage
import promos as promo_src
import browser_fetch
from sources import SOURCE_MAP, SOURCES, Deal, search_all

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, "token.txt")


def _load_token() -> str:
    token = os.getenv("DEALS_BOT_TOKEN", "").strip()
    if token:
        return token
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


BOT_TOKEN = _load_token()
TELEGRAM_API_IP = os.getenv("TELEGRAM_API_IP", "").strip()
OWNER_ADMIN_ID = int(os.getenv("DEALS_BOT_ADMIN_ID", "7764702258"))
DONATE_OPTIONS = (1, 5, 10, 25, 50, 100)
REFRESH_INTERVAL_HOURS = int(os.getenv("REFRESH_INTERVAL_HOURS", "4"))
REFRESH_INTERVAL = REFRESH_INTERVAL_HOURS * 3600
DIGEST_INTERVAL = REFRESH_INTERVAL
PROMO_INTERVAL = REFRESH_INTERVAL
PAGE_LIMIT = 10
MAX_DEALS_PER_MESSAGE = 8

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("deals.bot")

router = Router()
SESSION: aiohttp.ClientSession | None = None


class Form(StatesGroup):
    search_query = State()
    watch_query = State()


class TrackedBot(Bot):
    """Запоминает id отправленных сообщений, чтобы их можно было удалить по «🏠 Меню»."""

    async def __call__(self, method, request_timeout: int | None = None):
        result = await super().__call__(method, request_timeout=request_timeout)
        try:
            if type(method).__name__ in ("SendMessage", "SendInvoice"):
                chat = getattr(result, "chat", None)
                mid = getattr(result, "message_id", None)
                if chat is not None and mid is not None:
                    storage.track_message(chat.id, mid, None, "bot")
        except Exception as e:
            log.warning("track bot message: %s", e)
        return result


class MessageTracker(BaseMiddleware):
    async def __call__(self, handler, event, data):
        try:
            chat = getattr(event, "chat", None)
            mid = getattr(event, "message_id", None)
            if chat is not None and mid is not None:
                from_user = getattr(event, "from_user", None)
                storage.track_message(chat.id, mid, from_user.id if from_user else None, "user")
        except Exception as e:
            log.warning("track user message: %s", e)
        return await handler(event, data)


router.message.outer_middleware(MessageTracker())


# ---------------- форматирование ----------------
def _num(x) -> str:
    if x is None:
        return "—"
    if float(x).is_integer():
        return f"{int(x):,}".replace(",", " ")
    return f"{x:,.2f}".replace(",", " ")


def _short(s: str, n: int = 26) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


STORE_HOME = {
    "wildberries": "https://www.wildberries.ru/",
    "ozon": "https://www.ozon.ru/",
    "citilink": "https://www.citilink.ru/",
    "mvideo": "https://www.mvideo.ru/",
    "cheapshark": "https://www.cheapshark.com/",
    "kuper": "https://kuper.ru/",
    "megamarket": "https://megamarket.ru/",
    "dns": "https://www.dns-shop.ru/",
    "yandex": "https://market.yandex.ru/",
    "aliexpress": "https://www.aliexpress.ru/",
    "lenta": "https://lenta.com/",
    "steam": "https://store.steampowered.com/",
    "gog": "https://www.gog.com/",
}


def format_deal(d: Deal, idx: int | None = None) -> str:
    head = f"<b>{idx}. {_esc(d.title)}</b>" if idx else f"<b>{_esc(d.title)}</b>"
    price = f"<b>{_num(d.price)} {d.currency}</b>"
    old = f" <s>{_num(d.old_price)} {d.currency}</s>" if d.old_price and d.old_price > (d.price or 0) else ""
    disc = f" · <b>−{d.discount}%</b>" if d.discount else ""
    return f"{head}\n{price}{old}{disc} · <i>{_esc(d.source_title)}</i>"


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def deals_keyboard(deals: list[Deal]) -> InlineKeyboardMarkup | None:
    rows = []
    for d in deals[:MAX_DEALS_PER_MESSAGE]:
        token = storage.link_token(d.uid, d.url)
        rows.append([
            InlineKeyboardButton(text=f"🛒 Купить — {_short(d.title, 24)}", callback_data=f"buy:{token}"),
            InlineKeyboardButton(text=f"🏪 {_short(d.source_title, 18)}", callback_data=f"storego:{d.source}"),
        ])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _open_tracked_url(cb: CallbackQuery, url: str, fallback_html: str):
    try:
        await cb.answer(url=url)
    except Exception:
        try:
            await cb.answer()
        except Exception:
            pass
        await cb.message.answer(
            fallback_html,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔗 Открыть", url=url)]]
            ),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(cb: CallbackQuery):
    token = cb.data.split(":", 1)[1] if ":" in cb.data else ""
    link = storage.get_link(token)
    if not link:
        await cb.answer("Ссылка устарела — запусти поиск ещё раз", show_alert=True)
        return
    storage.ensure_user(cb.from_user.id)
    storage.log_link_click(cb.from_user.id, token, link)
    await _open_tracked_url(cb, link["url"],
                            f"🛒 <b>{_esc(link['title'])}</b>\n<code>{_esc(link['url'])}</code>")


@router.callback_query(F.data.startswith("storego:"))
async def cb_storego(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1] if ":" in cb.data else ""
    url = STORE_HOME.get(key)
    if not url:
        await cb.answer("Магазин не найден")
        return
    storage.ensure_user(cb.from_user.id)
    storage.log_store_click(cb.from_user.id, key)
    title = SOURCE_MAP[key].title if key in SOURCE_MAP else key
    await _open_tracked_url(cb, url, f"🏪 <b>{_esc(title)}</b>\n{_esc(url)}")


async def send_deals(target: Message | CallbackQuery, deals: list[Deal], header: str = "🔥 <b>Скидки</b>"):
    bot = target.bot
    if isinstance(target, CallbackQuery):
        if target.message is None:
            return
        chat = target.message.chat
    else:
        chat = target.chat
    if not deals:
        text = header + "\n\nНичего не нашлось."
        if isinstance(target, CallbackQuery):
            await target.message.answer(text, parse_mode=ParseMode.HTML, link_preview_options=LinkPreviewOptions(is_disabled=True))
        else:
            await target.answer(text, parse_mode=ParseMode.HTML, link_preview_options=LinkPreviewOptions(is_disabled=True))
        return
    user_id = target.from_user.id if getattr(target, "from_user", None) else chat.id
    chunks = [deals[i:i + MAX_DEALS_PER_MESSAGE] for i in range(0, len(deals), MAX_DEALS_PER_MESSAGE)]
    for n, chunk in enumerate(chunks):
        text = header + "\n\n" + "\n\n".join(format_deal(d, i + 1) for i, d in enumerate(chunk))
        kb = deals_keyboard(chunk)
        storage.register_links(chunk)
        storage.log_product_views(user_id, chunk)
        await bot.send_message(chat.id, text, parse_mode=ParseMode.HTML, reply_markup=kb,
                               link_preview_options=LinkPreviewOptions(is_disabled=True))
        if n < len(chunks) - 1:
            await asyncio.sleep(0.4)


def status_text(statuses: dict[str, tuple[bool, str]]) -> str:
    bad = []
    for key, (ok, msg) in statuses.items():
        if not ok:
            title = SOURCE_MAP[key].title if key in SOURCE_MAP else key
            bad.append(f"• <i>{_esc(title)}</i> — недоступен: {_esc(msg)}")
    return ("\n".join(bad)) if bad else ""


def enabled_sources(user_id: int) -> list[str]:
    subs = storage.get_subs(user_id)
    return subs if subs else [s.key for s in SOURCES]


# ---------------- меню ----------------
def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔥 Скидки сейчас", callback_data="hot"),
         InlineKeyboardButton(text="🔎 Поиск", callback_data="search")],
        [InlineKeyboardButton(text="🏷 Промокоды", callback_data="promos"),
         InlineKeyboardButton(text="🏪 Магазины", callback_data="shops")],
        [InlineKeyboardButton(text="👁 Отслеживаемое", callback_data="watches"),
         InlineKeyboardButton(text="📦 Дайджест", callback_data="digest")],
        [InlineKeyboardButton(text="⚙️ Настройки", callback_data="settings"),
         InlineKeyboardButton(text="⭐ Поддержать", callback_data="donate")],
    ])


WELCOME = (
    "👋 <b>Привет! Я бот скидок.</b>\n\n"
    "Ищу скидки в Ozon, Wildberries, Купере, Мегамаркете, М.Видео, DNS, Citilink, "
    "Яндекс Маркет, AliExpress и Ленте, а также на игровых площадках (CheapShark, "
    "Steam, GOG) и собираю свежие промокоды.\n\n"
    "Выбери действие в меню или используй команды:\n"
    "/search &lt;запрос&gt; — поиск\n"
    "/promos — промокоды\n"
    "/hot — скидки по категориям\n"
    "/watch &lt;запрос&gt; — следить за скидками\n"
    "/digest — дайджест сейчас\n"
    "/donate — поддержать развитие\n"
    "/help — все команды"
)


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    storage.ensure_user(message.from_user.id)
    storage.log_event(message.from_user.id, "start")
    await message.answer(WELCOME, parse_mode=ParseMode.HTML, reply_markup=main_menu(),
                         link_preview_options=LinkPreviewOptions(is_disabled=True))


async def _cleanup_chat_messages(bot: Bot, chat_id: int, extra_ids=None):
    """Удаляет отслеживаемые сообщения чата (и extra_ids), игнорируя старые/неудаляемые."""
    ids = set(storage.get_chat_message_ids(chat_id))
    if extra_ids:
        ids.update(int(x) for x in extra_ids if x)
    for mid in sorted(ids):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception as e:
            log.debug("delete_message %s/%s: %s", chat_id, mid, e)
    storage.clear_chat_messages(chat_id)


@router.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    storage.ensure_user(cb.from_user.id)
    storage.log_event(cb.from_user.id, "menu")
    try:
        await cb.answer()
    except Exception:
        pass
    if cb.message is None:
        return
    chat_id = cb.message.chat.id
    clicked_id = cb.message.message_id
    await _cleanup_chat_messages(cb.bot, chat_id, extra_ids=[clicked_id])
    await cb.bot.send_message(
        chat_id,
        WELCOME,
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu(),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


# ---------------- поиск ----------------
async def do_search(user_id: int, query: str, target: Message | CallbackQuery, header: str):
    storage.ensure_user(user_id)
    enabled = enabled_sources(user_id)
    min_d = storage.get_min_discount(user_id)
    storage.log_event(user_id, "search", query)
    started = time.monotonic()
    log.info("search start: user=%s query=%r enabled=%s", user_id, query, ",".join(enabled))
    async with aiohttp.ClientSession(trust_env=True) as session:
        deals, statuses = await search_all(session, query, enabled=enabled, limit_per_source=PAGE_LIMIT)
    storage.save_cache(deals)
    filtered = [d for d in deals if d.discount >= min_d]
    filtered.sort(key=lambda d: d.discount, reverse=True)
    log.info("search done: user=%s query=%r deals=%s shown=%s in %.1fs",
             user_id, query, len(deals), len(filtered), time.monotonic() - started)
    if filtered:
        header_full = f"{header}\n<i>Запрос:</i> «{_esc(query)}» · мин. скидка {min_d}%" if query else \
            f"{header}\n<i>Мин. скидка:</i> {min_d}%"
    else:
        header_full = header
    await send_deals(target, filtered, header_full)
    st = status_text(statuses)
    if st:
        msg = "⚠️ <b>Недоступные магазины</b> (антибот/JS-проверка):\n" + st
        if isinstance(target, CallbackQuery):
            await target.message.answer(msg, parse_mode=ParseMode.HTML, reply_markup=main_menu())
        else:
            await target.answer(msg, parse_mode=ParseMode.HTML, reply_markup=main_menu())


@router.callback_query(F.data == "search")
async def cb_search(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Form.search_query)
    await cb.message.answer("🔎 Пришли поисковый запрос (например: наушники).\n/cancel — отмена")
    await cb.answer()


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=main_menu())


@router.message(StateFilter(Form.search_query), F.text, ~F.text.startswith("/"))
async def on_search_query(message: Message, state: FSMContext):
    q = message.text.strip()
    await state.clear()
    if len(q) < 2:
        await message.answer("Слишком короткий запрос. Попробуй ещё раз: /search наушники")
        return
    await message.answer(f"⏳ Ищу «{_esc(q)}»...", parse_mode=ParseMode.HTML)
    await do_search(message.from_user.id, q, message, "🔎 <b>Результаты поиска</b>")


@router.message(Command("search"))
async def cmd_search(message: Message, state: FSMContext):
    storage.ensure_user(message.from_user.id)
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2 or len(args[1].strip()) < 2:
        await state.set_state(Form.search_query)
        await message.answer("🔎 Напиши поисковый запрос (например: наушники). /cancel — отмена")
        return
    await state.clear()
    q = args[1].strip()
    await message.answer(f"⏳ Ищу «{_esc(q)}»...", parse_mode=ParseMode.HTML)
    await do_search(message.from_user.id, q, message, "🔎 <b>Результаты поиска</b>")


# ---------------- скидки сейчас: карточки магазинов → подкатегории ----------------
BROWSER_SEARCH = {
    "wildberries": browser_fetch.wb_search,
    "ozon": browser_fetch.ozon_search,
    "citilink": browser_fetch.citilink_search,
    "mvideo": browser_fetch.mvideo_search,
    "yandex": browser_fetch.yandex_search,
    "aliexpress": browser_fetch.ali_search,
    "lenta": browser_fetch.lenta_search,
}

# Вложенная подгруппа «Всё для ПК» (внутри «Электроники»)
PC_GROUP = ("pc", "🖥 Всё для ПК", [
    ("pc_mouse", "🖱 Мышки", "мышка"),
    ("pc_keyboard", "⌨️ Клавиатуры", "клавиатура"),
    ("pc_monitor", "🖥 Мониторы", "монитор"),
    ("pc_cpu", "🧠 Процессоры", "процессор"),
    ("pc_gpu", "🎮 Видеокарты", "видеокарта"),
    ("pc_ssd", "💾 SSD", "ssd"),
    ("pc_ddr", "🧩 DDR (ОЗУ)", "ddr"),
    ("pc_psu", "🔌 Блоки питания", "блок питания"),
    ("pc_case", "🗄 Корпуса", "корпус"),
    ("pc_cooler", "❄️ Охлаждение", "кулер"),
    ("pc_mb", "🔧 Материнские платы", "материнская плата"),
    ("pc_laptop", "💻 Ноутбуки", "ноутбук"),
    ("pc_hdd", "💿 Жёсткие диски", "жесткий диск"),
    ("pc_ups", "🔋 ИБП", "источник бесперебойного питания"),
    ("pc_router", "📡 Роутеры", "роутер wifi"),
])

# Группы категорий: (код группы, название, [(код категории, название, поисковый запрос), ...])
# Запись вида ("__sub__:<код группы>", "название", None) — кнопка перехода во вложенную подгруппу.
GROUPS = [
    ("food_west", "🍔 Западная еда", [
        ("prime", "⚡ Прайм (энергетик)", "прайм напиток"),
        ("chips", "🍟 Чипсы Pringles", "чипсы спрингл"),
        ("mrbeast", "🍫 Шоколад MrBeast", "шоколад MrBeast"),
        ("candy_west", "🍬 Конфеты и батончики", "батончик"),
        ("coffee", "☕ Кофе", "кофе"),
        ("cola", "🥤 Газировка", "кола"),
        ("jerky", "🥩 Вяленое мясо", "вяленое мясо"),
        ("nuts", "🥜 Орехи и снеки", "орехи"),
        ("protein_west", "💪 Протеин и батончики", "протеиновый батончик"),
    ]),
    ("food_east", "🥢 Восточная еда", [
        ("laoganma", "🌶 Лао Гань Ма", "лао гань ма"),
        ("sour", "🍬 Кислые конфетки", "кислые конфеты"),
        ("noodles", "🍜 Лапша и рамен", "лапша"),
        ("asian_snacks", "🍱 Азиатские снеки", "снеки"),
        ("tea", "🍵 Чай", "чай"),
        ("miso", "🍲 Мисо-суп", "мисо суп"),
        ("rice", "🍚 Рис и басмати", "рис"),
        ("sauce_asian", "🥫 Азиатские соусы", "терияки соус"),
        ("matcha", "🍵 Матча", "матча"),
    ]),
    ("electronics", "📱 Электроника", [
        ("iphone", "📱 iPhone", "iphone"),
        ("samsung", "📱 Samsung", "samsung"),
        ("xiaomi", "📱 Xiaomi", "xiaomi"),
        ("headphones", "🎧 Наушники", "наушники"),
        ("earbuds", "🎧 TWS-наушники", "беспроводные наушники"),
        ("laptops", "💻 Ноутбуки", "ноутбук"),
        ("tv", "📺 Телевизоры", "телевизор"),
        ("projector", "📽 Проекторы", "проектор"),
        ("smartwatch", "⌚ Смарт-часы", "смарт-часы"),
        ("tablet", "📱 Планшеты", "планшет"),
        ("e_read", "📚 Электронные книги", "электронная книга"),
        ("camera", "📷 Камеры", "фотокамера"),
        ("speakers", "🔊 Колонки", "портативная колонка"),
        ("powerbank", "🔋 Повербанки", "повербанк"),
        ("smart_home", "🏠 Умный дом", "умная колонка"),
        ("drone", "🚁 Дроны", "квадрокоптер"),
        ("__sub__:pc", "🖥 Всё для ПК", None),
    ]),
    ("clothes", "👕 Одежда", [
        ("jacket", "🧥 Куртки", "куртка"),
        ("shoes", "👟 Обувь", "кроссовки"),
        ("tshirt", "👕 Футболки", "футболка"),
        ("jeans", "👖 Джинсы", "джинсы"),
        ("dress", "👗 Платья", "платье"),
        ("hoodie", "🧥 Худи", "худи"),
        ("sweater", "🧶 Свитеры", "свитер"),
        ("socks", "🧦 Носки", "носки"),
        ("underwear", "🩲 Спинки и бельё", "трусы"),
        ("sportwear", "🏃 Спортивная одежда", "спортивный костюм"),
        ("backpack", "🎒 Рюкзаки", "рюкзак"),
    ]),
    ("games", "🎮 Игровые товары", [
        ("gamepad", "🎮 Геймпады", "геймпад"),
        ("monitor", "🖥 Мониторы", "монитор"),
        ("console", "🕹 Приставки", "приставка"),
        ("vgames", "🎲 Игры", "игра"),
        ("gaming_chair", "🪑 Геймерские кресла", "геймерское кресло"),
        ("headset", "🎙 Гарнитуры", "игровая гарнитура"),
        ("stream", "🎦 Стриминг и микрофоны", "микрофон"),
        ("gaming_mouse", "🖱 Игровые мышки", "игровая мышка"),
        ("gaming_keyboard", "⌨️ Игровые клавиатуры", "игровая клавиатура"),
    ]),
    ("home", "🏠 Дом и быт", [
        ("vacuum", "🧹 Пылесосы", "пылесос"),
        ("robovac", "🤖 Робот-пылесосы", "робот пылесос"),
        ("carpets", "🧶 Ковры", "ковер"),
        ("nightstand", "🛋 Тумбочки", "тумбочка"),
        ("kitchen", "🍳 Посуда", "посуда"),
        ("bedding", "🛏 Постельное бельё", "постельное белье"),
        ("blender", "🥤 Блендеры", "блендер"),
        ("coffee_machine", "☕ Кофемашины", "кофемашина"),
        ("airfryer", "🍟 Аэрогриль", "аэрогриль"),
        ("light", "💡 Освещение", "лампа светодиодная"),
        ("curtains", "🪟 Шторы", "шторы"),
        ("towels", "🛁 Полотенца", "полотенце"),
    ]),
    ("beauty", "💄 Красота", [
        ("cream", "🧴 Кремы", "крем"),
        ("shampoo", "🧴 Шампуни", "шампунь"),
        ("makeup", "💄 Косметика", "помада"),
        ("perfume", "🌸 Парфюм", "парфюм"),
        ("styling", "💇 Фен и стайлинг", "фен"),
        ("skincare", "🧖 Уход за кожей", "сыворотка для лица"),
        ("face_mask", "🎭 Маски для лица", "маска для лица"),
        ("epilator", "🪒 Бритвы и эпиляторы", "эпилятор"),
        ("manicure", "💅 Маникюр", "маникюр набор"),
    ]),
    ("sports", "⚽ Спорт и отдых", [
        ("fitness", "🏋 Тренажёры", "тренажер"),
        ("dumbbells", "🏋 Гантели", "гантели"),
        ("yoga", "🧘 Йога", "коврик для йоги"),
        ("bike", "🚴 Велосипеды", "велосипед"),
        ("scooter", "🛴 Самокаты", "самокат"),
        ("skates", "⛸ Коньки и ролики", "коньки"),
        ("table_tennis", "🏓 Настольный теннис", "настольный теннис"),
        ("camping", "🏕 Туризм", "палатка"),
        ("ball", "⚽ Мячи", "футбольный мяч"),
    ]),
    ("auto", "🚗 Автотовары", [
        ("tire", "🛞 Шины", "шина"),
        ("car_elec", "🔋 Аккумуляторы", "аккумулятор авто"),
        ("video_rec", "🎥 Видеорегистраторы", "видеорегистратор"),
        ("radar", "📡 Антирадары", "антирадар"),
        ("car_wash", "🚿 Автохимия", "автошампунь"),
        ("oil", "🛢 Масла", "моторное масло"),
        ("accessories", "🧰 Автоаксессуары", "чехол на сиденье"),
    ]),
    ("children", "🧸 Детям", [
        ("toys", "🧸 Игрушки", "игрушки"),
        ("lego", "🧱 Лего", "лего"),
        ("diapers", "🍼 Подгузники", "подгузники"),
        ("kindergarten", "🖍 Детское творчество", "детские раскраски"),
        ("carseat", "🚗 Автокресла", "автокресло"),
        ("stroller", "👶 Коляски", "коляска"),
        ("kids_furniture", "🛏 Детская мебель", "детская кроватка"),
    ]),
    ("garden", "🌳 Сад и дача", [
        ("tools", "🪚 Садовые инструменты", "секатор"),
        ("mower", "🌱 Газонокосилки", "газонокосилка"),
        ("grill", "🍖 Мангалы и грили", "мангал"),
        ("seeds", "🌻 Семена", "семена"),
        ("pool", "💧 Бассейны", "бассейн каркасный"),
        ("garden_light", "💡 Садовое освещение", "садовый светильник"),
        ("greenhouse", "🪴 Теплицы", "теплица"),
    ]),
    ("health", "💊 Здоровье", [
        ("vitamins", "💊 Витамины", "витамины"),
        ("tonometer", "🩸 Тонометры", "тонометр"),
        ("massager", "💆 Массажёры", "массажер"),
        ("meds", "💉 Измерители и термометры", "электронный градусник"),
        ("ortho", "🦶 Ортопедия", "ортопедическая подушка"),
        ("rehab", "✨ Реабилитация", "массажный валик"),
    ]),
    ("office", "📝 Канцелярия и книги", [
        ("notebook", "📓 Тетради и блокноты", "блокнот"),
        ("pen", "🖊 Ручки", "ручка шариковая"),
        ("binder", "📁 Папки и файлы", "папка дело"),
        ("book", "📚 Книги", "книга бестселлер"),
        ("printer", "🖨 Принтеры", "принтер"),
        ("paper", "📄 Бумага", "бумага а4"),
    ]),
]

# Верхнеуровневые разделы для обычных магазинов: (код раздела, название, [коды групп])
CATEGORY_SECTIONS = [
    ("games", "🎮 Игры", ["games"]),
    ("food", "🍎 Продукты", ["food_west", "food_east"]),
    ("electronics", "📱 Электроника", ["electronics"]),
    ("goods", "🛍 Товары", ["clothes", "home", "beauty", "sports", "auto", "children", "garden", "health", "office"]),
]

CHEAP_GROUPS = [
    ("games", "🎮 Игровые товары", [
        ("hot", "🔥 Все скидки", ""),
        ("action", "💥 Экшен", "action"),
        ("rpg", "🧙 RPG", "rpg"),
        ("strategy", "♟ Стратегии", "strategy"),
        ("shooter", "🔫 Шутеры", "shooter"),
        ("sports_game", "⚽ Спортивные симуляторы", "sports"),
        ("racing", "🏎 Гонки", "racing"),
        ("indie", "🎨 Инди-игры", "indie"),
        ("simulation", "✈️ Симуляторы", "simulation"),
        ("puzzle", "🧩 Головоломки", "puzzle"),
        ("adventure", "🗺 Приключения", "adventure"),
        ("horror", "👻 Хорроры", "horror"),
    ]),
]


GAME_STORES = {"cheapshark", "steam", "gog"}

SIMPLE_GAME_GROUPS = [
    ("games", "🎮 Игровые товары", [
        ("hot", "🔥 Все скидки", ""),
    ]),
]


def _groups_for(store_key: str):
    if store_key == "cheapshark":
        return CHEAP_GROUPS
    if store_key in ("steam", "gog"):
        return SIMPLE_GAME_GROUPS
    return GROUPS


def _all_groups(store_key: str):
    gs = list(_groups_for(store_key))
    if store_key not in GAME_STORES:
        gs.append(PC_GROUP)
    return gs


def _find_group(store_key: str, gid: str):
    for g in _all_groups(store_key):
        if g[0] == gid:
            return g
    return None


def _find_cat(store_key: str, cid: str):
    for gid, gtitle, cats in _all_groups(store_key):
        for ck, title, q in cats:
            if q is None:
                continue
            if ck == cid:
                return gid, gtitle, ck, title, q
    return None


def _sections_for(store_key: str):
    return [] if store_key in GAME_STORES else CATEGORY_SECTIONS


def _find_section(store_key: str, sid: str):
    for sec in _sections_for(store_key):
        if sec[0] == sid:
            return sec
    return None


def _section_of_group(store_key: str, gid: str):
    for sec in _sections_for(store_key):
        if gid in sec[2]:
            return sec
    return None


def _section_groups(store_key: str, gids):
    wanted = set(gids)
    return [g for g in _groups_for(store_key) if g[0] in wanted]


HOT_MENU_TEXT = (
    "🔥 <b>Скидки сейчас</b>\n\n"
    "Выбери магазин — покажу категории и актуальные скидки:"
)


def hot_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"🔥 {s.title}", callback_data=f"hot_src:{s.key}")] for s in SOURCES]
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sections_kb(store_key: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=stitle, callback_data=f"sect:{store_key}:{sid}")]
            for sid, stitle, gids in _sections_for(store_key)]
    rows.append([InlineKeyboardButton(text="⬅ К магазинам", callback_data="hot"),
                 InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def section_groups_kb(store_key: str, sid: str) -> InlineKeyboardMarkup:
    sec = _find_section(store_key, sid)
    rows = []
    if sec:
        for gid, gtitle, cats in _section_groups(store_key, sec[2]):
            rows.append([InlineKeyboardButton(text=gtitle, callback_data=f"grp:{store_key}:{gid}")])
    rows.append([InlineKeyboardButton(text="⬅ К разделам", callback_data=f"hot_src:{store_key}"),
                 InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def groups_kb(store_key: str) -> InlineKeyboardMarkup:
    if _sections_for(store_key):
        return sections_kb(store_key)
    rows = [[InlineKeyboardButton(text=gtitle, callback_data=f"grp:{store_key}:{gid}")]
            for gid, gtitle, cats in _groups_for(store_key)]
    rows.append([InlineKeyboardButton(text="⬅ К магазинам", callback_data="hot"),
                 InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cats_kb(store_key: str, gid: str) -> InlineKeyboardMarkup:
    grp = _find_group(store_key, gid)
    rows = []
    if grp:
        for ck, title, q in grp[2]:
            if q is None and ck.startswith("__sub__:"):
                sub = ck.split(":", 1)[1]
                rows.append([InlineKeyboardButton(text=title, callback_data=f"grp:{store_key}:{sub}")])
            elif q is not None:
                rows.append([InlineKeyboardButton(text=title, callback_data=f"cat:{store_key}:{ck}")])
    if gid == "pc":
        rows.append([InlineKeyboardButton(text="⬅ К электронике", callback_data=f"grp:{store_key}:electronics"),
                     InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    else:
        sec = _section_of_group(store_key, gid)
        if sec and len(sec[2]) > 1:
            rows.append([InlineKeyboardButton(text="⬅ К разделу", callback_data=f"sect:{store_key}:{sec[0]}"),
                         InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
        else:
            back_text = "⬅ К разделам" if _sections_for(store_key) else "⬅ К группам"
            rows.append([InlineKeyboardButton(text=back_text, callback_data=f"hot_src:{store_key}"),
                         InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "hot")
async def cb_hot(cb: CallbackQuery):
    await cb.answer()
    await cb.message.answer(HOT_MENU_TEXT, parse_mode=ParseMode.HTML, reply_markup=hot_kb())


@router.message(Command("hot"))
async def cmd_hot(message: Message):
    await message.answer(HOT_MENU_TEXT, parse_mode=ParseMode.HTML, reply_markup=hot_kb())


@router.callback_query(F.data.startswith("hot_src:"))
async def cb_hot_src(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    src = SOURCE_MAP.get(key)
    if not src:
        await cb.answer("Неизвестный магазин")
        return
    await _answer(cb)
    hint = "Выбери раздел:" if _sections_for(key) else "Выбери группу категорий:"
    await cb.message.answer(
        f"🔥 <b>{_esc(src.title)} — скидки сейчас</b>\n\n{hint}",
        parse_mode=ParseMode.HTML, reply_markup=groups_kb(key),
    )


@router.callback_query(F.data.startswith("sect:"))
async def cb_section(cb: CallbackQuery):
    parts = cb.data.split(":", 2)
    if len(parts) < 3:
        await cb.answer("Ошибка")
        return
    _, key, sid = parts
    src = SOURCE_MAP.get(key)
    sec = _find_section(key, sid)
    if not src or not sec:
        await cb.answer("Неизвестный раздел")
        return
    groups = _section_groups(key, sec[2])
    if not groups:
        await cb.answer("В разделе нет категорий")
        return
    await _answer(cb)
    if len(groups) == 1:
        gid, gtitle, cats = groups[0]
        await cb.message.answer(
            f"🔥 <b>{_esc(src.title)} — {gtitle}</b>\n\nВыбери подкатегорию:",
            parse_mode=ParseMode.HTML, reply_markup=cats_kb(key, gid),
        )
    else:
        await cb.message.answer(
            f"🔥 <b>{_esc(src.title)} — {sec[1]}</b>\n\nВыбери категорию:",
            parse_mode=ParseMode.HTML, reply_markup=section_groups_kb(key, sid),
        )


@router.callback_query(F.data.startswith("grp:"))
async def cb_grp(cb: CallbackQuery):
    parts = cb.data.split(":", 2)
    if len(parts) < 3:
        await cb.answer("Ошибка")
        return
    _, key, gid = parts
    src = SOURCE_MAP.get(key)
    grp = _find_group(key, gid)
    if not src or not grp:
        await cb.answer("Неизвестная группа")
        return
    await _answer(cb)
    await cb.message.answer(
        f"🔥 <b>{_esc(src.title)} — {grp[1]}</b>\n\nВыбери подкатегорию:",
        parse_mode=ParseMode.HTML, reply_markup=cats_kb(key, gid),
    )


@router.callback_query(F.data.startswith("cat:"))
async def cb_cat(cb: CallbackQuery):
    parts = cb.data.split(":", 2)
    if len(parts) < 3:
        await cb.answer("Ошибка")
        return
    _, key, ck = parts
    src = SOURCE_MAP.get(key)
    found = _find_cat(key, ck)
    if not src or not found:
        await cb.answer("Неизвестная категория")
        return
    _, gtitle, _, cat_title, query = found
    cat = (ck, cat_title, query)
    storage.ensure_user(cb.from_user.id)
    storage.log_event(cb.from_user.id, "category_view", f"{key}:{ck}")
    await _answer(cb, "Загружаю...")
    title = src.title
    header = f"🔥 <b>{_esc(title)} — {cat[1]}</b>"
    try:
        min_d = storage.get_min_discount(cb.from_user.id)
        deals: list[Deal] = []
        st_msg = ""
        if key in BROWSER_SEARCH:
            try:
                items = await BROWSER_SEARCH[key](query, limit=PAGE_LIMIT)
                deals = [
                    Deal(
                        source=key, source_title=title, title=it["title"], url=it["url"],
                        price=it["price"], old_price=it["old_price"], discount=it["discount"],
                        image=it.get("image"),
                    )
                    for it in items
                ]
            except browser_fetch.BrowserBlocked as e:
                st_msg = str(e)
            except Exception as e:
                log.warning("cat %s/%s: %s", key, ck, e)
                st_msg = f"{title}: ошибка ({type(e).__name__})"
        else:
            async with aiohttp.ClientSession(trust_env=True) as session:
                deals, statuses = await search_all(session, query, enabled=[key], limit_per_source=PAGE_LIMIT)
            st_msg = status_text(statuses)
        filtered = [d for d in deals if d.discount >= min_d]
        filtered.sort(key=lambda d: d.discount, reverse=True)
        if filtered:
            await send_deals(cb, filtered, header)
        else:
            text = header + "\n\nНичего не нашлось."
            if st_msg:
                text += "\n\n⚠️ " + _esc(st_msg)
            await cb.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=main_menu())
    except Exception as e:
        log.exception("cb_cat error: %s", e)
        try:
            await cb.message.answer(
                f"⚠️ Не удалось загрузить категорию: {_esc(str(e)[:150])}",
                parse_mode=ParseMode.HTML, reply_markup=main_menu(),
            )
        except Exception:
            pass


# ---------------- магазины ----------------
def shops_kb(user_id: int) -> InlineKeyboardMarkup:
    subs = set(storage.get_subs(user_id))
    rows = []
    for s in SOURCES:
        mark = "✅" if s.key in subs else "⬜"
        rows.append([InlineKeyboardButton(text=f"{mark} {s.title}", callback_data=f"sub:{s.key}")])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


SHOPS_TEXT = (
    "🏪 <b>Магазины для поиска</b>\n\n"
    "Нажми, чтобы включить/выключить. Если не выбрано ни одного — ищу по всем.\n"
    "Ozon, Wildberries, Citilink, М.Видео, Яндекс Маркет, AliExpress и Лента "
    "открываются через встроенный Chrome (Playwright), поэтому поиск по ним "
    "занимает больше времени. Купер, Мегамаркет и DNS могут быть недоступны "
    "из-за антибота — бот покажет статус «недоступен». Для Купера можно задать "
    "cookie KUPER_COOKIE, для всех источников — прокси HTTPS_PROXY."
)


@router.callback_query(F.data.startswith("sub:"))
async def cb_sub(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    if key not in SOURCE_MAP:
        await cb.answer("Неизвестный магазин")
        return
    on = storage.toggle_sub(cb.from_user.id, key)
    await cb.answer(f"{SOURCE_MAP[key].title}: {'включён' if on else 'выключен'}")
    try:
        await cb.message.edit_reply_markup(reply_markup=shops_kb(cb.from_user.id))
    except Exception:
        pass


@router.callback_query(F.data == "shops")
async def cb_shops(cb: CallbackQuery):
    storage.ensure_user(cb.from_user.id)
    await cb.message.answer(SHOPS_TEXT, parse_mode=ParseMode.HTML, reply_markup=shops_kb(cb.from_user.id))
    await cb.answer()


@router.message(Command("shops"))
async def cmd_shops(message: Message):
    storage.ensure_user(message.from_user.id)
    await message.answer(SHOPS_TEXT, parse_mode=ParseMode.HTML, reply_markup=shops_kb(message.from_user.id))


# ---------------- отслеживаемые запросы ----------------
def watches_kb(user_id: int) -> InlineKeyboardMarkup:
    ws = storage.get_watches(user_id)
    rows = [[InlineKeyboardButton(text=f"❌ {w}", callback_data=f"unwatch:{i}")] for i, w in enumerate(ws)]
    rows.append([InlineKeyboardButton(text="➕ Добавить запрос", callback_data="watch_add")])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


WATCH_TEXT = (
    "👁 <b>Отслеживаемые запросы</b>\n\n"
    "По этим запросам бот раз в несколько часов проверяет скидки и присылает "
    "только новые (раньше не отправленные) с учётом минимальной скидки."
)


async def show_watches(message: Message, user_id: int):
    ws = storage.get_watches(user_id)
    lines = [WATCH_TEXT, ""]
    if ws:
        lines.append("<b>Твои запросы:</b>\n" + "\n".join(f"• {_esc(w)}" for w in ws))
    else:
        lines.append("Пока ничего не отслеживается. Нажми «➕ Добавить запрос» или /watch наушники")
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=watches_kb(user_id))


@router.callback_query(F.data == "watches")
async def cb_watches(cb: CallbackQuery):
    storage.ensure_user(cb.from_user.id)
    await show_watches(cb.message, cb.from_user.id)
    await cb.answer()


@router.callback_query(F.data == "watch_add")
async def cb_watch_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Form.watch_query)
    await cb.message.answer("👁 Напиши, за чем следить (например: пылесос). /cancel — отмена")
    await cb.answer()


@router.callback_query(F.data.startswith("unwatch:"))
async def cb_unwatch(cb: CallbackQuery):
    try:
        idx = int(cb.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await cb.answer("Ошибка")
        return
    ws = storage.get_watches(cb.from_user.id)
    if 0 <= idx < len(ws):
        storage.remove_watch(cb.from_user.id, ws[idx])
        await cb.answer(f"Убрал: {ws[idx]}", show_alert=False)
        try:
            await cb.message.edit_reply_markup(reply_markup=watches_kb(cb.from_user.id))
        except Exception:
            pass
    else:
        await cb.answer("Не найдено")


@router.message(StateFilter(Form.watch_query), F.text, ~F.text.startswith("/"))
async def on_watch_query(message: Message, state: FSMContext):
    q = message.text.strip()
    await state.clear()
    storage.ensure_user(message.from_user.id)
    if len(q) < 2:
        await message.answer("Слишком короткий запрос.")
        return
    added = storage.add_watch(message.from_user.id, q)
    await message.answer(
        f"✅ Добавил в отслеживаемое: «{_esc(q)}»" if added else f"«{_esc(q)}» уже в списке.",
        parse_mode=ParseMode.HTML, reply_markup=watches_kb(message.from_user.id),
    )


@router.message(Command("watch"))
async def cmd_watch(message: Message, state: FSMContext):
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2 or len(args[1].strip()) < 2:
        await state.set_state(Form.watch_query)
        await message.answer("👁 Напиши, за чем следить (например: пылесос). /cancel — отмена")
        return
    storage.ensure_user(message.from_user.id)
    q = args[1].strip()
    added = storage.add_watch(message.from_user.id, q)
    await message.answer(
        f"✅ Добавил в отслеживаемое: «{_esc(q)}»" if added else f"«{_esc(q)}» уже в списке.",
        parse_mode=ParseMode.HTML, reply_markup=watches_kb(message.from_user.id),
    )


@router.message(Command("watches"))
async def cmd_watches(message: Message):
    storage.ensure_user(message.from_user.id)
    await show_watches(message, message.from_user.id)


@router.message(Command("unwatch"))
async def cmd_unwatch(message: Message):
    args = (message.text or "").split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Пример: /unwatch наушники")
        return
    q = args[1].strip()
    ok = storage.remove_watch(message.from_user.id, q)
    await message.answer(f"Убрал «{_esc(q)}»." if ok else f"«{_esc(q)}» не найден в списке.", parse_mode=ParseMode.HTML)


# ---------------- настройки ----------------
def settings_kb(user_id: int) -> InlineKeyboardMarkup:
    cur = storage.get_min_discount(user_id)
    vals = [0, 10, 20, 30, 50]
    row = [InlineKeyboardButton(text=("• " if v == cur else "") + f"{v}%", callback_data=f"mind:{v}") for v in vals]
    return InlineKeyboardMarkup(inline_keyboard=[row, [InlineKeyboardButton(text="🏠 Меню", callback_data="menu")]])


@router.callback_query(F.data == "settings")
async def cb_settings(cb: CallbackQuery):
    storage.ensure_user(cb.from_user.id)
    cur = storage.get_min_discount(cb.from_user.id)
    await cb.message.answer(
        f"⚙️ <b>Настройки</b>\n\nМинимальная скидка для показа: <b>{cur}%</b>\nВыбери новое значение:",
        parse_mode=ParseMode.HTML, reply_markup=settings_kb(cb.from_user.id),
    )
    await cb.answer()


@router.message(Command("settings"))
async def cmd_settings(message: Message):
    storage.ensure_user(message.from_user.id)
    cur = storage.get_min_discount(message.from_user.id)
    await message.answer(
        f"⚙️ <b>Настройки</b>\n\nМинимальная скидка для показа: <b>{cur}%</b>\nВыбери новое значение:",
        parse_mode=ParseMode.HTML, reply_markup=settings_kb(message.from_user.id),
    )


@router.callback_query(F.data.startswith("mind:"))
async def cb_mind(cb: CallbackQuery):
    try:
        v = int(cb.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await cb.answer("Ошибка")
        return
    if v not in (0, 10, 20, 30, 50):
        await cb.answer("Недопустимое значение")
        return
    storage.set_min_discount(cb.from_user.id, v)
    await cb.answer(f"Минимальная скидка: {v}%")
    try:
        await cb.message.edit_reply_markup(reply_markup=settings_kb(cb.from_user.id))
    except Exception:
        pass


# ---------------- дайджест ----------------
async def build_digest(user_id: int) -> tuple[list[Deal], dict, str]:
    watches = storage.get_watches(user_id)
    if not watches:
        return [], {}, "no_watches"
    enabled = enabled_sources(user_id)
    min_d = storage.get_min_discount(user_id)
    collected: dict[str, Deal] = {}
    all_statuses: dict[str, tuple[bool, str]] = {}
    async with aiohttp.ClientSession(trust_env=True) as session:
        for q in watches:
            deals, statuses = await search_all(session, q, enabled=enabled, limit_per_source=PAGE_LIMIT)
            storage.save_cache(deals)
            for k, (ok, msg) in statuses.items():
                if ok:
                    all_statuses.setdefault(k, (True, msg))
                elif not all_statuses.get(k, (False, ""))[0]:
                    all_statuses[k] = (False, msg)
            for d in deals:
                if d.discount >= min_d and not storage.is_seen(user_id, d.uid):
                    collected.setdefault(d.uid, d)
    result = sorted(collected.values(), key=lambda d: d.discount, reverse=True)
    return result, all_statuses, "ok"


async def send_digest_to(bot: Bot, user_id: int, manual: bool = False, reply_target: Message | None = None):
    deals, statuses, code = await build_digest(user_id)
    if code == "no_watches":
        text = ("У тебя нет отслеживаемых запросов. Добавь: /watch наушники — "
                "и бот будет присылать новые скидки.")
        if reply_target:
            await reply_target.answer(text, reply_markup=main_menu())
        return
    header = "📦 <b>Дайджест скидок</b>" if not manual else "📦 <b>Дайджест скидок (сейчас)</b>"
    if not deals:
        text = header + "\n\nНовых скидок по отслеживаемым запросам нет. "
        st = status_text(statuses)
        if st:
            text += "\n\n⚠️ <b>Недоступные магазины:</b>\n" + st
        if reply_target:
            await reply_target.answer(text, parse_mode=ParseMode.HTML, reply_markup=main_menu())
        return
    # отправляем батчами
    chunks = [deals[i:i + MAX_DEALS_PER_MESSAGE] for i in range(0, len(deals), MAX_DEALS_PER_MESSAGE)]
    for n, chunk in enumerate(chunks):
        text = header + "\n\n" + "\n\n".join(format_deal(d, i + 1) for i, d in enumerate(chunk))
        storage.register_links(chunk)
        storage.log_product_views(user_id, chunk)
        try:
            await bot.send_message(user_id, text, parse_mode=ParseMode.HTML, reply_markup=deals_keyboard(chunk),
                                   link_preview_options=LinkPreviewOptions(is_disabled=True))
        except Exception as e:
            log.warning("digest send to %s failed: %s", user_id, e)
            break
        storage.mark_seen(user_id, [d.uid for d in chunk])
        if n < len(chunks) - 1:
            await asyncio.sleep(0.5)
    if manual and reply_target:
        st = status_text(statuses)
        if st:
            await reply_target.answer("⚠️ <b>Недоступные магазины:</b>\n" + st, parse_mode=ParseMode.HTML)


@router.callback_query(F.data == "digest")
async def cb_digest(cb: CallbackQuery):
    storage.ensure_user(cb.from_user.id)
    await cb.answer("Готовлю дайджест...")
    await send_digest_to(cb.bot, cb.from_user.id, manual=True, reply_target=cb.message)


@router.message(Command("digest"))
async def cmd_digest(message: Message):
    storage.ensure_user(message.from_user.id)
    await message.answer("⏳ Готовлю дайджест...")
    await send_digest_to(message.bot, message.from_user.id, manual=True, reply_target=message)


async def run_digest_cycle(bot: Bot):
    """Парсит скидки по отслеживаемым запросам всех пользователей и шлёт дайджесты."""
    storage.cleanup_seen()
    users = storage.all_user_ids()
    checked = 0
    for uid in users:
        if not storage.get_watches(uid):
            continue
        checked += 1
        try:
            await send_digest_to(bot, uid, manual=False)
        except Exception as e:
            log.warning("digest refresh user %s: %s", uid, e)
    log.info("deals refresh: users=%s with_watches=%s", len(users), checked)


async def digest_worker(bot: Bot):
    await asyncio.sleep(60)
    while True:
        try:
            await run_digest_cycle(bot)
        except Exception as e:
            log.warning("digest_worker: %s", e)
        await asyncio.sleep(REFRESH_INTERVAL)


# ---------------- промокоды ----------------
PROMO_ALIASES = {
    "wb": "wildberries", "wildberries": "wildberries", "вайлдберриз": "wildberries",
    "вб": "wildberries", "вайлд": "wildberries",
    "ozon": "ozon", "озон": "ozon",
    "kuper": "kuper", "купер": "kuper", "сбермаркет": "kuper", "sbermarket": "kuper",
    "mvideo": "mvideo", "мвидео": "mvideo", "м.видео": "mvideo", "м видео": "mvideo",
    "megamarket": "megamarket", "мегамаркет": "megamarket",
    "citilink": "citilink", "ситилинк": "citilink",
    "samokat": "samokat", "самокат": "samokat",
}


def _end_str(ts) -> str:
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return "до " + time.strftime("%d.%m.%Y", time.localtime(ts))


def format_promo(p, idx: int | None = None) -> str:
    shop = _esc(p["shop_title"])
    head = f"{idx}. " if idx else ""
    disc = f" · <b>{_esc(p['discount'])}</b>" if (p["discount"] or "").strip() else ""
    lines = [f"{head}<b>{shop}</b>{disc}", _esc(p["title"]), f"Код: <code>{_esc(p['code'].strip())}</code>"]
    desc = (p["description"] or "").strip()
    if desc:
        lines.append(f"<i>{_esc(desc[:200])}</i>")
    exp = _end_str(p["expires_at"])
    if exp:
        lines.append(f"<i>Действует {exp}</i>")
    return "\n".join(lines)


def _promo_url(p) -> str:
    url = (p["url"] or "").strip().replace("\\/", "/")
    if url.startswith("/"):
        url = "https://promokod.pikabu.ru" + url
    return url if url.startswith(("http://", "https://")) else ""


def promos_keyboard(rows) -> InlineKeyboardMarkup:
    kb = []
    for i, p in enumerate(rows, 1):
        url = _promo_url(p)
        if url:
            kb.append([InlineKeyboardButton(text=f"🔗 {i}. {p['shop_title']}: {p['code'].strip()}", url=url)])
    kb.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


async def _send_promos_chunks(bot: Bot, chat_id: int, rows, header: str):
    if not rows:
        await bot.send_message(chat_id, header + "\n\nПромокодов сейчас нет.",
                               parse_mode=ParseMode.HTML, reply_markup=main_menu())
        return
    chunks = [rows[i:i + MAX_DEALS_PER_MESSAGE] for i in range(0, len(rows), MAX_DEALS_PER_MESSAGE)]
    for n, chunk in enumerate(chunks):
        text = header + "\n\n" + "\n\n".join(format_promo(p, i + 1) for i, p in enumerate(chunk))
        kb = promos_keyboard(chunk)
        try:
            await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                   link_preview_options=LinkPreviewOptions(is_disabled=True))
        except Exception:
            # если Telegram не принял кнопки (например, битая ссылка) — шлём текст без клавиатуры
            kb_plain = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 Меню", callback_data="menu")]])
            await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=kb_plain,
                                   link_preview_options=LinkPreviewOptions(is_disabled=True))
        if n < len(chunks) - 1:
            await asyncio.sleep(0.4)


async def send_promos(target: Message | CallbackQuery, rows, header: str = "🏷 <b>Промокоды</b>"):
    if isinstance(target, CallbackQuery):
        chat_id = target.message.chat.id
    else:
        chat_id = target.chat.id
    await _send_promos_chunks(target.bot, chat_id, rows, header)


def promo_shops_kb() -> InlineKeyboardMarkup:
    counts = {r["shop_key"]: r["n"] for r in storage.get_promo_shops()}
    rows = []
    for slug, key, title in promo_src.PROMO_SHOPS:
        n = counts.get(key, 0)
        text = f"🏷 {title} · {n}" if n else f"🏷 {title}"
        rows.append([InlineKeyboardButton(text=text, callback_data=f"promo_shop:{key}")])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


PROMO_MENU_TEXT = (
    "🏷 <b>Промокоды</b>\n\n"
    "Выбери магазин:"
)


async def sync_promos() -> tuple[list, dict]:
    promos_list, statuses = await promo_src.fetch_all_promos()
    new_uids = storage.save_promos(promos_list)
    storage.cleanup_promos()
    return new_uids, statuses


async def notify_new_promos(bot: Bot, new_uids):
    if not new_uids:
        return
    new_set = set(new_uids)
    for user_id in storage.all_user_ids():
        subs = set(storage.get_subs(user_id))
        unseen = storage.unseen_promos_for_user(user_id)
        rows = [p for p in unseen if p["uid"] in new_set]
        if subs:
            rows = [p for p in rows if p["shop_key"] in subs]
        if not rows:
            continue
        try:
            await _send_promos_chunks(bot, user_id, rows, "🆕 <b>Новые промокоды</b>")
            storage.mark_promos_seen(user_id, [p["uid"] for p in rows])
        except Exception as e:
            log.warning("notify_new_promos user %s: %s", user_id, e)
        await asyncio.sleep(0.3)


async def run_promos_cycle(bot: Bot):
    """Обновляет базу промокодов и рассылает новые промокоды пользователям."""
    new_uids, statuses = await sync_promos()
    if storage.get_meta("promos_seeded") != "1":
        all_rows = storage.get_promos(limit=2000)
        all_uids = [r["uid"] for r in all_rows]
        for uid in storage.all_user_ids():
            storage.mark_promos_seen(uid, all_uids)
        storage.set_meta("promos_seeded", "1")
        log.info("promos seeded: %s", len(all_uids))
    elif new_uids:
        await notify_new_promos(bot, new_uids)
    log.info("promos sync: total=%s new=%s", storage.promo_count(), len(new_uids))


async def promos_worker(bot: Bot):
    await asyncio.sleep(40)
    while True:
        try:
            await run_promos_cycle(bot)
        except Exception as e:
            log.warning("promos_worker: %s", e)
        await asyncio.sleep(REFRESH_INTERVAL)


async def refresh_worker(bot: Bot):
    """Единый цикл обновления: раз в REFRESH_INTERVAL (по умолчанию 4 часа)
    парсит промокоды и скидки по отслеживаемым запросам."""
    await asyncio.sleep(60)
    while True:
        started = time.monotonic()
        log.info("refresh start: deals + promos, interval=%s h", REFRESH_INTERVAL_HOURS)
        try:
            await run_promos_cycle(bot)
        except Exception as e:
            log.warning("refresh promos: %s", e)
        try:
            await run_digest_cycle(bot)
        except Exception as e:
            log.warning("refresh deals: %s", e)
        log.info("refresh done in %.1fs", time.monotonic() - started)
        await asyncio.sleep(REFRESH_INTERVAL)


async def show_promos_for(target: Message | CallbackQuery, shop_key: str | None):
    storage.ensure_user(target.from_user.id if isinstance(target, CallbackQuery) else target.from_user.id)
    if storage.promo_count() == 0:
        if isinstance(target, CallbackQuery):
            await target.message.answer("⏳ Загружаю промокоды...")
        else:
            await target.answer("⏳ Загружаю промокоды...")
        try:
            await sync_promos()
        except Exception as e:
            log.warning("show_promos_for sync: %s", e)
    rows = storage.get_promos(shop_key=shop_key, limit=15) if shop_key else storage.get_promos(limit=15)
    if shop_key:
        title = rows[0]["shop_title"] if rows else shop_key
        await send_promos(target, rows, f"🏷 <b>Промокоды: {_esc(title)}</b>")
    else:
        await send_promos(target, rows, "🏷 <b>Свежие промокоды</b>")


async def _answer(cb: CallbackQuery, text: str | None = None):
    try:
        await cb.answer(text)
    except Exception:
        pass


@router.callback_query(F.data == "promos")
async def cb_promos(cb: CallbackQuery):
    storage.ensure_user(cb.from_user.id)
    await _answer(cb)
    if storage.promo_count() == 0:
        try:
            await sync_promos()
        except Exception as e:
            log.warning("cb_promos sync: %s", e)
    await cb.message.answer(
        PROMO_MENU_TEXT + (f"\n\nВ базе: <b>{storage.promo_count()}</b> промокодов." if storage.promo_count() else ""),
        parse_mode=ParseMode.HTML, reply_markup=promo_shops_kb(),
    )


@router.callback_query(F.data.startswith("promo_shop:"))
async def cb_promo_shop(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    await _answer(cb, "Загружаю...")
    try:
        if storage.promo_count() == 0:
            await cb.message.answer("⏳ Загружаю промокоды...")
            try:
                await sync_promos()
            except Exception as e:
                log.warning("cb_promo_shop sync: %s", e)
        rows = storage.get_promos(shop_key=key, limit=15)
        title = rows[0]["shop_title"] if rows else promo_src.PROMO_SHOP_MAP.get(key, (None, key))[1]
        await send_promos(cb, rows, f"🏷 <b>Промокоды: {_esc(title)}</b>")
    except Exception as e:
        log.exception("cb_promo_shop error: %s", e)
        try:
            await cb.message.answer(f"Не удалось показать промокоды: {_esc(str(e)[:150])}")
        except Exception:
            pass


@router.callback_query(F.data == "promo_sync")
async def cb_promo_sync(cb: CallbackQuery):
    storage.ensure_user(cb.from_user.id)
    await _answer(cb, "Обновляю промокоды...")
    try:
        new_uids, statuses = await sync_promos()
    except Exception as e:
        await cb.message.answer(f"Не удалось обновить: {_esc(str(e)[:120])}")
        return
    text = f"🔄 Промокоды обновлены. Всего: <b>{storage.promo_count()}</b>, новых: <b>{len(new_uids)}</b>."
    bad = [f"• {promo_src.PROMO_SHOP_MAP.get(k, (None, k))[1]}: {_esc(m)}"
           for k, (ok, m) in statuses.items() if not ok]
    if bad:
        text += "\n\n⚠️ Ошибки:\n" + "\n".join(bad)
    await cb.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=promo_shops_kb())


@router.message(Command("promos"))
async def cmd_promos(message: Message):
    storage.ensure_user(message.from_user.id)
    args = (message.text or "").split(maxsplit=1)
    if len(args) >= 2:
        key = PROMO_ALIASES.get(args[1].strip().lower())
        if not key:
            await message.answer(
                "Не знаю такой магазин. Доступно: wildberries, ozon, kuper, mvideo, "
                "megamarket, citilink, samokat."
            )
            return
        await show_promos_for(message, key)
        return
    if storage.promo_count() == 0:
        await message.answer("⏳ Загружаю промокоды...")
        try:
            await sync_promos()
        except Exception as e:
            log.warning("cmd_promos sync: %s", e)
    await message.answer(
        PROMO_MENU_TEXT + (f"\n\nВ базе: <b>{storage.promo_count()}</b> промокодов." if storage.promo_count() else ""),
        parse_mode=ParseMode.HTML, reply_markup=promo_shops_kb(),
    )


# ---------------- справка и команды ----------------
HELP_TEXT = (
    "📖 <b>Команды</b>\n\n"
    "/start — меню\n"
    "/search &lt;запрос&gt; — найти скидки\n"
    "/hot — лучшие скидки сейчас\n"
    "/promos — промокоды по магазинам\n"
    "/promos &lt;магазин&gt; — промокоды магазина (wb, ozon, kuper, mvideo…)\n"
    "/shops — выбрать магазины\n"
    "/watch &lt;запрос&gt; — следить за скидками по запросу\n"
    "/watches — список отслеживаемого\n"
    "/unwatch &lt;запрос&gt; — убрать запрос\n"
    "/digest — дайджест сейчас\n"
    "/settings — минимальная скидка\n"
    "/donate — поддержать развитие звёздами Telegram\n"
    "/cancel — отменить ввод\n\n"
    "Админам: /admin [дней] — статистика и проценты, /addadmin &lt;id&gt;, "
    "/deladmin &lt;id&gt;, /admins.\n\n"
    "Магазины: Ozon, Wildberries, Купер, Мегамаркет, М.Видео, DNS, Citilink, Яндекс Маркет, "
    "AliExpress, Лента (РФ, могут блокироваться антиботом) и игровые площадки "
    "CheapShark, Steam, GOG.\n"
    "Разделы «🔥 Скидки сейчас»: 🎮 Игры, 🍎 Продукты, 📱 Электроника (в т.ч. всё для ПК), "
    "🛍 Товары (одежда, дом и дача, красота и здоровье, спорт, авто, детям, канцелярия).\n"
    "Промокоды: с promokod.pikabu.ru (WB, Ozon, Купер, М.Видео, Мегамаркет, Citilink, Самокат)."
)


@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(HELP_TEXT, parse_mode=ParseMode.HTML, reply_markup=main_menu())


# ---------------- донаты звёздами Telegram ----------------
DONATE_TEXT = (
    "⭐ <b>Поддержать развитие бота</b>\n\n"
    "Бот бесплатный и развивается на энтузиазме. Можно отправить звёзды Telegram — "
    "они пойдут на развитие: обновления, серверы и новые магазины.\n\n"
    "Выбери сумму:"
)


def donate_kb() -> InlineKeyboardMarkup:
    rows = []
    row = []
    for amount in DONATE_OPTIONS:
        row.append(InlineKeyboardButton(text=f"⭐ {amount}", callback_data=f"donate:{amount}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("donate"))
async def cmd_donate(message: Message):
    await message.answer(DONATE_TEXT, parse_mode=ParseMode.HTML, reply_markup=donate_kb())


@router.callback_query(F.data == "donate")
async def cb_donate(cb: CallbackQuery):
    await cb.answer()
    await cb.message.answer(DONATE_TEXT, parse_mode=ParseMode.HTML, reply_markup=donate_kb())


@router.callback_query(F.data.startswith("donate:"))
async def cb_donate_amount(cb: CallbackQuery):
    try:
        amount = int(cb.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await cb.answer("Ошибка суммы")
        return
    if amount not in DONATE_OPTIONS:
        await cb.answer("Недопустимая сумма")
        return
    await cb.answer()
    storage.ensure_user(cb.from_user.id)
    try:
        await cb.bot.send_invoice(
            chat_id=cb.message.chat.id,
            title="Поддержка развития бота скидок",
            description=f"Донат {amount} ⭐ на развитие бота. Спасибо за поддержку!",
            payload=f"donate:{cb.from_user.id}:{amount}:{int(time.time())}",
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"Поддержка {amount} ⭐", amount=amount)],
        )
    except Exception as e:
        log.warning("donate invoice: %s", e)
        await cb.message.answer("😞 Не удалось выставить счёт. Попробуй позже.")


@router.pre_checkout_query()
async def pre_checkout_donate(q: PreCheckoutQuery):
    payload = q.invoice_payload or ""
    if payload.startswith("donate:"):
        await q.answer(ok=True)
    else:
        await q.answer(ok=False, error_message="Неизвестный платёж.")


@router.message(F.successful_payment)
async def on_successful_payment(message: Message):
    sp = message.successful_payment
    if not sp or sp.currency != "XTR":
        return
    storage.ensure_user(message.from_user.id)
    storage.add_donation(
        message.from_user.id, int(sp.total_amount), sp.currency,
        sp.invoice_payload, sp.telegram_payment_charge_id,
    )
    storage.log_event(message.from_user.id, "donate", str(sp.total_amount))
    await message.answer(
        f"🙏 <b>Спасибо за поддержку!</b>\n\n"
        f"Получено <b>{sp.total_amount} ⭐</b> на развитие бота. Это очень помогает!",
        parse_mode=ParseMode.HTML, reply_markup=main_menu(),
    )


# ---------------- админка и статистика ----------------
def _admin_ids_from_message(message: Message):
    ids, bad = [], []
    if message.reply_to_message and message.reply_to_message.from_user:
        uid = int(message.reply_to_message.from_user.id)
        if uid not in ids:
            ids.append(uid)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1:
        for raw in parts[1].replace(",", " ").split():
            token = raw.strip().lstrip("@")
            if not token:
                continue
            if token.isdigit():
                uid = int(token)
                if uid not in ids:
                    ids.append(uid)
            else:
                bad.append(raw.strip())
    return ids, bad


def _category_label(detail: str) -> str:
    key, _, ck = (detail or "").partition(":")
    if key in SOURCE_MAP and ck:
        found = _find_cat(key, ck)
        if found:
            return f"{SOURCE_MAP[key].title}: {found[3]}"
    return detail or "—"


def format_admin_stats(stats: dict) -> str:
    lines = [
        f"🛠 <b>Админ-панель</b> · период: {stats['days']} дн.",
        "",
        "👥 <b>Люди</b>",
        f"• Всего пользователей: <b>{stats['total_users']}</b>; новых за период: <b>{stats['new_users']}</b>",
        f"• Активных за период: <b>{stats['active_users']}</b>",
        f"• Возвращаются (2+ дня): <b>{stats['repeat_users']}</b> — <b>{stats['repeat_rate']}%</b> активных",
        f"• /start за период: <b>{stats['starts_period']}</b> (всего: {stats['starts_total']})",
        "",
        "🔎 <b>Активность</b>",
        f"• Поисков: <b>{stats['searches']}</b>; просмотров категорий: <b>{stats['category_views']}</b>",
        f"• Показов товаров: <b>{stats['views']}</b> (уникальных: {stats['unique_products']}; пользователей: {stats['view_users']})",
        f"• Переходов по товарам: <b>{stats['clicks']}</b> (уникальных товаров: {stats['click_products']}; пользователей: {stats['click_users']})",
        f"• <b>CTR товаров (клики / показы): {stats['ctr']}%</b>",
        f"• Доля пользователей, кликнувших товар: <b>{stats['click_user_rate']}%</b>",
        f"• Переходов в магазины: <b>{stats['store_clicks']}</b>",
        f"• Донаты ⭐: за период <b>{stats.get('donations_stars', 0)}</b> ⭐ "
        f"({stats.get('donations_count', 0)} шт., {stats.get('donation_donors', 0)} чел.); "
        f"всего {stats.get('donations_stars_total', 0)} ⭐",
        f"• За всё время: показов {stats['views_total']}, кликов {stats['clicks_total']}",
    ]
    if stats["top_views"]:
        lines.append("\n👀 <b>Топ товаров по показам:</b>")
        for i, p in enumerate(stats["top_views"][:6], 1):
            lines.append(
                f"{i}. {_esc(_short(p['title'], 40))} — {p['views']} показов, "
                f"{p['clicks']} кликов, CTR {p['ctr']}%"
            )
    if stats["top_clicks"]:
        lines.append("\n🛒 <b>Чаще всего переходят:</b>")
        for i, p in enumerate(stats["top_clicks"][:6], 1):
            lines.append(
                f"{i}. {_esc(_short(p['title'], 40))} — {p['clicks']} кликов ({p['users']} чел.)"
            )
    if stats["top_searches"]:
        lines.append("\n🔎 <b>Топ запросов:</b> " + ", ".join(
            f"«{_esc(_short(s['query'], 24))}» ({s['n']})" for s in stats["top_searches"]
        ))
    if stats["top_categories"]:
        lines.append("📂 <b>Топ категорий:</b> " + ", ".join(
            f"{_esc(_category_label(c['category']))} ({c['n']})" for c in stats["top_categories"]
        ))
    if stats["top_stores"]:
        lines.append("🏪 <b>Топ магазинов по кликам:</b> " + ", ".join(
            f"{_esc(SOURCE_MAP[s['source']].title if s['source'] in SOURCE_MAP else s['source'])} ({s['n']})"
            for s in stats["top_stores"]
        ))
    if stats.get("top_donors"):
        lines.append("\n⭐ <b>Топ донатеров:</b> " + ", ".join(
            f"<code>{d['user_id']}</code> — {d['stars']} ⭐" for d in stats["top_donors"]
        ))
    return "\n".join(lines)[:4000]


@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not storage.is_admin(message.from_user.id):
        await message.answer("⛔ Нет доступа.")
        return
    args = (message.text or "").split(maxsplit=1)
    days = 7
    if len(args) > 1:
        try:
            days = max(1, min(365, int(args[1].strip())))
        except ValueError:
            await message.answer("Формат: <code>/admin [дней]</code>, например <code>/admin 7</code>.",
                                 parse_mode=ParseMode.HTML)
            return
    await message.answer(format_admin_stats(storage.admin_stats(days)),
                         parse_mode=ParseMode.HTML, reply_markup=main_menu())


@router.message(Command("admins"))
async def cmd_admins(message: Message):
    if not storage.is_admin(message.from_user.id):
        await message.answer("⛔ Нет доступа.")
        return
    ids = storage.list_admins()
    lines = [f"👑 Владелец: <code>{OWNER_ADMIN_ID}</code>"]
    others = [u for u in ids if u != OWNER_ADMIN_ID]
    if others:
        lines.append("🛠 Админы: " + ", ".join(f"<code>{u}</code>" for u in others))
    else:
        lines.append("Других админов пока нет. Добавь: <code>/addadmin &lt;user_id&gt;</code>")
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(Command("addadmin"))
async def cmd_addadmin(message: Message):
    if not storage.is_admin(message.from_user.id):
        await message.answer("⛔ Нет доступа.")
        return
    ids, bad = _admin_ids_from_message(message)
    if not ids:
        await message.answer(
            "Формат: <code>/addadmin 123456789 [ещё_id]</code> — числовой Telegram ID "
            "(можно несколько через пробел/запятую) или ответь на сообщение пользователя командой /addadmin.",
            parse_mode=ParseMode.HTML,
        )
        return
    added, existed = [], []
    for uid in ids:
        if storage.add_admin(uid, added_by=message.from_user.id):
            added.append(uid)
            await _set_admin_commands(message.bot, uid, True)
        else:
            existed.append(uid)
    parts = []
    if added:
        parts.append("✅ Добавлены админы: " + ", ".join(f"<code>{u}</code>" for u in added))
    if existed:
        parts.append("ℹ️ Уже были админами: " + ", ".join(f"<code>{u}</code>" for u in existed))
    if bad:
        parts.append("⚠️ Не понял ID: " + ", ".join(_esc(b) for b in bad) +
                     ". Нужен числовой Telegram ID или ответ на сообщение пользователя.")
    await message.answer("\n".join(parts), parse_mode=ParseMode.HTML)


@router.message(Command("deladmin"))
async def cmd_deladmin(message: Message):
    if not storage.is_admin(message.from_user.id):
        await message.answer("⛔ Нет доступа.")
        return
    ids, bad = _admin_ids_from_message(message)
    if not ids:
        await message.answer(
            "Формат: <code>/deladmin 123456789</code> или ответь на сообщение пользователя командой /deladmin.",
            parse_mode=ParseMode.HTML,
        )
        return
    removed, missing, denied = [], [], []
    for uid in ids:
        if uid == OWNER_ADMIN_ID:
            denied.append(uid)
        elif storage.remove_admin(uid):
            removed.append(uid)
            await _set_admin_commands(message.bot, uid, False)
        else:
            missing.append(uid)
    parts = []
    if removed:
        parts.append("🗑 Убраны из админов: " + ", ".join(f"<code>{u}</code>" for u in removed))
    if denied:
        parts.append("⛔ Владельца убрать нельзя: " + ", ".join(f"<code>{u}</code>" for u in denied))
    if missing:
        parts.append("ℹ️ Не были админами: " + ", ".join(f"<code>{u}</code>" for u in missing))
    if bad:
        parts.append("⚠️ Не понял ID: " + ", ".join(_esc(b) for b in bad))
    await message.answer("\n".join(parts), parse_mode=ParseMode.HTML)


@router.message(F.text)
async def fallback(message: Message):
    await message.answer(
        "Не понял команду. Используй меню или /help. Например: /search наушники",
        reply_markup=main_menu(),
    )


BASE_COMMANDS = [
    BotCommand(command="start", description="Меню"),
    BotCommand(command="search", description="Поиск скидок"),
    BotCommand(command="hot", description="Лучшие скидки сейчас"),
    BotCommand(command="promos", description="Промокоды"),
    BotCommand(command="shops", description="Магазины"),
    BotCommand(command="watch", description="Следить за запросом"),
    BotCommand(command="watches", description="Отслеживаемое"),
    BotCommand(command="unwatch", description="Убрать запрос"),
    BotCommand(command="digest", description="Дайджест сейчас"),
    BotCommand(command="settings", description="Минимальная скидка"),
    BotCommand(command="donate", description="Поддержать звёздами"),
    BotCommand(command="cancel", description="Отменить ввод"),
    BotCommand(command="help", description="Справка"),
]
ADMIN_COMMANDS = [
    BotCommand(command="admin", description="Админ-панель и статистика"),
    BotCommand(command="addadmin", description="Добавить админа"),
    BotCommand(command="deladmin", description="Удалить админа"),
    BotCommand(command="admins", description="Список админов"),
]


async def _set_admin_commands(bot: Bot, user_id: int, admin: bool = True):
    try:
        await bot.set_my_commands(
            BASE_COMMANDS + (ADMIN_COMMANDS if admin else []),
            scope=BotCommandScopeChat(chat_id=user_id),
        )
    except Exception as e:
        log.warning("Не поставил команды для чата %s: %s", user_id, e)


async def set_commands(bot: Bot):
    await bot.set_my_commands(BASE_COMMANDS)
    for admin_id in storage.list_admins():
        await _set_admin_commands(bot, admin_id, True)


def _apply_api_ip():
    """Если задан TELEGRAM_API_IP, резолвить api.telegram.org в этот IP
    (локальный DNS может отдавать недоступный адрес)."""
    if not TELEGRAM_API_IP:
        return
    import socket
    _orig = socket.getaddrinfo

    def _patched(host, port, *args, **kwargs):
        if host == "api.telegram.org":
            host = TELEGRAM_API_IP
        return _orig(host, port, *args, **kwargs)

    socket.getaddrinfo = _patched


async def main():
    if not BOT_TOKEN or BOT_TOKEN == "ВСТАВЬ_ТОКЕН_БОТА":
        print("Нет токена! Впиши токен бота в переменную окружения DEALS_BOT_TOKEN "
              "или в файл token.txt рядом с bot.py (получить у @BotFather).")
        return
    _apply_api_ip()
    storage.init_db()
    storage.ensure_admin(OWNER_ADMIN_ID, added_by=0)
    bot = TrackedBot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await set_commands(bot)
    refresh_task = asyncio.create_task(refresh_worker(bot))
    warm_task = asyncio.create_task(browser_fetch.warmup())
    log.info("Deals bot started")
    try:
        await dp.start_polling(bot)
    finally:
        refresh_task.cancel()
        warm_task.cancel()
        try:
            await browser_fetch.close()
        except Exception:
            pass
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
