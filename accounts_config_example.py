# Скопируйте в accounts_config.py и заполните. accounts_config.py в git не попадает.

from typing import Any, Dict, List

ACCOUNTS: List[Dict[str, Any]] = [
    # Стандартный отчёт: кампании сами раскладываются по типам
    # (покупки / повідомлення / ліди) по цели кампании или ключевым словам в названии.
    {
        "name": "Example Shop",
        "fb_account_id": "act_0000000000000000",
    },
    # Стандартный отчёт, но результатом считается одно конкретное событие Meta.
    {
        "name": "Example Studio",
        "fb_account_id": "act_0000000000000001",
        "custom_requests_action_type": "onsite_conversion.messaging_conversation_started_7d",
    },
    # Индивидуальный отчёт: ключ "report" задаёт свой шаблон (все параметры — в README).
    {
        "name": "Example Salon",
        "fb_account_id": "act_0000000000000002",
        "report": {
            "greeting": "Відправляю короткий звіт за {period} ({account_name})\n",
            "total_spend_line": True,
            "sections": [
                {
                    "header": "📩 Повідомлення",
                    "blocks": [
                        {
                            "label": "Манікюр",
                            "keywords": ["mani", "манікюр"],  # фильтр кампаний по названию
                            "auto_count": None,
                            "manual_fields": ["Переписки", "Записи"],  # выводятся как "Поле: ____"
                        },
                        {
                            "label": "Ліди",
                            "keywords": ["lead", "ліди"],
                            "auto_count": "lead_priority",  # посчитать лиды автоматически
                            "manual_fields": None,
                        },
                    ],
                },
            ],
            "currency_override": "$",
        },
    },
    # ... добавьте остальные кабинеты по аналогии
]
