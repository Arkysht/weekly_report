"""Одноразовый перенос кабинетов из старого accounts_config.py в accounts.json.

    python migrate_accounts.py                       # accounts_config.py -> accounts.json
    python migrate_accounts.py путь/к/accounts_config.py out.json

Получившийся accounts.json загрузите в боте: 🗓 Расписание и рассылка → 📤 Загрузить кабинеты.
Ключи, которые бот не использует (например "services"), отбрасываются.
Скрипт не ходит ни в Meta, ни в Telegram.
"""

import importlib.util
import json
import sys

from storage import clean_account, validate_accounts


def main() -> int:
    src = sys.argv[1] if len(sys.argv) > 1 else "accounts_config.py"
    dst = sys.argv[2] if len(sys.argv) > 2 else "accounts.json"

    spec = importlib.util.spec_from_file_location("old_accounts_config", src)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    accounts = [clean_account(a) for a in module.ACCOUNTS]
    errors = validate_accounts(accounts)
    if errors:
        print("Ошибки, файл не записан:")
        for e in errors:
            print(" -", e)
        return 1

    with open(dst, "w", encoding="utf-8") as f:
        json.dump(accounts, f, ensure_ascii=False, indent=2)
    templated = sum(1 for a in accounts if a.get("report"))
    print(f"Готово: {dst} — кабинетов {len(accounts)}, с индивидуальным шаблоном {templated}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
