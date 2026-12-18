"""Single-owner private-chat interface."""

import logging
import re

from aiogram import BaseMiddleware, Dispatcher, Router
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    Update,
)
from imapclient.exceptions import IMAPClientError

from .content import ActionError, check_attachment
from .mail import MailAuthError
from .service import Service
from .ui import card_buttons, draft_buttons, text_chunks


class OwnerMiddleware(BaseMiddleware):
    def __init__(self, owner: int):
        self.owner = owner

    async def __call__(self, handler, event: Update, data):
        message = event.message
        callback = event.callback_query
        if callback is not None:
            user = callback.from_user
            chat = getattr(callback.message, "chat", None)
        elif message is not None:
            user, chat = message.from_user, message.chat
        else:
            return None
        if (
            user is None
            or chat is None
            or user.id != self.owner
            or chat.id != self.owner
            or chat.type != "private"
        ):
            return None
        return await handler(event, data)


def make_dispatcher(service: Service) -> Dispatcher:
    dp = Dispatcher()
    dp.update.outer_middleware(OwnerMiddleware(service.settings.user_chat_id))
    router = Router()

    def mail_buttons(job_id):
        return card_buttons(job_id, can_send=service.settings.can_send)

    async def say(text, markup=None, job_id=None):
        chunks = text_chunks(text)
        for i, chunk in enumerate(chunks):
            sent = await service.bot.send_message(
                chat_id=service.settings.user_chat_id,
                text=chunk,
                parse_mode=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_markup=markup if i == len(chunks) - 1 else None,
            )
            if job_id is not None:
                service.store.link_message(service.account, sent.message_id, job_id)

    async def show_draft(draft):
        prompts = {
            "to": "Введите адреса получателей через запятую.",
            "cc": "Введите адреса копии через запятую; «-» очищает копию.",
            "subject": "Введите тему письма одной строкой.",
            "body": "Введите текст письма или добавьте файл/фото.",
            "editing": "Проверьте черновик. Следующее текстовое сообщение заменит текст. "
            "Можно добавить файл/фото или изменить поля кнопками.",
        }
        await say(
            draft.preview() + "\n\n" + prompts[draft.phase], draft_buttons(draft.id, draft.revision)
        )

    def replied_job(message):
        if message.reply_to_message is None:
            raise ActionError(
                "Отправьте команду ответом на карточку письма или используйте её кнопки."
            )
        job = service.store.job_for_message(service.account, message.reply_to_message.message_id)
        if job is None:
            raise ActionError("Это сообщение не связано с доступным письмом. Используйте /recent.")
        return job["id"]

    async def show_text(job_id):
        mail = await service.content(job_id)
        text = mail.text().replace("\x00", "")
        if len(text) <= 5700:
            await say(text, mail_buttons(job_id), job_id)
        else:
            payload = text.encode("utf-8")
            check_attachment("message.txt", len(payload), service.settings.max_attachment_bytes)
            sent = await service.bot.send_document(
                chat_id=service.settings.user_chat_id,
                document=BufferedInputFile(payload, filename="message.txt"),
                caption="Полный текст письма: текст длинный, поэтому отправлен файлом.",
                reply_markup=mail_buttons(job_id),
            )
            service.store.link_message(service.account, sent.message_id, job_id)

    async def show_files(job_id, page=0):
        mail = await service.content(job_id)
        if not mail.attachments:
            await say("Вложений нет.", mail_buttons(job_id), job_id)
            return
        if page < 0 or page * 8 >= len(mail.attachments):
            raise ActionError("Страница вложений устарела.")
        buttons, labels = [], []
        for index in range(page * 8, min((page + 1) * 8, len(mail.attachments))):
            item = mail.attachments[index]
            labels.append(f"{index + 1}. {item.name} ({len(item.data)} байт)")
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"Получить {index + 1}: {item.name[:40]}",
                        callback_data=f"m:file:{job_id}:{index}",
                    )
                ]
            )
        navigation = []
        if page:
            navigation.append(
                InlineKeyboardButton(text="Назад", callback_data=f"m:files:{job_id}:{page - 1}")
            )
        if (page + 1) * 8 < len(mail.attachments):
            navigation.append(
                InlineKeyboardButton(text="Далее", callback_data=f"m:files:{job_id}:{page + 1}")
            )
        if navigation:
            buttons.append(navigation)
        await say(
            "Вложения:\n" + "\n".join(labels), InlineKeyboardMarkup(inline_keyboard=buttons), job_id
        )

    async def send_file(job_id, index):
        mail = await service.content(job_id)
        if not 0 <= index < len(mail.attachments):
            raise ActionError("Вложение не найдено.")
        item = mail.attachments[index]
        check_attachment(
            item.name, len(item.data), service.settings.max_attachment_bytes, outgoing=False
        )
        if not item.data:
            raise ActionError("Вложение пустое; Telegram не принимает пустые файлы.")
        sent = await service.bot.send_document(
            chat_id=service.settings.user_chat_id,
            document=BufferedInputFile(item.data, filename=item.name),
            reply_markup=mail_buttons(job_id),
        )
        service.store.link_message(service.account, sent.message_id, job_id)

    @dp.errors()
    async def on_error(event: ErrorEvent):
        logging.getLogger(__name__).warning(
            "Telegram command failed (%s)",
            type(event.exception).__name__,
        )
        if isinstance(event.exception, ActionError):
            text = str(event.exception)
        elif isinstance(event.exception, (OSError, IMAPClientError, MailAuthError)):
            text = (
                "Не удалось получить данные с почтового сервера. "
                "Проверьте /status и повторите позже."
            )
        else:
            text = (
                "Не удалось выполнить действие. Проверьте /status; "
                "техническая ошибка записана в журнал."
            )
        try:
            await say(text)
        except Exception:
            pass
        return True

    @router.message(Command("start", "help"))
    async def welcome(message: Message):
        text = (
            "RuPost: текст и вложения по кнопкам карточки.\n"
            "/recent — последние карточки\n"
            "/read, /files — команды ответом на карточку.\n"
        )
        if service.settings.can_send:
            text += (
                "/compose — новое письмо\n"
                "/preview — текущий черновик\n/cancel — отменить черновик\n"
                "Ответьте текстом на карточку, чтобы подготовить ответ.\n"
                "/reply, /forward — команды ответом на карточку.\n"
            )
        else:
            text += "Исходящая почта отключена.\n"
        await message.answer(
            text + "/status — состояние\n/pause — пауза уведомлений\n"
            "/resume — продолжить\n"
            "Во время паузы уведомления накапливаются и будут доставлены после /resume."
        )

    @router.message(Command("recent"))
    async def recent(message: Message):
        jobs = service.store.recent(service.account)
        if not jobs:
            await say("Сохранённых карточек пока нет. Дождитесь нового письма.")
        for job in jobs:
            await say(job["text"], mail_buttons(job["id"]), job["id"])

    @router.message(Command("compose"))
    async def compose(message: Message):
        await show_draft(await service.create_draft("new"))

    @router.message(Command("preview"))
    async def preview(message: Message):
        await show_draft(service.composer.get())

    @router.message(Command("cancel"))
    async def cancel(message: Message):
        service.composer.discard()
        await say("Черновик закрыт.")

    @router.message(Command("read", "files", "reply", "forward"))
    async def mail_command(message: Message):
        job_id = replied_job(message)
        action = message.text.split()[0].split("@")[0][1:]
        if action == "read":
            await show_text(job_id)
        elif action == "files":
            await show_files(job_id)
        else:
            await show_draft(await service.create_draft(action, job_id))

    @router.message(Command("status"))
    async def status(message: Message):
        await message.answer(service.status())

    @router.message(Command("pause", "stop"))
    async def pause(message: Message):
        changed = service.store.pause(service.account, True)
        await message.answer(
            "Уведомления приостановлены. Получение почты продолжается."
            if changed
            else "Дождитесь первого подключения к ящику."
        )

    @router.message(Command("resume"))
    async def resume(message: Message):
        changed = service.store.pause(service.account, False)
        await message.answer(
            "Уведомления возобновлены." if changed else "Дождитесь первого подключения к ящику."
        )

    @router.callback_query()
    async def callback_action(callback: CallbackQuery):
        data = callback.data or ""
        if not data.startswith(("m:", "d:")):
            await callback.answer("Эта кнопка больше не поддерживается.")
            return
        await callback.answer()
        parts = data.split(":")
        if parts[0] == "m":
            if len(parts) not in {3, 4} or not parts[2].isdigit() or len(parts[2]) > 18:
                raise ActionError("Некорректная ссылка на письмо.")
            action, job_id = parts[1], int(parts[2])
            if action == "read":
                await show_text(job_id)
            elif action == "files":
                if len(parts) == 4 and not parts[3].isdigit():
                    raise ActionError("Некорректная страница.")
                await show_files(job_id, int(parts[3]) if len(parts) == 4 else 0)
            elif action == "file" and len(parts) == 4 and parts[3].isdigit():
                await send_file(job_id, int(parts[3]))
            elif action in {"reply", "forward"}:
                await show_draft(await service.create_draft(action, job_id))
            else:
                raise ActionError("Действие не поддерживается.")
            return
        if len(parts) not in {3, 4} or not re.fullmatch(r"[0-9a-f]{12}", parts[2]):
            raise ActionError("Некорректная ссылка на черновик.")
        action, draft_id = parts[1], parts[2]
        if action == "send":
            if len(parts) != 4 or not re.fullmatch(r"[0-9]{1,9}", parts[3]):
                raise ActionError("Кнопка устарела. Используйте /preview.")
            refused, saved = await service.send_draft(draft_id, int(parts[3]))
            text = "Письмо принято SMTP-сервером. Это ещё не подтверждение доставки адресату."
            if refused:
                text += "\nSMTP отклонил отдельных адресатов: " + ", ".join(refused)
            if saved is False:
                text += (
                    "\nКопию в «Отправленные» сохранить не удалось. "
                    "Письмо повторно не отправлялось."
                )
            await say(text)
            return
        draft = service.composer.get(draft_id)
        if draft.sending:
            raise ActionError("Письмо уже отправляется.")
        if action == "cancel":
            service.composer.discard()
            await say("Черновик закрыт.")
        elif action == "clear":
            draft.files.clear()
            draft.include_source = False
            draft.revision += 1
            await show_draft(draft)
        elif action in {"to", "cc", "subject", "body"}:
            draft.revision += 1
            draft.phase, draft.wizard = action, False
            await show_draft(draft)
        else:
            raise ActionError("Действие не поддерживается.")

    @router.message()
    async def unknown_message(message: Message):
        if not service.settings.can_send:
            await say(
                "Для чтения писем и получения вложений используйте /recent или кнопки карточки."
            )
            return
        if message.document or message.photo:
            item = message.document or message.photo[-1]
            name = (
                message.document.file_name
                if message.document
                else f"photo-{message.message_id}.jpg"
            )
            draft = service.composer.add_file(
                item.file_id, name or "attachment.bin", item.file_size or 0
            )
            if message.caption:
                draft = service.composer.consume(message.caption)
            await show_draft(draft)
        elif message.text and not message.text.startswith("/"):
            try:
                service.composer.get()
            except ActionError:
                if message.reply_to_message is None:
                    await say("Используйте /compose или кнопку «Ответить» на карточке письма.")
                    return
                await service.create_draft("reply", replied_job(message))
            await show_draft(service.composer.consume(message.text))
        else:
            await say("Команды и работа с письмами: /help")

    dp.include_router(router)
    return dp
