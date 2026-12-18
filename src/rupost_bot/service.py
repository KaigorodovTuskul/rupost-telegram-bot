"""Coordinate IMAP discovery and a durable Telegram outbox."""

import asyncio
import logging
import mimetypes
import random
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import LinkPreviewOptions
from imapclient.exceptions import IMAPClientError

from .compose import Composer
from .config import Settings
from .content import ActionError, Attachment, LimitedBuffer, check_attachment
from .diagnostics import error_details
from .mail import MailAuthError, MailReader
from .smtp import SMTPTransport, SubmissionUnknown, build_message
from .storage import Store
from .ui import card_buttons

log = logging.getLogger(__name__)


def retry_delay(attempt: int) -> float:
    return min(5 * 2 ** min(attempt, 6), 300) + random.uniform(0, 1)


class DeliveryConfigurationError(Exception):
    """Token, destination, or request rejected; requires owner intervention."""


class Service:
    def __init__(self, settings: Settings, store: Store, bot, reader=None):
        self.settings, self.store, self.bot = settings, store, bot
        self.reader = reader if reader is not None else MailReader(settings)
        self.account = settings.account_key
        self.imap_state = "подключение"
        self.delivery_state = "ожидание"
        self.updates_state = "подключение"
        self.telegram_fatal = False
        self.last_sync: datetime | None = None
        self.last_imap_error: tuple[datetime, str] | None = None
        self.imap_failures = 0
        self.imap_recoveries = 0
        self.recovery_pending = False
        self.connected_at: float | None = None
        self.epoch_reset = False
        self.stopped = asyncio.Event()
        self.thread_stop = threading.Event()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rupost-imap")
        self.composer = Composer(settings.max_attachment_bytes)
        self.smtp = SMTPTransport(settings)
        self.store.recover_sends(self.account)

    def fail_telegram(self) -> None:
        self.telegram_fatal = True
        self.updates_state = "доступ отклонён; требуется перезапуск"
        self.stopped.set()
        self.thread_stop.set()

    async def mail_call(self, method, *args):
        return await asyncio.get_running_loop().run_in_executor(self.executor, method, *args)

    async def interactive_mail(self, method, *args):
        wake = getattr(self.reader, "wake", None)
        if wake is not None:
            wake.set()
        return await self.mail_call(method, *args)

    async def content(self, job_id: int):
        job = self.store.mail_job(self.account, job_id)
        if job is None:
            raise ActionError("Карточка устарела или больше не доступна.")
        return await self.interactive_mail(self.reader.read_message, job["epoch"], job["uid"])

    def require_smtp(self):
        if not self.settings.outgoing_enabled:
            raise ActionError(
                "Исходящая почта отключена. Доступны уведомления, чтение и получение вложений."
            )
        if not self.settings.smtp_server:
            raise ActionError(
                "Для отправки задайте SMTP_SERVER и параметры SMTP "
                "в приватной конфигурации и перезапустите бот."
            )

    async def create_draft(self, kind: str, job_id: int | None = None):
        self.require_smtp()
        if self.composer.active is not None:
            try:
                self.composer.get()
            except ActionError:
                pass
            else:
                raise ActionError("Уже есть черновик. Используйте /preview или /cancel.")
        source = await self.content(job_id) if job_id is not None else None
        if source is not None and kind == "reply":
            source = replace(source, body="", attachments=[])
        return self.composer.create(kind, source)

    async def send_draft(self, draft_id: str, revision: int | None = None):
        self.require_smtp()
        attempt = self.store.send_state(self.account, draft_id)
        if attempt and attempt["state"] not in {"failed"}:
            messages = {
                "sent": "Это письмо уже принято SMTP-сервером.",
                "sending": "Это письмо уже отправляется.",
                "unknown": "Результат прошлой отправки неизвестен. "
                "Проверьте доставку у получателя перед новой отправкой.",
            }
            raise ActionError(messages.get(attempt["state"], "Отправка уже обработана."))
        draft = self.composer.get(draft_id)
        if revision is not None and draft.revision != revision:
            raise ActionError("Черновик изменился. Используйте кнопку в последнем предпросмотре.")
        if draft.sending:
            raise ActionError("Письмо уже отправляется.")
        if draft.phase != "editing":
            raise ActionError("Сначала завершите редактирование и проверьте черновик.")
        draft.sending = True
        if not self.store.claim_send(self.account, draft_id):
            draft.sending = False
            raise ActionError("Отправка уже обработана.")
        smtp_started = False
        try:
            files = list(draft.original_files())
            for upload in draft.files:
                check_attachment(upload.name, upload.size, self.settings.max_attachment_bytes)
                with LimitedBuffer(self.settings.max_attachment_bytes) as buffer:
                    await self.bot.download(upload.file_id, destination=buffer)
                    payload = buffer.getvalue()
                if upload.size and len(payload) != upload.size:
                    raise ActionError("Вложение загрузилось не полностью. Письмо не отправлялось.")
                files.append(
                    Attachment(
                        upload.name,
                        mimetypes.guess_type(upload.name)[0] or "application/octet-stream",
                        payload,
                    )
                )
                if sum(len(f.data) for f in files) > self.settings.max_attachment_bytes:
                    raise ActionError("Суммарный размер вложений превышает лимит.")
            msg, raw, recipients = build_message(self.settings, draft, files)
            smtp_started = True
            refused = await asyncio.to_thread(self.smtp.send, str(msg["From"]), recipients, raw)
        except SubmissionUnknown:
            self.store.finish_send(self.account, draft_id, "unknown")
            self.composer.active = None
            log.warning("SMTP submission result is unknown; automatic resend disabled")
            raise
        except asyncio.CancelledError:
            self.store.finish_send(self.account, draft_id, "unknown" if smtp_started else "failed")
            raise
        except ActionError:
            self.store.finish_send(self.account, draft_id, "failed")
            draft.sending = False
            raise
        except Exception as error:
            state = "unknown" if smtp_started else "failed"
            self.store.finish_send(self.account, draft_id, state)
            draft.sending = False
            log.warning("Outgoing operation failed (%s); result=%s", type(error).__name__, state)
            if smtp_started:
                self.composer.active = None
                raise SubmissionUnknown() from None
            raise ActionError("Не удалось загрузить вложения. Письмо не отправлялось.") from None
        self.store.finish_send(self.account, draft_id, "sent", str(msg["Message-ID"]))
        self.composer.active = None
        log.info("SMTP accepted outgoing message")
        saved = None
        if self.settings.smtp_sent_folder:
            try:
                await self.interactive_mail(self.reader.save_sent, raw)
                saved = True
            except Exception:
                saved = False
                log.warning("SMTP accepted message, but saving the Sent copy failed")
        return refused, saved

    async def synchronize(self) -> bool:
        epoch, baseline = await self.mail_call(self.reader.snapshot)
        result = self.store.ensure_epoch(self.account, epoch, baseline)
        if result == "reset":
            self.epoch_reset = True
            log.warning("IMAP UIDVALIDITY changed; new baseline recorded")
        state = self.store.state(self.account)
        cursor, messages, more = await self.mail_call(self.reader.fetch_since, state["cursor"])
        self.store.enqueue(self.account, epoch, cursor, messages)
        self.last_sync = datetime.now(UTC)
        self.imap_state = "IDLE" if self.reader.can_idle else "периодическая проверка"
        if self.recovery_pending:
            self.imap_recoveries += 1
            self.recovery_pending = False
            log.info(
                "IMAP connection restored; mailbox synchronized (mode=%s)",
                "IDLE" if self.reader.can_idle else "polling",
            )
        return more

    async def wait_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stopped.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def alert_auth(self) -> None:
        try:
            await self.bot.send_message(
                chat_id=self.settings.user_chat_id,
                text="RuPost отклонил вход. Обновите credentials вне Telegram и перезапустите бот.",
            )
        except Exception:
            # The transport may be broken too. Status and safe local logs remain available.
            log.warning("Could not deliver IMAP authentication alert")

    async def watch(self) -> None:
        attempt = 0
        while not self.stopped.is_set():
            try:
                self.connected_at = None
                await self.mail_call(self.reader.connect)
                self.connected_at = time.monotonic()
                log.info("IMAP connected (mode=%s)", "IDLE" if self.reader.can_idle else "polling")
                while not self.stopped.is_set():
                    more = await self.synchronize()
                    attempt = 0
                    if not more:
                        await self.mail_call(self.reader.wait, self.thread_stop)
            except MailAuthError:
                self.imap_state = "нужны новые credentials; требуется перезапуск"
                log.error("IMAP authentication rejected; automatic login retries stopped")
                await self.alert_auth()
                await self.stopped.wait()
            except (OSError, IMAPClientError, ValueError, KeyError) as error:
                self.imap_failures += 1
                self.recovery_pending = True
                self.last_imap_error = (datetime.now(UTC), type(error).__name__)
                if isinstance(error, ssl.SSLCertVerificationError):
                    self.imap_state = "ошибка TLS; проверьте сертификат и IMAP_CA_FILE"
                else:
                    self.imap_state = "соединение недоступно; повторное подключение"
                delay = retry_delay(attempt)
                age = (
                    f"{time.monotonic() - self.connected_at:.1f}s"
                    if self.connected_at is not None
                    else "not_connected"
                )
                log.warning(
                    "IMAP operation failed (%s); phase=%s connection_age=%s retry_in=%.1fs %s",
                    type(error).__name__,
                    getattr(self.reader, "operation", "unknown"),
                    age,
                    delay,
                    error_details(error),
                )
                await self.mail_call(self.reader.close)
                await self.wait_stop(delay)
                attempt += 1

    async def send_once(self) -> bool:
        if self.store.paused(self.account):
            self.delivery_state = "пауза"
            return False
        job = self.store.ready(self.account, time.time())
        if job is None:
            self.delivery_state = "ожидание"
            return False
        try:
            sent = await self.bot.send_message(
                chat_id=self.settings.user_chat_id,
                text=job["text"],
                parse_mode=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_markup=card_buttons(job["id"], can_send=self.settings.can_send),
            )
        except TelegramRetryAfter as error:
            self.store.retry(job["id"], time.time() + max(1, error.retry_after))
            self.delivery_state = "ограничение Telegram; повтор запланирован"
            # Rate limits apply to the chat, not just to this outbox job.
            await self.wait_stop(max(1, error.retry_after))
            return False
        except (TelegramUnauthorizedError, TelegramForbiddenError, TelegramBadRequest):
            self.delivery_state = "проверьте токен и доступ к личному чату"
            raise DeliveryConfigurationError() from None
        except (TelegramNetworkError, TelegramServerError, OSError, TimeoutError):
            self.store.retry(job["id"], time.time() + retry_delay(job["attempts"]))
            self.delivery_state = "сеть недоступна; повтор запланирован"
            log.warning("Telegram delivery failed; job remains pending")
            return False
        self.store.delivered(job["id"], sent.message_id)
        self.store.prune(self.account)
        self.delivery_state = "доставлено"
        return True

    async def deliver(self) -> None:
        while not self.stopped.is_set():
            self.composer.expire()
            sent = await self.send_once()
            await self.wait_stop(1.1 if sent else 1)

    def status(self) -> str:
        last = self.last_sync.strftime("%Y-%m-%d %H:%M:%S UTC") if self.last_sync else "ещё не было"
        outgoing = "включена" if self.settings.can_send else "недоступна"
        if not self.settings.outgoing_enabled:
            outgoing = "отключена"
        text = (
            f"IMAP: {self.imap_state}\nTelegram: {self.delivery_state}\n"
            f"Исходящая почта: {outgoing}\n"
            f"Приём команд: {self.updates_state}\n"
            f"Последняя проверка: {last}\n"
            f"В очереди: {self.store.pending(self.account)}\n"
            f"Уведомления: {'пауза' if self.store.paused(self.account) else 'включены'}"
        )
        if self.epoch_reset:
            text += "\nUIDVALIDITY изменён: история не выгружалась; задана новая точка отсчёта."
        if self.last_imap_error:
            when, kind = self.last_imap_error
            text += (
                f"\nСбои/восстановления за запуск: {self.imap_failures}/{self.imap_recoveries}"
                f"\nПоследняя ошибка: {kind}, {when:%Y-%m-%d %H:%M:%S} UTC"
            )
        return text

    async def close(self) -> None:
        self.stopped.set()
        self.thread_stop.set()
        # The single executor serializes cleanup after any in-flight socket operation.
        await self.mail_call(self.reader.close)
        self.executor.shutdown(wait=True)
