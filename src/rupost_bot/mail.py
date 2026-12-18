"""Synchronous IMAP adapter; owned by a single dedicated worker thread."""

import logging
import ssl
import threading
import time
from email import policy
from email.parser import BytesHeaderParser

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError, LoginError

from .config import Settings
from .content import ActionError, parse_message
from .diagnostics import error_details

HEADER_FIELDS = "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE TO MESSAGE-ID)]"
BATCH_SIZE = 50
log = logging.getLogger(__name__)


class MailAuthError(Exception):
    """Authentication failed; the original server response is not exposed."""


class IdleEmptyPollError(OSError):
    """An early empty IDLE poll suggests EOF; it is not a direct socket error."""


def clean(value: str, limit: int) -> str:
    return " ".join("".join(c for c in value if c.isprintable()).split())[:limit]


def notification(raw: bytes, mailbox: str) -> str:
    try:
        msg = BytesHeaderParser(policy=policy.default).parsebytes(raw[:65536])

        def header(name: str, default: str, limit: int) -> str:
            try:
                return clean(str(msg.get(name) or default), limit) or default
            except Exception:
                return default

        subject = header("Subject", "Без темы", 500)
        sender = header("From", "Не указан", 500)
        date = header("Date", "Не указано", 100)
    except Exception:
        subject, sender, date = "Некорректные заголовки", "Не указан", "Не указано"
    return f"Ящик: {clean(mailbox, 300)}\nОт: {sender}\nТема: {subject}\nВремя письма: {date}"


class MailReader:
    def __init__(self, settings: Settings, factory=IMAPClient):
        self.settings = settings
        self.factory = factory
        self.client = None
        self.can_idle = False
        self.idle_disabled = False
        self.operation = "not_connected"
        self.wake = threading.Event()

    def connect(self) -> None:
        self.close()
        self.operation = "connect_tls"
        context = ssl.create_default_context(cafile=self.settings.ca_file)
        self.client = self.factory(
            self.settings.imap_server,
            port=self.settings.imap_port,
            ssl=True,
            ssl_context=context,
            timeout=self.settings.socket_timeout,
            use_uid=True,
        )
        try:
            self.operation = "login"
            self.client.login(self.settings.email_user, self.settings.email_pass)
            self.operation = "capability"
            self.can_idle = (
                self.settings.use_idle
                and not self.idle_disabled
                and self.client.has_capability("IDLE")
            )
        except LoginError:
            self.close()
            raise MailAuthError() from None
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.client is not None:
            try:
                # No mailbox CLOSE/EXPUNGE, and no network wait during failure cleanup.
                self.client.shutdown()
            except Exception:
                pass
            self.client = None

    def snapshot(self) -> tuple[int, int]:
        self.operation = "select_folder"
        info = self.client.select_folder(self.settings.imap_folder, readonly=True)
        epoch, next_uid = int(info[b"UIDVALIDITY"]), int(info[b"UIDNEXT"])
        if epoch <= 0 or next_uid <= 0:
            raise ValueError("Invalid mailbox state")
        return epoch, next_uid - 1

    def fetch_since(self, cursor: int) -> tuple[int, list[tuple[int, str]], bool]:
        # IMAP n:* can include the last UID even when n exceeds it. Filter locally too.
        self.operation = "search_uids"
        uids = sorted(uid for uid in self.client.search(["UID", f"{cursor + 1}:*"]) if uid > cursor)
        selected = uids[:BATCH_SIZE]
        if not selected:
            return cursor, [], False
        self.operation = "fetch_headers"
        response = self.client.fetch(selected, [HEADER_FIELDS])
        messages = []
        for uid in selected:
            if uid not in response:
                continue  # The message was expunged between SEARCH and FETCH.
            fields = response[uid]
            raw = next((v for k, v in fields.items() if k.startswith(b"BODY[")), b"")
            messages.append((uid, notification(raw, self.settings.email_user)))
        return selected[-1], messages, len(uids) > BATCH_SIZE

    def read_message(self, epoch: int, uid: int):
        if self.client is None:
            self.connect()
        current, _ = self.snapshot()
        if current != epoch:
            raise ActionError("Ссылка устарела после изменения ящика. Откройте новую карточку.")
        self.operation = "fetch_size"
        info = self.client.fetch([uid], ["RFC822.SIZE"])
        if uid not in info:
            raise ActionError("Письмо удалено или перемещено в другую папку.")
        size = info[uid].get(b"RFC822.SIZE")
        if not isinstance(size, int) or size < 0:
            raise ActionError("Сервер не сообщил корректный размер письма.")
        if size > self.settings.max_email_bytes:
            raise ActionError("Письмо превышает лимит загрузки MAX_EMAIL_MB.")
        self.operation = "fetch_message"
        response = self.client.fetch([uid], [f"BODY.PEEK[]<0.{self.settings.max_email_bytes + 1}>"])
        if uid not in response:
            raise ActionError("Письмо больше не доступно.")
        raw = next((v for k, v in response[uid].items() if k.startswith(b"BODY[")), None)
        if not isinstance(raw, bytes):
            raise ActionError("Сервер не вернул содержимое письма.")
        if len(raw) > self.settings.max_email_bytes:
            raise ActionError("Письмо превышает лимит загрузки MAX_EMAIL_MB.")
        if len(raw) != size:
            raise ActionError("Сервер вернул неполное письмо. Повторите загрузку позже.")
        return parse_message(raw)

    def save_sent(self, raw: bytes):
        if self.client is None:
            self.connect()
        self.operation = "append_sent"
        self.client.append(self.settings.smtp_sent_folder, raw, flags=[b"\\Seen"])

    def wait(self, stopped: threading.Event) -> None:
        if not self.can_idle:
            self.operation = "poll_wait"
            deadline = time.monotonic() + self.settings.poll_interval
            while not stopped.is_set() and not self.wake.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                stopped.wait(min(0.5, remaining))
            self.wake.clear()
            return
        started = False
        primary_error = None
        primary_phase = None
        check_timeout = None
        check_elapsed = None
        try:
            self.operation = "idle_start"
            self.client.idle()
            started = True
            # Periodic reconciliation bounds a lost wakeup between SEARCH and IDLE.
            deadline = time.monotonic() + min(
                self.settings.idle_renew,
                self.settings.poll_interval,
            )
            while not stopped.is_set() and not self.wake.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                timeout = min(1.0, remaining)
                checked_at = time.monotonic()
                self.operation = "idle_check"
                check_timeout = timeout
                try:
                    responses = self.client.idle_check(timeout=timeout)
                finally:
                    check_elapsed = time.monotonic() - checked_at
                if responses:
                    break
                # IMAPClient can report EOF as an immediate empty result. Avoid a busy loop.
                if timeout >= 0.1 and check_elapsed < timeout / 2:
                    raise IdleEmptyPollError()
        except Exception as error:
            primary_error, primary_phase = error, self.operation
            log.warning(
                "IMAP IDLE primary failure (%s); phase=%s check_timeout=%s check_elapsed=%s %s",
                type(error).__name__,
                primary_phase,
                f"{check_timeout:.3f}s" if check_timeout is not None else "-",
                f"{check_elapsed:.3f}s" if check_elapsed is not None else "-",
                error_details(error),
            )
            if isinstance(error, IMAPClientError):
                # A server can advertise IDLE but reject it. Reconnect in polling mode.
                self.idle_disabled = True
            raise
        finally:
            self.wake.clear()
            if started:
                try:
                    self.operation = "idle_done"
                    self.client.idle_done()
                except Exception as cleanup_error:
                    if isinstance(cleanup_error, IMAPClientError):
                        self.idle_disabled = True
                    if primary_error is None:
                        raise
                    log.warning(
                        "IMAP IDLE cleanup failure (%s); phase=idle_done "
                        "primary_error=%s primary_phase=%s %s",
                        type(cleanup_error).__name__,
                        type(primary_error).__name__,
                        primary_phase,
                        error_details(cleanup_error),
                    )
                    # Keep the original failure as the reason for reconnecting.
                finally:
                    if primary_error is not None:
                        self.operation = primary_phase
