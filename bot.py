"""Точка входа: Telegram-бот, который шлёт еженедельные отчёты по расписанию
и даёт администраторам управлять кабинетами и шаблонами (admin.py)."""

import asyncio
import logging
import os
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat

import config
from admin import setup_routers
from sender import mark_today_done_if_passed, redact, scheduler_loop
from storage import Store
from weekly_report import init_meta

log = logging.getLogger("weekly_report_bot")

ADMIN_IDS = [int(x) for x in getattr(config, "ADMIN_IDS", [])]
DEFAULT_CHAT = int(config.CHAT_ID)
TIMEZONE = ZoneInfo(getattr(config, "TIMEZONE", "Europe/Kyiv"))
DATA_DIR = os.environ.get("DATA_DIR") or getattr(config, "DATA_DIR", "data")
DATA_FILE = os.path.join(DATA_DIR, "bot_data.json")


class RedactingFormatter(logging.Formatter):
    """Убирает токены Meta из логов (в том числе из трейсбеков с URL запроса)."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


async def set_admin_commands(bot: Bot) -> None:
    """Подсказки команд в меню Telegram — только у админов в личке."""
    commands = [BotCommand(command="menu", description="Админка"), BotCommand(command="chatid", description="ID этого чата")]
    for admin_id in ADMIN_IDS:
        try:
            await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception:  # noqa: BLE001 — админ ещё не писал боту, это не страшно
            log.warning("could not set commands for admin %s (has the admin started the bot?)", admin_id)


async def main() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])

    store = Store(DATA_FILE)
    if not store.exists:
        store.save()
        log.warning("created empty %s — add accounts in the bot or upload accounts.json", DATA_FILE)
        # Первый запуск: не догонять сегодняшнюю рассылку, если её время уже прошло.
        if mark_today_done_if_passed(store, TIMEZONE):
            log.info("first start after today's scheduled time — today's run is skipped")
    log.info("loaded %s accounts from %s", len(store.accounts), DATA_FILE)
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty in config.py — nobody can use the admin menu")

    init_meta(config.FB_APP_ID, config.FB_APP_SECRET, config.FB_ACCESS_TOKEN)

    bot = Bot(token=config.TELEGRAM_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp["store"] = store
    dp["default_chat"] = DEFAULT_CHAT
    dp["tz"] = TIMEZONE
    for r in setup_routers(ADMIN_IDS):
        dp.include_router(r)

    scheduler = asyncio.create_task(scheduler_loop(bot, store, DEFAULT_CHAT, TIMEZONE))
    try:
        await set_admin_commands(bot)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        scheduler.cancel()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
