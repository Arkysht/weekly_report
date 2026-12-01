"""Отправка отчётов в Telegram и еженедельное расписание."""

import asyncio
import datetime
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from aiogram import Bot

from storage import Store
from weekly_report import build_report

log = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4096

# Расписание проверяется раз в минуту. Если контейнер был выключен в момент рассылки,
# она догоняется при запуске, но только в пределах этого окна, чтобы свежий деплой
# в понедельник вечером не разослал отчёты неожиданно.
CATCH_UP_WINDOW = datetime.timedelta(hours=6)

WEEKDAYS_RU = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]

# Секреты, которые библиотека Meta кладёт в текст ошибок вместе с URL запроса.
_SECRET_PARAM_RE = re.compile(r"(access_token|appsecret_proof|client_secret|fb_exchange_token)=[^&\s'\"<>)]+", re.I)
_META_TOKEN_RE = re.compile(r"\bEAA[A-Za-z0-9]{20,}")


def redact(text: str) -> str:
    """Вырезает токены и подписи из текста (ошибки, логи)."""
    text = _SECRET_PARAM_RE.sub(r"\1=***", text)
    return _META_TOKEN_RE.sub("EAA***", text)


def safe_error(e: BaseException, limit: int = 700) -> str:
    """Текст ошибки, который безопасно показывать в Telegram: без токенов и не слишком длинный.
    Сетевые ошибки до Meta заменяются понятным сообщением."""
    text = redact(str(e))
    if "graph.facebook.com" in text and ("Max retries exceeded" in text or "NewConnectionError" in text):
        reason = re.search(r"\[Errno [^\]]+\][^\"')]*", text)
        return "нет соединения с graph.facebook.com" + (f" ({reason.group(0).strip()})" if reason else "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


# Не даёт запустить две рассылки одновременно (расписание + кнопка «разослать всем»).
_send_all_lock = asyncio.Lock()


def split_text(text: str, limit: int = TELEGRAM_LIMIT) -> List[str]:
    """Режет длинный текст на части по границам строк, чтобы уложиться в лимит Telegram."""
    parts: List[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            parts.append(current)
            current = line
        else:
            current = candidate
    if current or not parts:
        parts.append(current)
    return parts


async def send_text(bot: Bot, chat_id: int, text: str) -> None:
    for part in split_text(text):
        await bot.send_message(chat_id=chat_id, text=part, disable_web_page_preview=True)


def target_chat(acc: Dict[str, Any], default_chat: int) -> int:
    return acc.get("chat_id") or default_chat


async def make_report(acc: Dict[str, Any]) -> str:
    """Собирает отчёт в отдельном потоке: запросы к Meta блокирующие и не должны стопорить бота."""
    return await asyncio.to_thread(build_report, acc)


async def send_account_report(bot: Bot, acc: Dict[str, Any], default_chat: int) -> int:
    """Собирает и отправляет отчёт кабинета в его чат. Возвращает chat_id, куда ушло."""
    text = await make_report(acc)
    chat_id = target_chat(acc, default_chat)
    await send_text(bot, chat_id, text)
    return chat_id


async def send_all(bot: Bot, store: Store, default_chat: int) -> Tuple[int, List[str]]:
    """Рассылает отчёты по всем активным кабинетам. Ошибки уходят в основной чат,
    а не в чат клиента. Возвращает (сколько отправлено, список ошибок)."""
    if _send_all_lock.locked():
        raise RuntimeError("рассылка уже идёт")
    async with _send_all_lock:
        sent = 0
        errors: List[str] = []
        for acc in list(store.accounts):
            if acc.get("paused"):
                continue
            try:
                await send_account_report(bot, acc, default_chat)
                sent += 1
            except Exception as e:  # noqa: BLE001 — один кабинет не должен ронять рассылку
                log.exception("report failed for %s", acc.get("name"))
                msg = f"Ошибка при формировании отчёта для {acc.get('name')}: {safe_error(e)}"
                errors.append(msg)
                try:
                    await send_text(bot, default_chat, msg)
                except Exception:  # noqa: BLE001
                    log.exception("could not report error to default chat")
        return sent, errors


def _schedule_time(settings: Dict[str, Any]) -> datetime.time:
    hours, minutes = settings["schedule_time"].split(":")
    return datetime.time(int(hours), int(minutes))


def next_run(now: datetime.datetime, settings: Dict[str, Any]) -> datetime.datetime:
    """Ближайший момент рассылки по расписанию, начиная с now (now — aware datetime)."""
    weekday = int(settings["schedule_weekday"])
    t = _schedule_time(settings)
    days_ahead = (weekday - now.weekday()) % 7
    candidate = datetime.datetime.combine(now.date() + datetime.timedelta(days=days_ahead), t, tzinfo=now.tzinfo)
    if candidate <= now and settings.get("last_scheduled_run") == candidate.date().isoformat():
        candidate += datetime.timedelta(days=7)
    elif candidate < now - CATCH_UP_WINDOW:
        candidate += datetime.timedelta(days=7)
    return candidate


def due_run(now: datetime.datetime, settings: Dict[str, Any]) -> Optional[datetime.date]:
    """Если рассылку пора делать — возвращает её дату, иначе None."""
    weekday = int(settings["schedule_weekday"])
    if now.weekday() != weekday:
        return None
    scheduled = datetime.datetime.combine(now.date(), _schedule_time(settings), tzinfo=now.tzinfo)
    if not (scheduled <= now <= scheduled + CATCH_UP_WINDOW):
        return None
    if settings.get("last_scheduled_run") == now.date().isoformat():
        return None
    return now.date()


def mark_today_done_if_passed(store: Store, tz: ZoneInfo) -> bool:
    """Для самого первого запуска: если сегодня день рассылки и её время уже прошло,
    помечаем сегодняшнюю рассылку сделанной, чтобы свежий деплой ничего не разослал.
    Возвращает True, если пометили."""
    now = datetime.datetime.now(tz)
    if now.weekday() != int(store.settings["schedule_weekday"]):
        return False
    scheduled = datetime.datetime.combine(now.date(), _schedule_time(store.settings), tzinfo=tz)
    if now < scheduled:
        return False
    store.set_setting("last_scheduled_run", now.date().isoformat())
    return True


async def scheduler_loop(bot: Bot, store: Store, default_chat: int, tz: ZoneInfo) -> None:
    """Раз в минуту проверяет, не пора ли разослать отчёты."""
    log.info("scheduler started, next run: %s", next_run(datetime.datetime.now(tz), store.settings))
    while True:
        try:
            now = datetime.datetime.now(tz)
            run_date = due_run(now, store.settings)
            if run_date is not None and not _send_all_lock.locked():
                # Отмечаем заранее: если рассылка упадёт посередине, перезапуск не разошлёт всё повторно.
                store.set_setting("last_scheduled_run", run_date.isoformat())
                log.info("scheduled run for %s", run_date)
                sent, errors = await send_all(bot, store, default_chat)
                log.info("scheduled run done: sent=%s errors=%s", sent, len(errors))
        except Exception:  # noqa: BLE001 — расписание не должно умирать
            log.exception("scheduler tick failed")
        await asyncio.sleep(60)
