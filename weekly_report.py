"""Сборка еженедельных отчётов по рекламным кабинетам Meta Ads.

Модуль только собирает текст отчёта (build_report) и проверяет индивидуальные
шаблоны (validate_report). Отправкой, расписанием и админкой занимается bot.py.
Все функции, которые ходят в Meta API, синхронные: из асинхронного кода их
вызывают через asyncio.to_thread.
"""

import datetime
from typing import Dict, Any, List, Optional

from facebook_business.api import FacebookAdsApi
from facebook_business.adobjects.adaccount import AdAccount


def init_meta(app_id: str, app_secret: str, access_token: str) -> None:
    """Инициализирует SDK Meta Marketing API (один раз при старте)."""
    FacebookAdsApi.init(app_id, app_secret, access_token)


# ============================ КЛАССИФИКАЦИЯ КАМПАНИЙ ============================

PURCHASE_KEYWORDS = ["purchase"]
MESSAGE_KEYWORDS = ["direct", "директ", "смс", "sms", "пов"]
LEAD_KEYWORDS = ["lead", "лид", "leds", "квиз", "quiz"]

PURCHASE_OBJECTIVES = {"OUTCOME_SALES"}
MESSAGE_OBJECTIVES = {"OUTCOME_ENGAGEMENT"}
MESSAGE_OPTIMIZATION_GOALS = {"REPLIES", "CONVERSATIONS"}
LEAD_OBJECTIVES = {"OUTCOME_LEADS"}

PURCHASE_ACTION_TYPE = "purchase"
MESSAGE_ACTION_TYPE = "onsite_conversion.messaging_conversation_started_7d"
# Трафик используется только в шаблонах (автоподсчёт «Трафик»), стандартный отчёт его не выделяет.
TRAFFIC_OBJECTIVES = {"OUTCOME_TRAFFIC"}
TRAFFIC_KEYWORDS = ["traffic", "трафік", "трафик"]
# Автоподсчёт «Трафик»: бюджет кампаний на трафик + пустые строки про подписчиков,
# которые менеджер заполняет вручную (кликов Meta не считаем).
TRAFFIC_AUTO_COUNT = "traffic"
TRAFFIC_MANUAL_LINES = ["Кількість підписників", "Ціна за підписника"]
# Раньше кнопка «Трафик» сохраняла "link_click"; storage.py переводит такие блоки на "traffic".
LEGACY_TRAFFIC_AUTO_COUNT = "link_click"

LEAD_ACTION_TYPE_PRIORITY = [
    "lead",
    "onsite_conversion.lead_grouped",
    "offsite_conversion.fb_pixel_lead",
]


def classify_campaign(
    campaign_name: str,
    objective: Optional[str] = None,
    optimization_goal: Optional[str] = None,
) -> Optional[str]:
    """Определяет категорию кампании (purchase, message, leads) по объективу, цели или ключевым словам."""
    if objective in PURCHASE_OBJECTIVES:
        return "purchase"
    if objective in MESSAGE_OBJECTIVES and optimization_goal in MESSAGE_OPTIMIZATION_GOALS:
        return "message"
    if objective in LEAD_OBJECTIVES:
        return "leads"

    name_lower = (campaign_name or "").lower()
    if any(kw in name_lower for kw in PURCHASE_KEYWORDS):
        return "purchase"
    if any(kw in name_lower for kw in MESSAGE_KEYWORDS):
        return "message"
    if any(kw in name_lower for kw in LEAD_KEYWORDS):
        return "leads"
    return None


def get_action_value(actions: Optional[List[Dict[str, Any]]], action_type: str) -> float:
    """Извлекает количество целевых действий заданного типа из ответа Meta API."""
    if not actions:
        return 0.0
    for a in actions:
        if a.get("action_type") == action_type:
            return float(a.get("value", 0) or 0)
    return 0.0


def get_action_value_priority(actions: Optional[List[Dict[str, Any]]], priority_types: List[str]) -> float:
    """Извлекает количество действий с учетом приоритета названий типов событий."""
    if not actions:
        return 0.0
    for action_type in priority_types:
        for a in actions:
            if a.get("action_type") == action_type:
                return float(a.get("value", 0) or 0)
    return 0.0


def filter_rows_by_keywords(
    rows: List[Dict[str, Any]],
    keywords: Optional[List[str]],
    exclude_keywords: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Строки, где в campaign_name есть любое из keywords (без учёта регистра).
    keywords=None -> все строки. exclude_keywords -> дополнительно убирает строки с этими словами."""
    result = rows if keywords is None else [
        row for row in rows
        if any(kw.lower() in (row.get("campaign_name") or "").lower() for kw in keywords)
    ]
    if exclude_keywords:
        result = [
            row for row in result
            if not any(kw.lower() in (row.get("campaign_name") or "").lower() for kw in exclude_keywords)
        ]
    return result


# ============================ ДАТЫ ============================

def get_last_week_range() -> tuple[datetime.date, datetime.date]:
    """Возвращает диапазон дат предыдущей недели (с понедельника по воскресенье)."""
    today = datetime.date.today()
    this_monday = today - datetime.timedelta(days=today.weekday())
    last_monday = this_monday - datetime.timedelta(days=7)
    last_sunday = this_monday - datetime.timedelta(days=1)
    return last_monday, last_sunday


# ============================ ЗАПРОСЫ К META API ============================

def fetch_campaign_rows_range(fb_account_id: str, since: str, until: str) -> List[Dict[str, Any]]:
    """Получает метрики по кампаниям аккаунта Meta Ads за указанный период."""
    account = AdAccount(fb_account_id)
    fields = [
        "campaign_name", "objective", "optimization_goal",
        "spend", "impressions", "clicks", "reach", "actions",
    ]
    params = {
        "level": "campaign",
        "time_range": {"since": since, "until": until},
    }
    insights = account.get_insights(fields=fields, params=params)
    return [dict(row) for row in insights]


def get_account_currency(fb_account_id: str) -> str:
    """Запрашивает валюту рекламного аккаунта."""
    account = AdAccount(fb_account_id)
    data = account.api_get(fields=["currency"])
    return data.get("currency", "")


def get_account_balance(fb_account_id: str) -> Optional[float]:
    """Запрашивает текущую задолженность по аккаунту и конвертирует центы в основные единицы."""
    account = AdAccount(fb_account_id)
    data = account.api_get(fields=["balance"])
    raw = data.get("balance")
    if raw is None:
        return None
    return round(float(raw) / 100, 2)


def sum_spend_for_period(fb_account_id: str, start: datetime.date, end: datetime.date) -> float:
    """Рассчитывает суммарные затраты по аккаунту за произвольный период."""
    rows = fetch_campaign_rows_range(fb_account_id, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
    return round(sum(float(row.get("spend", 0) or 0) for row in rows), 2)


def sum_spend_from_rows(rows: List[Dict[str, Any]]) -> float:
    """Суммирует расходы по всем строкам полученной выгрузки."""
    return round(sum(float(row.get("spend", 0) or 0) for row in rows), 2)


# ============================ АГРЕГАЦИЯ ПО ТИПАМ (стандартный сценарий) ============================

def aggregate_by_category(
    rows: List[Dict[str, Any]],
    custom_requests_action_type: Optional[str] = None,
) -> Dict[str, Dict[str, float]]:
    """Группирует расходы и целевые действия по категориям кампаний."""
    if custom_requests_action_type:
        categories = {"custom": {"spend": 0.0, "count": 0.0}}
        for row in rows:
            spend = float(row.get("spend", 0) or 0)
            actions = row.get("actions")
            categories["custom"]["spend"] += spend
            categories["custom"]["count"] += get_action_value(actions, custom_requests_action_type)
        return categories

    categories = {
        "purchase": {"spend": 0.0, "count": 0.0},
        "message": {"spend": 0.0, "count": 0.0},
        "leads": {"spend": 0.0, "count": 0.0},
    }
    for row in rows:
        campaign_name = row.get("campaign_name", "")
        objective = row.get("objective")
        optimization_goal = row.get("optimization_goal")
        spend = float(row.get("spend", 0) or 0)
        actions = row.get("actions")

        category = classify_campaign(campaign_name, objective, optimization_goal)
        if category not in categories:
            continue

        categories[category]["spend"] += spend
        if category == "purchase":
            categories[category]["count"] += get_action_value(actions, PURCHASE_ACTION_TYPE)
        elif category == "message":
            categories[category]["count"] += get_action_value(actions, MESSAGE_ACTION_TYPE)
        elif category == "leads":
            categories[category]["count"] += get_action_value_priority(actions, LEAD_ACTION_TYPE_PRIORITY)

    return categories


# ============================ РАСШИРЕННЫЕ ОТЧЁТЫ (индивидуальные кабинеты) ============================

# Индивидуальный шаблон отчёта хранится у кабинета ключом "report" (data/bot_data.json,
# редактируется через админку бота). Кабинеты без "report" получают стандартный отчёт.


# Автоподсчёт известного типа -> категория кампаний (см. classify_campaign).
AUTO_COUNT_CATEGORY = {
    "lead_priority": "leads",
    PURCHASE_ACTION_TYPE: "purchase",
    MESSAGE_ACTION_TYPE: "message",
    TRAFFIC_AUTO_COUNT: "traffic",
}

AUTO_COUNT_LABELS = {
    "lead_priority": ("Кількість лідів", "Ціна ліда"),
    PURCHASE_ACTION_TYPE: ("Кількість покупок", "Ціна за результат"),
    MESSAGE_ACTION_TYPE: ("Кількість повідомлень", "Ціна за результат"),
}


def is_traffic_campaign(row: Dict[str, Any]) -> bool:
    """Кампания на трафик: цель OUTCOME_TRAFFIC или «трафик» в названии."""
    if row.get("objective") in TRAFFIC_OBJECTIVES:
        return True
    name = (row.get("campaign_name") or "").lower()
    return any(kw in name for kw in TRAFFIC_KEYWORDS)


def campaign_category(row: Dict[str, Any], category: str) -> bool:
    """Относится ли кампания к категории автоподсчёта блока."""
    if category == "traffic":
        return is_traffic_campaign(row)
    return classify_campaign(row.get("campaign_name", ""), row.get("objective"), row.get("optimization_goal")) == category


# Значения поля блока "campaign_type" (какие кампании брать в блок).
# Нет поля / "auto" — по автоподсчёту (см. select_block_rows), "all" — все кампании.
CAMPAIGN_TYPES = ("auto", "all", "leads", "purchase", "message", "traffic")


def block_category(block: Dict[str, Any]) -> Optional[str]:
    """Категория кампаний, по которой фильтруется блок, или None — без фильтра по типу.
    "auto": если ключевые слова не заданы, но включён автоподсчёт лидов/покупок/сообщений/
    трафика, берутся только кампании этого типа — иначе в блок попадал бы бюджет всего
    кабинета и цена за результат получалась бы завышенной."""
    campaign_type = block.get("campaign_type") or "auto"
    if campaign_type == "all":
        return None
    if campaign_type != "auto":
        return campaign_type
    if block.get("keywords") is None:
        return AUTO_COUNT_CATEGORY.get(block.get("auto_count"))
    return None


def select_block_rows(rows: List[Dict[str, Any]], block: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Кампании, которые попадают в блок шаблона: по ключевым словам и/или по типу кампании."""
    result = filter_rows_by_keywords(rows, block.get("keywords"), block.get("exclude_keywords"))
    category = block_category(block)
    if category:
        result = [r for r in result if campaign_category(r, category)]
    return result


def build_report_from_config(
    acc: Dict[str, Any],
    cfg: Dict[str, Any],
    week_rows: List[Dict[str, Any]],
    week_start: datetime.date,
    week_end: datetime.date,
    month_spend: float,
    current_debt: Optional[float],
) -> str:
    """Собирает текст отчёта по декларативному конфигу кабинета (ключ "report" у кабинета)."""
    currency = cfg.get("currency_override") or get_account_currency(acc["fb_account_id"])
    period = f"{week_start.strftime('%d.%m')}-{week_end.strftime('%d.%m')}"
    month_name = week_end.strftime("%B")
    spend_label = cfg.get("spend_label", "Потрачено")

    lines = [cfg["greeting"].format(period=period, account_name=acc["name"]), ""]

    if cfg.get("total_spend_line"):
        total_spend = sum_spend_from_rows(week_rows)
        lines.append(f"Всього потрачено бюджету за тиждень - {total_spend:,.2f} {currency}")
        lines.append("")

    for section in cfg["sections"]:
        # Условный пропуск: если у секции заданы keywords и по ним ничего не нашлось — секция не выводится вовсе.
        if section.get("keywords") is not None:
            section_rows = filter_rows_by_keywords(week_rows, section["keywords"])
            if not section_rows:
                continue

        if section.get("header"):  # заголовок необязателен: без него блоки идут сразу
            lines.append(section["header"])
        for block in section["blocks"]:
            rows = select_block_rows(week_rows, block)
            spend = sum_spend_from_rows(rows)

            if block.get("label"):
                lines.append(block["label"])
            lines.append(f"{spend_label}: {spend:,.2f} {currency}")

            if block.get("show_only") == ["spend"]:
                lines.append("")
                continue

            auto_count = block.get("auto_count")
            if auto_count == "lead_priority":
                count = sum(get_action_value_priority(r.get("actions"), LEAD_ACTION_TYPE_PRIORITY) for r in rows)
                price = spend / count if count else 0
                lines.append(f"Кількість лідів: {int(count)}")
                lines.append(f"Ціна ліда: {price:,.2f} {currency}")
            elif auto_count == TRAFFIC_AUTO_COUNT:
                for field_name in TRAFFIC_MANUAL_LINES:
                    lines.append(f"{field_name}: ____")
            elif auto_count:
                count = sum(get_action_value(r.get("actions"), auto_count) for r in rows)
                price = spend / count if count else 0
                count_label, price_label = AUTO_COUNT_LABELS.get(auto_count, ("Кількість", "Ціна за результат"))
                lines.append(f"{count_label}: {int(count)}")
                lines.append(f"{price_label}: {price:,.2f} {currency}")

            for field_name in (block.get("manual_fields") or []):
                lines.append(f"{field_name}: ____")
            if block.get("manual_note"):
                lines.append("____")  # свободная строка под ручной комментарий

            lines.append("")

    month_line = cfg.get(
        "month_line_template", "Витрачено на рекламу у {month_name} - {amount:,.2f} {currency}"
    )
    lines.append(month_line.format(month_name=month_name, amount=month_spend, currency=currency, account_name=acc["name"]))

    if current_debt is not None:
        debt_line = cfg.get("debt_line_template") or "Баланс до оплати - {amount:,.2f} {currency}"
        lines.append(debt_line.format(amount=current_debt, currency=currency, account_name=acc["name"]))

    return "\n".join(lines)


# ============================ СБОРКА ТЕКСТА ОТЧЁТА (стандартный сценарий) ============================

def format_category_block(name_ua: str, spend: float, count: float, currency: str) -> str:
    """Форматирует текстовый блок результатов для отдельной категории."""
    if count <= 0:
        return ""
    cost_per_result = spend / count if count else 0
    return (
        f"Використаний бюджет: {spend:,.2f} {currency}\n"
        f"Кількість {name_ua}: {int(count)}\n"
        f"Ціна за результат: {cost_per_result:,.2f} {currency}\n"
    )


def build_report_text(
    account_name: str,
    week_start: datetime.date,
    week_end: datetime.date,
    week_total_spend: float,
    week_categories: Dict[str, Dict[str, float]],
    month_spend: float,
    currency: str,
    current_debt: Optional[float] = None,
) -> str:
    """Формирует итоговый текст отчета для Telegram."""
    period_str = f"{week_start.strftime('%d.%m')}-{week_end.strftime('%d.%m')}"
    month_name = week_end.strftime("%B")

    lines = [f"Надсилаю короткий звіт за {period_str} ({account_name})\n"]
    lines.append(f"Використаний бюджет за тиждень: {week_total_spend:,.2f} {currency}\n")

    labels = {"purchase": "покупок", "message": "повідомлень", "leads": "лідів", "custom": "результатів"}
    for cat, label in labels.items():
        if cat not in week_categories:
            continue
        block = format_category_block(label, week_categories[cat]["spend"], week_categories[cat]["count"], currency)
        if block:
            lines.append(f"📉 Конверсія/трафік ({label})")
            lines.append(block)

    lines.append(f"Витрачений бюджет за весь період ({month_name}) - {month_spend:,.2f} {currency}")
    if current_debt is not None:
        lines.append(f"Поточна заборгованість: {current_debt:,.2f} {currency}.")

    return "\n".join(lines)


# ============================ СБОРКА ОТЧЁТА ПО КАБИНЕТУ ============================

def build_report(acc: Dict[str, Any]) -> str:
    """Запрашивает метрики кабинета в Meta API и собирает текст отчёта за прошлую неделю.
    Если у кабинета есть ключ "report" — используется его индивидуальный шаблон,
    иначе — стандартный (build_report_text). Синхронная: ходит в сеть."""
    fb_account_id = acc["fb_account_id"]
    week_start, week_end = get_last_week_range()
    month_start = week_end.replace(day=1)

    week_rows = fetch_campaign_rows_range(
        fb_account_id, week_start.strftime("%Y-%m-%d"), week_end.strftime("%Y-%m-%d")
    )
    month_spend = sum_spend_for_period(fb_account_id, month_start, week_end)
    current_debt = get_account_balance(fb_account_id)

    report_cfg = acc.get("report")
    if report_cfg:
        return build_report_from_config(
            acc, report_cfg, week_rows,
            week_start, week_end, month_spend, current_debt,
        )

    currency = get_account_currency(fb_account_id)
    week_total_spend = sum_spend_from_rows(week_rows)
    custom_type = acc.get("custom_requests_action_type")
    week_categories = aggregate_by_category(week_rows, custom_type)
    return build_report_text(
        acc["name"], week_start, week_end, week_total_spend, week_categories,
        month_spend, currency, current_debt,
    )


# ============================ ПРОВЕРКА ШАБЛОНА ============================

_REPORT_TEXT_KEYS = ("greeting", "spend_label", "month_line_template", "debt_line_template", "currency_override")
_BLOCK_LIST_KEYS = ("keywords", "exclude_keywords", "manual_fields")


def _is_str_list_or_none(value: Any) -> bool:
    return value is None or (isinstance(value, list) and all(isinstance(x, str) for x in value))


def validate_report(cfg: Any) -> List[str]:
    """Проверяет индивидуальный шаблон отчёта. Возвращает список ошибок (пустой — всё в порядке).
    Проверяются структура и подстановки в строках, чтобы ошибка всплыла при сохранении,
    а не в понедельник во время рассылки."""
    errors: List[str] = []
    if not isinstance(cfg, dict):
        return ["шаблон должен быть объектом JSON ({...})"]

    for key in _REPORT_TEXT_KEYS:
        if key in cfg and cfg[key] is not None and not isinstance(cfg[key], str):
            errors.append(f"{key}: должна быть строка")
    if not isinstance(cfg.get("greeting"), str) or not cfg.get("greeting"):
        errors.append("greeting: обязательная строка приветствия")

    samples = {
        "greeting": {"period": "01.01-07.01", "account_name": "X"},
        "month_line_template": {"month_name": "January", "amount": 1.0, "currency": "$", "account_name": "X"},
        "debt_line_template": {"amount": 1.0, "currency": "$", "account_name": "X"},
    }
    for key, kwargs in samples.items():
        if isinstance(cfg.get(key), str):
            try:
                cfg[key].format(**kwargs)
            except (KeyError, IndexError, ValueError) as e:
                allowed = ", ".join("{" + k + "}" for k in kwargs)
                errors.append(f"{key}: ошибка подстановки ({e}); доступно: {allowed}")

    sections = cfg.get("sections")
    if not isinstance(sections, list) or not sections:
        errors.append("sections: нужен непустой список секций")
        return errors
    for si, section in enumerate(sections, 1):
        where = f"секция {si}"
        if not isinstance(section, dict):
            errors.append(f"{where}: должна быть объектом")
            continue
        if section.get("header") is not None and not isinstance(section.get("header"), str):
            errors.append(f"{where}: header должен быть строкой или null")
        if not _is_str_list_or_none(section.get("keywords")):
            errors.append(f"{where}: keywords — список строк или null")
        blocks = section.get("blocks")
        if not isinstance(blocks, list) or not blocks:
            errors.append(f"{where}: нужен непустой список blocks")
            continue
        for bi, block in enumerate(blocks, 1):
            bwhere = f"{where}, блок {bi}"
            if not isinstance(block, dict):
                errors.append(f"{bwhere}: должен быть объектом")
                continue
            if block.get("label") is not None and not isinstance(block.get("label"), str):
                errors.append(f"{bwhere}: label — строка или null")
            for key in _BLOCK_LIST_KEYS:
                if not _is_str_list_or_none(block.get(key)):
                    errors.append(f"{bwhere}: {key} — список строк или null")
            if block.get("auto_count") is not None and not isinstance(block.get("auto_count"), str):
                errors.append(f"{bwhere}: auto_count — строка или null")
            if block.get("campaign_type") is not None and block.get("campaign_type") not in CAMPAIGN_TYPES:
                errors.append(f"{bwhere}: campaign_type — одно из {', '.join(CAMPAIGN_TYPES)}")
    return errors
