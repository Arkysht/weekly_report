"""Хранилище кабинетов и настроек бота в JSON-файле (data/bot_data.json).

Файл лежит на volume, поэтому изменения из админки переживают пересоздание
контейнера. Запись атомарная: сначала во временный файл, потом os.replace,
чтобы при сбое посреди записи не остался битый JSON.
"""

import copy
import json
import os
import re
import tempfile
from typing import Any, Dict, List, Optional

# Ключи кабинета, которые понимает бот. Всё остальное при импорте отбрасывается.
ACCOUNT_KEYS = ("name", "fb_account_id", "custom_requests_action_type", "report", "chat_id", "paused")

DEFAULT_SETTINGS: Dict[str, Any] = {
    "schedule_weekday": 0,  # 0 = понедельник
    "schedule_time": "10:00",
    "last_scheduled_run": None,  # дата (ISO) последней рассылки по расписанию
}

ACCOUNT_ID_RE = re.compile(r"^act_\d{5,}$")


def normalize_account_id(raw: str) -> Optional[str]:
    """Приводит ID кабинета к виду act_<цифры>. Принимает и просто цифры. None — если не похоже на ID."""
    value = (raw or "").strip()
    if value.isdigit():
        value = "act_" + value
    return value if ACCOUNT_ID_RE.match(value) else None


def clean_account(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Оставляет у кабинета только известные боту ключи."""
    return {k: copy.deepcopy(raw[k]) for k in ACCOUNT_KEYS if k in raw}


def migrate_account(acc: Dict[str, Any]) -> bool:
    """Обновляет старые форматы шаблона. Возвращает True, если что-то поменялось.
    Блоки с автоподсчётом "link_click" (старая кнопка «Трафик») -> "traffic"."""
    from weekly_report import LEGACY_TRAFFIC_AUTO_COUNT, TRAFFIC_AUTO_COUNT

    changed = False
    report = acc.get("report")
    if isinstance(report, dict):
        for section in report.get("sections") or []:
            for block in (section.get("blocks") or []) if isinstance(section, dict) else []:
                if isinstance(block, dict) and block.get("auto_count") == LEGACY_TRAFFIC_AUTO_COUNT:
                    block["auto_count"] = TRAFFIC_AUTO_COUNT
                    changed = True
    return changed


def validate_accounts(accounts: Any) -> List[str]:
    """Проверяет список кабинетов (для импорта). Пустой список ошибок — всё в порядке."""
    from weekly_report import validate_report

    if not isinstance(accounts, list):
        return ["ожидается список кабинетов ([...])"]
    errors: List[str] = []
    seen = set()
    for i, acc in enumerate(accounts, 1):
        if not isinstance(acc, dict):
            errors.append(f"кабинет {i}: должен быть объектом")
            continue
        name = acc.get("name")
        where = f"кабинет {i} ({name})" if name else f"кабинет {i}"
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{where}: нет name")
        acc_id = acc.get("fb_account_id")
        if not isinstance(acc_id, str) or not normalize_account_id(acc_id):
            errors.append(f"{where}: fb_account_id должен быть вида act_1234567890")
        elif acc_id in seen:
            errors.append(f"{where}: {acc_id} встречается дважды")
        else:
            seen.add(acc_id)
        if acc.get("chat_id") is not None and not isinstance(acc.get("chat_id"), int):
            errors.append(f"{where}: chat_id должен быть числом")
        if acc.get("report") is not None:
            errors.extend(f"{where}: {e}" for e in validate_report(acc["report"]))
    return errors


class Store:
    """Кабинеты и настройки в памяти + сохранение в JSON после каждого изменения."""

    def __init__(self, path: str):
        self.path = path
        self.accounts: List[Dict[str, Any]] = []
        self.settings: Dict[str, Any] = dict(DEFAULT_SETTINGS)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.accounts = [clean_account(a) for a in data.get("accounts", [])]
            self.settings.update(data.get("settings", {}))
            migrated = [migrate_account(a) for a in self.accounts]
            if any(migrated):
                self.save()

    @property
    def exists(self) -> bool:
        return os.path.exists(self.path)

    def save(self) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        data = {"settings": self.settings, "accounts": self.accounts}
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".bot_data.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

    # ---------- кабинеты ----------

    def get(self, fb_account_id: str) -> Optional[Dict[str, Any]]:
        return next((a for a in self.accounts if a["fb_account_id"] == fb_account_id), None)

    def add(self, name: str, fb_account_id: str) -> Dict[str, Any]:
        if self.get(fb_account_id):
            raise ValueError(f"кабинет {fb_account_id} уже есть")
        acc = {"name": name, "fb_account_id": fb_account_id}
        self.accounts.append(acc)
        self.save()
        return acc

    def delete(self, fb_account_id: str) -> None:
        self.accounts = [a for a in self.accounts if a["fb_account_id"] != fb_account_id]
        self.save()

    def set_field(self, fb_account_id: str, key: str, value: Any) -> None:
        """Ставит поле кабинета; value=None удаляет поле."""
        acc = self.get(fb_account_id)
        if acc is None:
            raise KeyError(fb_account_id)
        if value is None:
            acc.pop(key, None)
        else:
            acc[key] = value
        self.save()

    def replace_all(self, accounts: List[Dict[str, Any]]) -> None:
        self.accounts = [clean_account(a) for a in accounts]
        for acc in self.accounts:
            migrate_account(acc)
        self.save()

    def export_accounts(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(self.accounts)

    # ---------- настройки ----------

    def set_setting(self, key: str, value: Any) -> None:
        self.settings[key] = value
        self.save()
