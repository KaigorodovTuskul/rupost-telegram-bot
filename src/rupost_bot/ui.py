"""Small Telegram keyboard helpers with opaque, account-scoped references."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def card_buttons(job_id: int, *, can_send: bool = False):
    rows = [
        [
            InlineKeyboardButton(text="Текст", callback_data=f"m:read:{job_id}"),
            InlineKeyboardButton(text="Вложения", callback_data=f"m:files:{job_id}"),
        ],
    ]
    if can_send:
        rows.append(
            [
                InlineKeyboardButton(text="Ответить", callback_data=f"m:reply:{job_id}"),
                InlineKeyboardButton(text="Переслать", callback_data=f"m:forward:{job_id}"),
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def draft_buttons(draft_id: str, revision: int):
    def button(label, action):
        data = f"d:{action}:{draft_id}"
        if action == "send":
            data += f":{revision}"
        return InlineKeyboardButton(text=label, callback_data=data)

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [button("Кому", "to"), button("Копия Cc", "cc"), button("Тема", "subject")],
            [button("Текст", "body"), button("Убрать вложения", "clear")],
            [button("Отправить", "send"), button("Отмена", "cancel")],
        ]
    )


def text_chunks(text: str, limit: int = 1900):
    # <=3800 UTF-16 units even for text consisting entirely of emoji.
    return [text[i : i + limit] for i in range(0, len(text), limit)] or ["(Нет текста)"]
