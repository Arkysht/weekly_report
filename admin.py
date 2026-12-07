"""Админка в Telegram: кабинеты, индивидуальные шаблоны отчётов, расписание.

Доступ только у пользователей из config.ADMIN_IDS и только в личке с ботом
(кроме /chatid — её можно вызвать в группе, чтобы узнать ID чата клиента).

Формат callback_data: "<действие>:<аргументы через двоеточие>". У шаблона
путь задаётся индексами секции и блока, "-" — если уровень не нужен.
"""

import copy
import datetime
import io
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from sender import WEEKDAYS_RU, make_report, safe_error, next_run, send_account_report, send_all, send_text, target_chat
from storage import Store, migrate_account, normalize_account_id, validate_accounts
from weekly_report import (
    AUTO_COUNT_CATEGORY, CAMPAIGN_TYPES, MESSAGE_ACTION_TYPE, PURCHASE_ACTION_TYPE, TRAFFIC_AUTO_COUNT,
    block_category, validate_report,
)

log = logging.getLogger(__name__)

MAX_JSON_BYTES = 1_000_000
CLEAR = "-"  # ввод «-» очищает необязательное поле

NEW_BLOCK: Dict[str, Any] = {"label": None, "keywords": None, "auto_count": None, "manual_fields": None}
NEW_SECTION: Dict[str, Any] = {"header": "📩 Нова секція", "blocks": [NEW_BLOCK]}
NEW_TEMPLATE: Dict[str, Any] = {
    "greeting": "Відправляю короткий звіт за {period} ({account_name})\n",
    "total_spend_line": True,
    "sections": [
        {
            "header": "📩 Повідомлення",
            "blocks": [{"label": None, "keywords": None, "auto_count": None, "manual_fields": ["Переписки"]}],
        }
    ],
}

# (уровень, поле) -> (название, тип ввода, подсказка)
# типы: text — обязательная строка; text? — строка или «-»; list? — список или «-»; lines? — по строкам или «-»
TEMPLATE_FIELDS: Dict[Tuple[str, str], Tuple[str, str, str]] = {
    ("root", "greeting"): ("Приветствие", "text", "Можно использовать {period} и {account_name}."),
    ("root", "currency_override"): ("Валюта", "text?", "Например $ или zł. «-» — брать валюту из кабинета."),
    ("root", "spend_label"): ("Подпись расхода в блоках", "text?", "«-» — по умолчанию «Потрачено»."),
    ("root", "month_line_template"): (
        "Строка расходов за месяц", "text?",
        "Доступно {month_name}, {amount:,.2f}, {currency}. «-» — стандартная строка.",
    ),
    ("root", "debt_line_template"): (
        "Строка задолженности", "text?", "Доступно {amount:,.2f}, {currency}. «-» — стандартная строка.",
    ),
    ("section", "header"): ("Заголовок секции", "text?", "«-» — без заголовка: блоки секции пойдут сразу."),
    ("section", "keywords"): (
        "Условие показа секции", "list?",
        "Секция выводится, только если есть кампании с этими словами в названии. "
        "Через запятую или по одному в строке. «-» — показывать всегда.",
    ),
    ("block", "label"): ("Подпись блока", "text?", "«-» — без подписи."),
    ("block", "keywords"): (
        "Ключевые слова кампаний", "list?",
        "Какие кампании попадают в блок (по названию, без учёта регистра). "
        "Через запятую или по одному в строке. «-» — без фильтра по словам: если включён автоподсчёт "
        "лидов, покупок, сообщений или трафика, берутся все кампании этого типа, иначе — все кампании кабинета.",
    ),
    ("block", "exclude_keywords"): ("Исключить кампании со словами", "list?", "Через запятую. «-» — ничего не исключать."),
    ("block", "manual_fields"): (
        "Ручные поля", "lines?", "По одному полю в строке, в отчёте будут как «Поле: ____». «-» — без ручных полей.",
    ),
    ("block", "auto_count"): ("Своё событие Meta", "text", "Например purchase или offsite_conversion.custom.123."),
}

ACCOUNT_FIELDS: Dict[str, Tuple[str, str]] = {
    "name": ("Название", "Как кабинет называется в отчёте."),
    "chat_id": (
        "Чат для отчётов",
        "ID чата (число, у групп начинается с -). Чтобы узнать ID: добавьте бота в чат и отправьте там /chatid. "
        "«-» — основной чат.",
    ),
    "custom_requests_action_type": (
        "Событие-результат (стандартный отчёт)",
        "Тип события Meta, который считать результатом, например "
        "onsite_conversion.messaging_conversation_started_7d. «-» — определять автоматически.",
    ),
}


class Input(StatesGroup):
    value = State()


router = Router(name="admin")
chatid_router = Router(name="chatid")
guest_router = Router(name="guest")


def setup_routers(admin_ids: List[int]) -> List[Router]:
    """Вешает фильтры доступа и возвращает роутеры в порядке подключения."""
    is_admin = F.from_user.id.in_(set(admin_ids))
    chatid_router.message.filter(is_admin)
    router.message.filter(is_admin, F.chat.type == "private")
    router.callback_query.filter(is_admin)
    guest_router.message.filter(~is_admin, F.chat.type == "private")
    return [chatid_router, router, guest_router]


# ============================ ВСПОМОГАТЕЛЬНОЕ ============================

def kb(rows: List[List[Tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


CANCEL_KB = kb([[("✖️ Отмена", "x")]])


async def render(event: Any, text: str, markup: Optional[InlineKeyboardMarkup] = None) -> None:
    """Показывает экран: у кнопки — редактирует сообщение, у текста — шлёт новое."""
    if isinstance(event, CallbackQuery):
        try:
            await event.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e):
                await event.message.answer(text, reply_markup=markup)
        try:
            await event.answer()
        except TelegramBadRequest:
            pass
    else:
        await event.answer(text, reply_markup=markup)


def show(value: Any) -> str:
    if value is None or value == "" or value == []:
        return "—"
    if isinstance(value, list):
        return ", ".join(value)
    return str(value)


def short(text: str, limit: int = 40) -> str:
    text = text.replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def parse_list(text: str, by_lines_only: bool = False) -> List[str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if by_lines_only or len(lines) > 1:
        items = lines
    else:
        items = text.split(",")
    return [item.strip() for item in items if item.strip()]


def schedule_str(store: Store, tz: ZoneInfo) -> str:
    s = store.settings
    nxt = next_run(datetime.datetime.now(tz), s)
    return (
        f"Рассылка: {WEEKDAYS_RU[int(s['schedule_weekday'])]}, {s['schedule_time']} ({tz.key})\n"
        f"Следующая: {nxt.strftime('%d.%m %H:%M')}"
    )


def tpl_target(acc: Dict[str, Any], si: str, bi: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Возвращает (уровень, объект шаблона) по пути si/bi."""
    report = acc.get("report")
    if report is None:
        return "root", None
    if si == "-":
        return "root", report
    try:
        section = report["sections"][int(si)]
        if bi == "-":
            return "section", section
        return "block", section["blocks"][int(bi)]
    except (IndexError, ValueError, KeyError):
        return "root", None


def json_file(data: Any, filename: str) -> BufferedInputFile:
    return BufferedInputFile(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"), filename=filename)


def safe_filename(name: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in name)[:40] or "account"


# ============================ ЭКРАНЫ ============================

def main_view(store: Store, tz: ZoneInfo) -> Tuple[str, InlineKeyboardMarkup]:
    paused = sum(1 for a in store.accounts if a.get("paused"))
    text = (
        "⚙️ Админка еженедельных отчётов\n\n"
        f"Кабинетов: {len(store.accounts)}" + (f" (на паузе: {paused})" if paused else "") + "\n"
        + schedule_str(store, tz)
    )
    return text, kb([[("📋 Кабинеты", "al")], [("🗓 Расписание и рассылка", "s")]])


def accounts_view(store: Store) -> Tuple[str, InlineKeyboardMarkup]:
    rows = []
    for acc in store.accounts:
        marks = ("⏸ " if acc.get("paused") else "") + ("🧩 " if acc.get("report") else "")
        rows.append([(f"{marks}{acc['name']}", f"ac:{acc['fb_account_id']}")])
    rows.append([("➕ Добавить кабинет", "aa")])
    rows.append([("⬅️ Меню", "m")])
    text = "📋 Кабинеты\n\n⏸ — на паузе, 🧩 — индивидуальный шаблон"
    if not store.accounts:
        text += "\n\nПока нет ни одного кабинета."
    return text, kb(rows)


def account_view(acc: Dict[str, Any], default_chat: int) -> Tuple[str, InlineKeyboardMarkup]:
    a = acc["fb_account_id"]
    chat = f"{acc['chat_id']}" if acc.get("chat_id") else f"основной ({default_chat})"
    lines = [
        f"🏷 {acc['name']}",
        f"ID: {a}",
        f"Чат: {chat}",
        f"Статус: {'⏸ на паузе' if acc.get('paused') else '▶️ активен'}",
        f"Отчёт: {'🧩 индивидуальный шаблон' if acc.get('report') else 'стандартный'}",
    ]
    if not acc.get("report"):
        lines.append(f"Событие-результат: {show(acc.get('custom_requests_action_type')) if acc.get('custom_requests_action_type') else 'авто'}")
    rows = [
        [("👁 Предпросмотр", f"ap:{a}"), ("📤 Отправить сейчас", f"as:{a}")],
        [("▶️ Снять с паузы" if acc.get("paused") else "⏸ Пауза", f"az:{a}"), ("🧩 Шаблон отчёта", f"tr:{a}")],
        [("✏️ Название", f"ae:{a}:name"), ("💬 Чат", f"ae:{a}:chat_id")],
    ]
    if not acc.get("report"):
        rows.append([("🎯 Событие-результат", f"ae:{a}:custom_requests_action_type")])
    rows.append([("🗑 Удалить кабинет", f"ad:{a}")])
    rows.append([("⬅️ Кабинеты", "al")])
    return "\n".join(lines), kb(rows)


def section_title(section: Dict[str, Any], limit: int = 40) -> str:
    return short(section.get("header") or "(без заголовка)", limit)


def template_view(acc: Dict[str, Any]) -> Tuple[str, InlineKeyboardMarkup]:
    a = acc["fb_account_id"]
    report = acc.get("report")
    if not report:
        text = (
            f"🧩 Шаблон отчёта: {acc['name']}\n\n"
            "Сейчас у кабинета стандартный отчёт. Можно создать индивидуальный шаблон "
            "с нуля (заготовка, которую потом поправить кнопками) или загрузить готовый JSON."
        )
        return text, kb([
            [("➕ Создать шаблон", f"tc:{a}")],
            [("📤 Загрузить JSON", f"ti:{a}")],
            [("⬅️ Кабинет", f"ac:{a}")],
        ])
    text = "\n".join([
        f"🧩 Шаблон отчёта: {acc['name']}",
        "",
        f"Приветствие: {short(report.get('greeting', ''), 80)}",
        f"Валюта: {show(report.get('currency_override')) if report.get('currency_override') else 'из кабинета'}",
        f"Строка общего бюджета: {'да' if report.get('total_spend_line') else 'нет'}",
        f"Подпись расхода: {report.get('spend_label') or 'Потрачено'}",
        f"Строка за месяц: {'своя' if report.get('month_line_template') else 'стандартная'}",
        f"Строка задолженности: {'своя' if report.get('debt_line_template') else 'стандартная'}",
        "",
        "Секции:",
    ] + [f"{i + 1}. {section_title(s)}" for i, s in enumerate(report.get("sections", []))])
    rows = [
        [("✏️ Приветствие", f"te:{a}:-:-:greeting"), ("💱 Валюта", f"te:{a}:-:-:currency_override")],
        [(f"{'✅' if report.get('total_spend_line') else '⬜️'} Строка общего бюджета", f"tt:{a}:-:-:total_spend_line")],
        [("✏️ Подпись расхода", f"te:{a}:-:-:spend_label")],
        [("✏️ Строка за месяц", f"te:{a}:-:-:month_line_template"), ("✏️ Строка долга", f"te:{a}:-:-:debt_line_template")],
    ]
    for i, s in enumerate(report.get("sections", [])):
        rows.append([(f"📂 {i + 1}. {section_title(s, 30)}", f"ts:{a}:{i}")])
    rows += [
        [("➕ Секция", f"tsa:{a}"), ("👁 Предпросмотр", f"ap:{a}")],
        [("📥 Выгрузить JSON", f"tx:{a}"), ("📤 Загрузить JSON", f"ti:{a}")],
        [("🗑 Удалить шаблон", f"td:{a}")],
        [("⬅️ Кабинет", f"ac:{a}")],
    ]
    return text, kb(rows)


def section_view(acc: Dict[str, Any], si: int) -> Tuple[str, InlineKeyboardMarkup]:
    a = acc["fb_account_id"]
    section = acc["report"]["sections"][si]
    text = "\n".join([
        f"📂 Секция {si + 1}: {section.get('header') or '(без заголовка)'}",
        f"Показывать только если есть кампании со словами: {show(section.get('keywords'))}",
        "",
        "Блоки:",
    ] + [f"{i + 1}. {b.get('label') or '(без подписи)'} — {block_campaigns_str(b)}"
         for i, b in enumerate(section.get("blocks", []))])
    rows = [
        [("✏️ Заголовок", f"te:{a}:{si}:-:header"), ("🔎 Условие показа", f"te:{a}:{si}:-:keywords")],
    ]
    for i, b in enumerate(section.get("blocks", [])):
        rows.append([(f"🧱 {i + 1}. {short(b.get('label') or '(без подписи)', 30)}", f"tb:{a}:{si}:{i}")])
    rows += [
        [("➕ Блок", f"tba:{a}:{si}"), ("🗑 Удалить секцию", f"tsd:{a}:{si}")],
        [("⬅️ Шаблон", f"tr:{a}")],
    ]
    return text, kb(rows)


CATEGORY_RU = {"leads": "лиды", "purchase": "покупки", "message": "сообщения", "traffic": "трафик"}


def auto_count_str(value: Optional[str]) -> str:
    if not value:
        return "нет (только ручные поля)"
    if value == "lead_priority":
        return "лиды"
    if value == PURCHASE_ACTION_TYPE:
        return "покупки"
    if value == MESSAGE_ACTION_TYPE:
        return "сообщения (начатые переписки)"
    if value == TRAFFIC_AUTO_COUNT:
        return "трафик (подписчики и цена — пустые строки, заполняются вручную)"
    return f"своё событие {value}"


CAMPAIGN_TYPE_BUTTONS = [
    ("auto", "Авто (по автоподсчёту)"),
    ("all", "Все кампании"),
    ("purchase", "Покупки"),
    ("leads", "Лиды"),
    ("message", "Сообщения"),
    ("traffic", "Трафик"),
]


def block_campaigns_str(block: Dict[str, Any]) -> str:
    category = block_category(block)
    if block.get("keywords"):
        text = "со словами: " + show(block["keywords"])
        return text + (f"; только с целью «{CATEGORY_RU[category]}»" if category else "")
    if category:
        return f"все кампании с целью «{CATEGORY_RU[category]}»"
    return "все кампании кабинета"


def campaign_type_view(acc: Dict[str, Any], si: int, bi: int) -> Tuple[str, InlineKeyboardMarkup]:
    a = acc["fb_account_id"]
    block = acc["report"]["sections"][si]["blocks"][bi]
    p = f"{a}:{si}:{bi}"
    current = block.get("campaign_type") or "auto"
    text = (
        f"🎯 Какие кампании брать в блок {bi + 1}\n"
        f"Сейчас: {block_campaigns_str(block)}\n\n"
        "• Авто — тип берётся из автоподсчёта (лиды, покупки, сообщения, трафик), "
        "а при своём событии или без автоподсчёта — все кампании.\n"
        "• Покупки / Лиды / Сообщения / Трафик — только кампании с такой целью "
        "(удобно, если считаете своё событие, например кастомную конверсию).\n"
        "• Все кампании — весь кабинет.\n\n"
        "Если заданы ключевые слова, тип применяется вместе с ними."
    )
    rows = [
        [(f"{'🔘' if current == ct else '⚪️'} {label}", f"tcs:{p}:{ct}")]
        for ct, label in CAMPAIGN_TYPE_BUTTONS
    ]
    rows.append([("⬅️ Блок", f"tb:{p}")])
    return text, kb(rows)


def block_view(acc: Dict[str, Any], si: int, bi: int) -> Tuple[str, InlineKeyboardMarkup]:
    a = acc["fb_account_id"]
    block = acc["report"]["sections"][si]["blocks"][bi]
    p = f"{a}:{si}:{bi}"
    text = "\n".join([
        f"🧱 Секция {si + 1}, блок {bi + 1}",
        f"Подпись: {show(block.get('label'))}",
        f"Кампании: {block_campaigns_str(block)}",
        f"Исключить: {show(block.get('exclude_keywords'))}",
        f"Автоподсчёт: {auto_count_str(block.get('auto_count'))}",
        "Ручные поля: " + ("\n  • " + "\n  • ".join(block["manual_fields"]) if block.get("manual_fields") else "—"),
        f"Пустая строка для комментария: {'да' if block.get('manual_note') else 'нет'}",
    ])
    ac = block.get("auto_count")
    rows = [
        [("✏️ Подпись", f"te:{p}:label"), ("🔎 Ключевые слова", f"te:{p}:keywords")],
        [("🚫 Исключить слова", f"te:{p}:exclude_keywords"), ("📝 Ручные поля", f"te:{p}:manual_fields")],
        [(f"{'✅' if block.get('manual_note') else '⬜️'} Строка для комментария", f"tt:{p}:manual_note")],
        [("🎯 Какие кампании брать", f"tct:{p}")],
        [
            (f"{'🔘' if not ac else '⚪️'} Без автоподсчёта", f"tac:{p}:none"),
            (f"{'🔘' if ac == 'lead_priority' else '⚪️'} Лиды", f"tac:{p}:lead"),
        ],
        [
            (f"{'🔘' if ac == PURCHASE_ACTION_TYPE else '⚪️'} Покупки", f"tac:{p}:purchase"),
            (f"{'🔘' if ac == MESSAGE_ACTION_TYPE else '⚪️'} Сообщения", f"tac:{p}:msg"),
        ],
        [
            (f"{'🔘' if ac == TRAFFIC_AUTO_COUNT else '⚪️'} Трафик", f"tac:{p}:traffic"),
            (f"{'🔘' if ac and ac not in AUTO_COUNT_CATEGORY else '⚪️'} Своё событие…", f"tac:{p}:custom"),
        ],
        [("🗑 Удалить блок", f"tbd:{p}")],
        [("⬅️ Секция", f"ts:{a}:{si}")],
    ]
    return text, kb(rows)


def settings_view(store: Store, tz: ZoneInfo) -> Tuple[str, InlineKeyboardMarkup]:
    wd = int(store.settings["schedule_weekday"])
    short_days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
    day_row = [(("✅" if i == wd else "") + d, f"sd:{i}") for i, d in enumerate(short_days)]
    text = "🗓 Расписание и рассылка\n\n" + schedule_str(store, tz) + "\n\nОтчёты собираются за прошлую неделю (пн–вс)."
    return text, kb([
        day_row,
        [(f"🕘 Время: {store.settings['schedule_time']}", "st")],
        [("📤 Разослать всем сейчас", "sa")],
        [("📥 Выгрузить все кабинеты", "sx"), ("📤 Загрузить кабинеты", "si")],
        [("⬅️ Меню", "m")],
    ])


async def show_template_level(event: Any, acc: Dict[str, Any], si: str, bi: str) -> None:
    level, _ = tpl_target(acc, si, bi)
    if level == "block":
        await render(event, *block_view(acc, int(si), int(bi)))
    elif level == "section":
        await render(event, *section_view(acc, int(si)))
    else:
        await render(event, *template_view(acc))


# ============================ КОМАНДЫ ============================

@chatid_router.message(Command("chatid"))
async def cmd_chatid(message: Message) -> None:
    title = message.chat.title or message.chat.full_name or ""
    await message.answer(f"ID этого чата: {message.chat.id}" + (f"\n({title})" if title else ""))


@router.message(CommandStart())
@router.message(Command("menu"))
@router.message(Command("cancel"))
async def cmd_menu(message: Message, state: FSMContext, store: Store, tz: ZoneInfo) -> None:
    await state.clear()
    await render(message, *main_view(store, tz))


@guest_router.message()
async def guest(message: Message) -> None:
    await message.answer(
        "Это служебный бот, доступ только у администраторов.\n"
        f"Ваш Telegram ID: {message.from_user.id} — его можно добавить в ADMIN_IDS в config.py."
    )


# ============================ НАВИГАЦИЯ ============================

@router.callback_query(F.data == "m")
async def cb_main(cb: CallbackQuery, state: FSMContext, store: Store, tz: ZoneInfo) -> None:
    await state.clear()
    await render(cb, *main_view(store, tz))


@router.callback_query(F.data == "x")
async def cb_cancel(cb: CallbackQuery, state: FSMContext, store: Store, tz: ZoneInfo) -> None:
    await state.clear()
    text, markup = main_view(store, tz)
    await render(cb, "Отменено.\n\n" + text, markup)


@router.callback_query(F.data == "al")
async def cb_accounts(cb: CallbackQuery, state: FSMContext, store: Store) -> None:
    await state.clear()
    await render(cb, *accounts_view(store))


async def get_acc(cb: CallbackQuery, store: Store, acc_id: str) -> Optional[Dict[str, Any]]:
    acc = store.get(acc_id)
    if acc is None:
        await cb.answer("Кабинет не найден — возможно, его уже удалили.", show_alert=True)
    return acc


@router.callback_query(F.data.startswith("ac:"))
async def cb_account(cb: CallbackQuery, state: FSMContext, store: Store, default_chat: int) -> None:
    await state.clear()
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc:
        await render(cb, *account_view(acc, default_chat))


# ============================ КАБИНЕТЫ ============================

@router.callback_query(F.data == "aa")
async def cb_add(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Input.value)
    await state.update_data(target="add_name")
    await render(cb, "➕ Новый кабинет\n\nНапишите название кабинета (как оно будет в отчёте):", CANCEL_KB)


@router.callback_query(F.data.startswith("az:"))
async def cb_pause(cb: CallbackQuery, store: Store, default_chat: int) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc:
        store.set_field(acc["fb_account_id"], "paused", None if acc.get("paused") else True)
        await render(cb, *account_view(acc, default_chat))


@router.callback_query(F.data.startswith("ad:"))
async def cb_delete_ask(cb: CallbackQuery, store: Store) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc:
        a = acc["fb_account_id"]
        await render(
            cb,
            f"🗑 Удалить кабинет «{acc['name']}» ({a}) вместе с его шаблоном?\n"
            "Восстановить можно только из выгрузки JSON.",
            kb([[("Да, удалить", f"ady:{a}"), ("Нет", f"ac:{a}")]]),
        )


@router.callback_query(F.data.startswith("ady:"))
async def cb_delete(cb: CallbackQuery, store: Store) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc:
        await cb.message.answer_document(
            json_file(acc, f"{safe_filename(acc['name'])}_backup.json"),
            caption=f"Копия удалённого кабинета «{acc['name']}» на всякий случай.",
        )
        store.delete(acc["fb_account_id"])
        await render(cb, *accounts_view(store))


@router.callback_query(F.data.startswith("ae:"))
async def cb_edit_account(cb: CallbackQuery, state: FSMContext, store: Store) -> None:
    _, acc_id, field = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if not acc or field not in ACCOUNT_FIELDS:
        return
    title, hint = ACCOUNT_FIELDS[field]
    await state.set_state(Input.value)
    await state.update_data(target="acc", acc_id=acc_id, field=field)
    await render(cb, f"✏️ {title}\nСейчас: {show(acc.get(field))}\n\n{hint}\n\nНапишите новое значение:", CANCEL_KB)


@router.callback_query(F.data.startswith("ap:"))
async def cb_preview(cb: CallbackQuery, store: Store, default_chat: int) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if not acc:
        return
    await cb.answer("Собираю отчёт…")
    status = await cb.message.answer(f"⏳ Собираю отчёт «{acc['name']}» из Meta…")
    try:
        text = await make_report(acc)
    except Exception as e:  # noqa: BLE001
        log.exception("preview failed")
        await status.edit_text(f"❌ Не удалось собрать отчёт «{acc['name']}»: {safe_error(e)}")
        return
    await status.edit_text(f"👁 Предпросмотр — уйдёт в чат {target_chat(acc, default_chat)}:")
    await send_text(cb.bot, cb.message.chat.id, text)


@router.callback_query(F.data.startswith("as:"))
async def cb_send_ask(cb: CallbackQuery, store: Store, default_chat: int) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc:
        a = acc["fb_account_id"]
        await render(
            cb,
            f"📤 Отправить отчёт «{acc['name']}» за прошлую неделю в чат {target_chat(acc, default_chat)}?",
            kb([[("Да, отправить", f"asy:{a}"), ("Нет", f"ac:{a}")]]),
        )


@router.callback_query(F.data.startswith("asy:"))
async def cb_send(cb: CallbackQuery, store: Store, default_chat: int) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if not acc:
        return
    await cb.answer("Отправляю…")
    try:
        chat_id = await send_account_report(cb.bot, acc, default_chat)
        result = f"✅ Отчёт «{acc['name']}» отправлен в чат {chat_id}."
    except Exception as e:  # noqa: BLE001
        log.exception("send failed")
        result = f"❌ Не удалось отправить отчёт «{acc['name']}»: {safe_error(e)}"
    text, markup = account_view(acc, default_chat)
    await cb.message.answer(f"{result}\n\n{text}", reply_markup=markup)


# ============================ ШАБЛОН ============================

@router.callback_query(F.data.startswith("tr:"))
async def cb_template(cb: CallbackQuery, state: FSMContext, store: Store) -> None:
    await state.clear()
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc:
        await render(cb, *template_view(acc))


@router.callback_query(F.data.startswith("tc:"))
async def cb_template_create(cb: CallbackQuery, store: Store) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc:
        if not acc.get("report"):
            store.set_field(acc["fb_account_id"], "report", copy.deepcopy(NEW_TEMPLATE))
        await render(cb, *template_view(acc))


@router.callback_query(F.data.startswith("td:"))
async def cb_template_delete_ask(cb: CallbackQuery, store: Store) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc:
        a = acc["fb_account_id"]
        await render(
            cb,
            f"🗑 Удалить индивидуальный шаблон «{acc['name']}»? Кабинет перейдёт на стандартный отчёт.",
            kb([[("Да, удалить", f"tdy:{a}"), ("Нет", f"tr:{a}")]]),
        )


@router.callback_query(F.data.startswith("tdy:"))
async def cb_template_delete(cb: CallbackQuery, store: Store) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc and acc.get("report"):
        await cb.message.answer_document(
            json_file(acc["report"], f"{safe_filename(acc['name'])}_report.json"),
            caption="Копия удалённого шаблона на всякий случай.",
        )
        store.set_field(acc["fb_account_id"], "report", None)
    if acc:
        await render(cb, *template_view(acc))


@router.callback_query(F.data.startswith("tx:"))
async def cb_template_export(cb: CallbackQuery, store: Store) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if not acc or not acc.get("report"):
        return
    await cb.message.answer_document(
        json_file(acc["report"], f"{safe_filename(acc['name'])}_report.json"),
        caption=f"Шаблон «{acc['name']}». Поправьте и пришлите обратно через «📤 Загрузить JSON».",
    )
    await cb.answer()


@router.callback_query(F.data.startswith("ti:"))
async def cb_template_import(cb: CallbackQuery, state: FSMContext, store: Store) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc:
        await state.set_state(Input.value)
        await state.update_data(target="tpl_json", acc_id=acc["fb_account_id"])
        await render(
            cb,
            f"📤 Пришлите шаблон для «{acc['name']}»: файлом .json или текстом.\n"
            "Текущий шаблон будет заменён (копию пришлю перед заменой).",
            CANCEL_KB,
        )


@router.callback_query(F.data.startswith("ts:"))
async def cb_section(cb: CallbackQuery, state: FSMContext, store: Store) -> None:
    await state.clear()
    _, acc_id, si = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if acc:
        await show_template_level(cb, acc, si, "-")


@router.callback_query(F.data.startswith("tb:"))
async def cb_block(cb: CallbackQuery, state: FSMContext, store: Store) -> None:
    await state.clear()
    _, acc_id, si, bi = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if acc:
        await show_template_level(cb, acc, si, bi)


@router.callback_query(F.data.startswith("tsa:"))
async def cb_section_add(cb: CallbackQuery, store: Store) -> None:
    acc = await get_acc(cb, store, cb.data.split(":")[1])
    if acc and acc.get("report"):
        acc["report"]["sections"].append(copy.deepcopy(NEW_SECTION))
        store.save()
        await render(cb, *section_view(acc, len(acc["report"]["sections"]) - 1))


@router.callback_query(F.data.startswith("tsd:"))
async def cb_section_delete(cb: CallbackQuery, store: Store) -> None:
    _, acc_id, si = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if not acc or tpl_target(acc, si, "-")[0] != "section":
        return
    sections = acc["report"]["sections"]
    if len(sections) == 1:
        await cb.answer("Это единственная секция. Чтобы убрать всё, удалите шаблон целиком.", show_alert=True)
        return
    sections.pop(int(si))
    store.save()
    await render(cb, *template_view(acc))


@router.callback_query(F.data.startswith("tba:"))
async def cb_block_add(cb: CallbackQuery, store: Store) -> None:
    _, acc_id, si = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if not acc or tpl_target(acc, si, "-")[0] != "section":
        return
    blocks = acc["report"]["sections"][int(si)]["blocks"]
    blocks.append(copy.deepcopy(NEW_BLOCK))
    store.save()
    await render(cb, *block_view(acc, int(si), len(blocks) - 1))


@router.callback_query(F.data.startswith("tbd:"))
async def cb_block_delete(cb: CallbackQuery, store: Store) -> None:
    _, acc_id, si, bi = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if not acc or tpl_target(acc, si, bi)[0] != "block":
        return
    blocks = acc["report"]["sections"][int(si)]["blocks"]
    if len(blocks) == 1:
        await cb.answer("Это единственный блок секции. Удалите секцию целиком.", show_alert=True)
        return
    blocks.pop(int(bi))
    store.save()
    await render(cb, *section_view(acc, int(si)))


@router.callback_query(F.data.startswith("tt:"))
async def cb_toggle(cb: CallbackQuery, store: Store) -> None:
    _, acc_id, si, bi, field = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if not acc:
        return
    level, obj = tpl_target(acc, si, bi)
    if obj is None or (level, field) not in {("root", "total_spend_line"), ("block", "manual_note")}:
        return
    if obj.get(field):
        obj.pop(field, None)
    else:
        obj[field] = True
    store.save()
    await show_template_level(cb, acc, si, bi)


@router.callback_query(F.data.startswith("tac:"))
async def cb_auto_count(cb: CallbackQuery, state: FSMContext, store: Store) -> None:
    _, acc_id, si, bi, mode = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if not acc:
        return
    level, block = tpl_target(acc, si, bi)
    if level != "block" or block is None:
        return
    if mode == "custom":
        title, _, hint = TEMPLATE_FIELDS[("block", "auto_count")]
        await state.set_state(Input.value)
        await state.update_data(target="tpl", acc_id=acc_id, si=si, bi=bi, field="auto_count")
        own = acc.get("custom_requests_action_type")
        own_hint = f"\n\nУ кабинета настроено событие: {own}\nОтправьте «+», чтобы использовать его." if own else ""
        await render(
            cb, f"✏️ {title}\nСейчас: {show(block.get('auto_count'))}\n\n{hint}{own_hint}\n\nНапишите тип события:", CANCEL_KB
        )
        return
    modes = {
        "none": None, "lead": "lead_priority", "purchase": PURCHASE_ACTION_TYPE,
        "msg": MESSAGE_ACTION_TYPE, "traffic": TRAFFIC_AUTO_COUNT,
    }
    if mode not in modes:
        return
    block["auto_count"] = modes[mode]
    store.save()
    await render(cb, *block_view(acc, int(si), int(bi)))


@router.callback_query(F.data.startswith("tct:"))
async def cb_campaign_type_menu(cb: CallbackQuery, store: Store) -> None:
    _, acc_id, si, bi = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if acc and tpl_target(acc, si, bi)[0] == "block":
        await render(cb, *campaign_type_view(acc, int(si), int(bi)))


@router.callback_query(F.data.startswith("tcs:"))
async def cb_campaign_type_set(cb: CallbackQuery, store: Store) -> None:
    _, acc_id, si, bi, campaign_type = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if not acc or campaign_type not in CAMPAIGN_TYPES:
        return
    level, block = tpl_target(acc, si, bi)
    if level != "block" or block is None:
        return
    if campaign_type == "auto":
        block.pop("campaign_type", None)
    else:
        block["campaign_type"] = campaign_type
    store.save()
    await render(cb, *block_view(acc, int(si), int(bi)))


@router.callback_query(F.data.startswith("te:"))
async def cb_template_edit(cb: CallbackQuery, state: FSMContext, store: Store) -> None:
    _, acc_id, si, bi, field = cb.data.split(":")
    acc = await get_acc(cb, store, acc_id)
    if not acc:
        return
    level, obj = tpl_target(acc, si, bi)
    meta = TEMPLATE_FIELDS.get((level, field))
    if obj is None or meta is None:
        return
    title, _, hint = meta
    await state.set_state(Input.value)
    await state.update_data(target="tpl", acc_id=acc_id, si=si, bi=bi, field=field)
    current = obj.get(field)
    if isinstance(current, list):
        current_str = "\n".join(current)
    else:
        current_str = show(current)
    await render(cb, f"✏️ {title}\nСейчас:\n{current_str}\n\n{hint}\n\nНапишите новое значение:", CANCEL_KB)


# ============================ РАСПИСАНИЕ И ОБЩАЯ РАССЫЛКА ============================

@router.callback_query(F.data == "s")
async def cb_settings(cb: CallbackQuery, state: FSMContext, store: Store, tz: ZoneInfo) -> None:
    await state.clear()
    await render(cb, *settings_view(store, tz))


@router.callback_query(F.data.startswith("sd:"))
async def cb_set_weekday(cb: CallbackQuery, store: Store, tz: ZoneInfo) -> None:
    store.set_setting("schedule_weekday", int(cb.data.split(":")[1]))
    await render(cb, *settings_view(store, tz))


@router.callback_query(F.data == "st")
async def cb_set_time(cb: CallbackQuery, state: FSMContext, store: Store) -> None:
    await state.set_state(Input.value)
    await state.update_data(target="time")
    await render(cb, f"🕘 Время рассылки сейчас: {store.settings['schedule_time']}\n\nНапишите новое в формате ЧЧ:ММ, например 09:30:", CANCEL_KB)


@router.callback_query(F.data == "sa")
async def cb_send_all_ask(cb: CallbackQuery, store: Store) -> None:
    active = [a for a in store.accounts if not a.get("paused")]
    await render(
        cb,
        f"📤 Разослать отчёты за прошлую неделю по всем активным кабинетам ({len(active)}) прямо сейчас?\n"
        "Плановая рассылка по расписанию от этого не отменится.",
        kb([[("Да, разослать", "say"), ("Нет", "s")]]),
    )


@router.callback_query(F.data == "say")
async def cb_send_all(cb: CallbackQuery, store: Store, default_chat: int, tz: ZoneInfo) -> None:
    await cb.answer("Рассылаю…")
    status = await cb.message.answer("⏳ Рассылаю отчёты…")
    try:
        sent, errors = await send_all(cb.bot, store, default_chat)
        result = f"✅ Отправлено отчётов: {sent}" + (f"\n❌ Ошибок: {len(errors)} (подробности в основном чате)" if errors else "")
    except RuntimeError as e:
        result = f"⚠️ Не запущено: {e}"
    await status.edit_text(result)
    text, markup = settings_view(store, tz)
    await cb.message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "sx")
async def cb_export_all(cb: CallbackQuery, store: Store) -> None:
    await cb.message.answer_document(
        json_file(store.export_accounts(), "accounts.json"),
        caption="Все кабинеты с шаблонами. Это и резервная копия, и файл для переноса.",
    )
    await cb.answer()


@router.callback_query(F.data == "si")
async def cb_import_all(cb: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(Input.value)
    await state.update_data(target="all_json")
    await render(
        cb,
        "📤 Пришлите файл accounts.json со списком кабинетов.\n"
        "Текущий список будет ЗАМЕНЁН целиком (перед заменой пришлю копию текущего).",
        CANCEL_KB,
    )


# ============================ ВВОД ЗНАЧЕНИЙ ============================

async def read_json_input(message: Message, bot: Bot) -> Tuple[Any, Optional[str]]:
    """Достаёт JSON из файла или текста сообщения. Возвращает (данные, ошибка)."""
    if message.document:
        if (message.document.file_size or 0) > MAX_JSON_BYTES:
            return None, "файл слишком большой"
        buf = io.BytesIO()
        await bot.download(message.document, destination=buf)
        raw = buf.getvalue().decode("utf-8-sig", errors="replace")
    elif message.text:
        raw = message.text
    else:
        return None, "пришлите файл .json или текст"
    try:
        return json.loads(raw), None
    except json.JSONDecodeError as e:
        return None, f"это не JSON: {e}"


def format_errors(errors: List[str], limit: int = 15) -> str:
    shown = "\n".join(f"• {e}" for e in errors[:limit])
    if len(errors) > limit:
        shown += f"\n… и ещё {len(errors) - limit}"
    return shown


@router.message(Input.value)
async def on_input(message: Message, state: FSMContext, store: Store, default_chat: int, tz: ZoneInfo, bot: Bot) -> None:
    data = await state.get_data()
    target = data.get("target")
    text = (message.text or "").strip()

    # --- JSON (файл или текст) ---
    if target in ("tpl_json", "all_json"):
        payload, error = await read_json_input(message, bot)
        if error:
            await message.answer(f"❌ {error}. Попробуйте ещё раз.", reply_markup=CANCEL_KB)
            return
        if target == "tpl_json":
            acc = store.get(data["acc_id"])
            if acc is None:
                await state.clear()
                await message.answer("Кабинет не найден.")
                return
            errors = validate_report(payload)
            if errors:
                await message.answer("❌ Шаблон не сохранён:\n" + format_errors(errors), reply_markup=CANCEL_KB)
                return
            if acc.get("report"):
                await message.answer_document(
                    json_file(acc["report"], f"{safe_filename(acc['name'])}_report_old.json"),
                    caption="Предыдущая версия шаблона.",
                )
            migrate_account({"report": payload})
            store.set_field(acc["fb_account_id"], "report", payload)
            await state.clear()
            await message.answer("✅ Шаблон сохранён.")
            await render(message, *template_view(acc))
            return
        if isinstance(payload, dict) and "accounts" in payload:
            payload = payload["accounts"]
        errors = validate_accounts(payload)
        if errors:
            await message.answer("❌ Кабинеты не загружены:\n" + format_errors(errors), reply_markup=CANCEL_KB)
            return
        if store.accounts:
            await message.answer_document(
                json_file(store.export_accounts(), "accounts_before_import.json"),
                caption="Список кабинетов до загрузки.",
            )
        for acc in payload:
            acc["fb_account_id"] = normalize_account_id(acc["fb_account_id"])
        store.replace_all(payload)
        await state.clear()
        await message.answer(f"✅ Загружено кабинетов: {len(store.accounts)}")
        await render(message, *accounts_view(store))
        return

    if not text:
        await message.answer("Нужен текст. Попробуйте ещё раз.", reply_markup=CANCEL_KB)
        return

    # --- новый кабинет ---
    if target == "add_name":
        await state.update_data(target="add_id", name=text)
        await message.answer(
            f"Название: {text}\n\nТеперь ID рекламного кабинета — act_1234567890 или просто цифры "
            "(Ads Manager → Настройки кабинета).",
            reply_markup=CANCEL_KB,
        )
        return
    if target == "add_id":
        acc_id = normalize_account_id(text)
        if not acc_id:
            await message.answer("Не похоже на ID кабинета. Нужно act_ и цифры. Ещё раз:", reply_markup=CANCEL_KB)
            return
        if store.get(acc_id):
            await message.answer(f"Кабинет {acc_id} уже есть в списке. Другой ID:", reply_markup=CANCEL_KB)
            return
        acc = store.add(data["name"], acc_id)
        await state.clear()
        await message.answer("✅ Кабинет добавлен. Проверьте его через «👁 Предпросмотр».")
        await render(message, *account_view(acc, default_chat))
        return

    # --- время рассылки ---
    if target == "time":
        try:
            t = datetime.datetime.strptime(text, "%H:%M").time()
        except ValueError:
            await message.answer("Нужен формат ЧЧ:ММ, например 09:30. Ещё раз:", reply_markup=CANCEL_KB)
            return
        store.set_setting("schedule_time", t.strftime("%H:%M"))
        await state.clear()
        await render(message, *settings_view(store, tz))
        return

    acc = store.get(data.get("acc_id", ""))
    if acc is None:
        await state.clear()
        await message.answer("Кабинет не найден — возможно, его уже удалили.")
        return

    # --- поле кабинета ---
    if target == "acc":
        field = data["field"]
        value: Any
        if field == "name":
            value = text
        elif field == "chat_id":
            if text == CLEAR:
                value = None
            else:
                try:
                    value = int(text)
                except ValueError:
                    await message.answer("ID чата — это число (у групп с минусом). Ещё раз:", reply_markup=CANCEL_KB)
                    return
        else:
            value = None if text == CLEAR else text
        store.set_field(acc["fb_account_id"], field, value)
        await state.clear()
        await render(message, *account_view(acc, default_chat))
        return

    # --- поле шаблона ---
    if target == "tpl":
        si, bi, field = data["si"], data["bi"], data["field"]
        level, obj = tpl_target(acc, si, bi)
        meta = TEMPLATE_FIELDS.get((level, field))
        if obj is None or meta is None:
            await state.clear()
            await message.answer("Этот элемент шаблона уже не существует.")
            return
        kind = meta[1]
        if field == "auto_count" and text == "+" and acc.get("custom_requests_action_type"):
            text = acc["custom_requests_action_type"]
        if text == CLEAR and kind.endswith("?"):
            new_value: Any = None
        elif kind.startswith("list"):
            new_value = parse_list(text)
        elif kind.startswith("lines"):
            new_value = parse_list(text, by_lines_only=True)
        else:
            new_value = text
        backup = copy.deepcopy(acc["report"])
        if new_value is None and level == "root":
            obj.pop(field, None)
        else:
            obj[field] = new_value
        errors = validate_report(acc["report"])
        if errors:
            acc["report"] = backup
            await message.answer("❌ Не сохранено:\n" + format_errors(errors) + "\n\nПопробуйте ещё раз:", reply_markup=CANCEL_KB)
            return
        store.save()
        await state.clear()
        await show_template_level(message, acc, si, bi)
        return

    await state.clear()
    await render(message, *main_view(store, tz))


@router.message()
async def admin_fallback(message: Message, store: Store, tz: ZoneInfo) -> None:
    """Любое другое сообщение админа в личке — просто показываем меню."""
    await render(message, *main_view(store, tz))
