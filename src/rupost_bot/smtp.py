"""TLS-only SMTP submission, with explicit handling of ambiguous delivery."""

import logging
import mimetypes
import re
import smtplib
import ssl
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, make_msgid

from .compose import Draft
from .config import Settings
from .content import ActionError, Attachment, addresses, check_attachment
from .diagnostics import error_details

log = logging.getLogger(__name__)


def log_failure(error: BaseException, phase: str):
    code = getattr(error, "smtp_code", None)
    log.warning(
        "SMTP operation failed (%s); phase=%s smtp_code=%s %s",
        type(error).__name__,
        phase,
        code if isinstance(code, int) else "-",
        error_details(error),
    )


class SubmissionRejected(ActionError):
    def __init__(self):
        super().__init__("SMTP отклонил письмо. Проверьте адресатов, ограничения и настройки SMTP.")


class SubmissionUnknown(ActionError):
    def __init__(self):
        super().__init__(
            "Связь оборвалась во время передачи письма. Результат неизвестен. "
            "Не отправляйте повторно, пока не проверите доставку у получателя."
        )


class _TrackData:
    data_started = False

    def data(self, msg):
        self.data_started = True
        return super().data(msg)


class SecureSMTP(_TrackData, smtplib.SMTP_SSL):
    pass


class StarttlsSMTP(_TrackData, smtplib.SMTP):
    pass


def build_message(settings: Settings, draft: Draft, files: list[Attachment]):
    to = addresses(", ".join(draft.to))
    cc = addresses(", ".join(draft.cc), required=False)
    recipients = list(dict.fromkeys(to + cc))
    if len(recipients) > 20:
        raise ActionError("Суммарно допускается не более 20 адресатов.")
    senders = addresses(settings.smtp_from or settings.email_user)
    if len(senders) != 1:
        raise ActionError("SMTP_FROM должен содержать один адрес отправителя.")
    if not draft.subject.strip() or len(draft.subject) > 500:
        raise ActionError("Укажите тему письма длиной до 500 символов.")
    if any(ord(c) < 32 for c in draft.subject):
        raise ActionError("В теме недопустимы переводы строк.")
    if not draft.outgoing_body().strip() and not files:
        raise ActionError("Добавьте текст или вложение.")
    if len(files) > 10:
        raise ActionError("Допускается не более 10 вложений.")
    for item in files:
        check_attachment(item.name, len(item.data), settings.max_attachment_bytes)
    if sum(len(f.data) for f in files) > settings.max_attachment_bytes:
        raise ActionError("Суммарный размер вложений превышает лимит.")
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"], msg["To"], msg["Subject"] = senders[0], ", ".join(to), draft.subject
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Date"] = format_datetime(datetime.now(UTC))
    msg["Message-ID"] = make_msgid(domain=senders[0].rsplit("@", 1)[-1])
    if draft.kind == "reply" and draft.source:
        original = re.findall(r"<[^<>\s]{1,250}>", draft.source.message_id)
        if original:
            msg["In-Reply-To"] = original[0]
            references = re.findall(r"<[^<>\s]{1,250}>", draft.source.references)
            msg["References"] = " ".join((references + original[:1])[-20:])
    msg.set_content(draft.outgoing_body(), charset="utf-8", cte="quoted-printable")
    for item in files:
        kind = item.content_type or mimetypes.guess_type(item.name)[0] or "application/octet-stream"
        major, minor = kind.split("/", 1) if "/" in kind else ("application", "octet-stream")
        if (major, minor) == ("message", "rfc822"):
            msg.add_attachment(
                BytesParser(policy=policy.default).parsebytes(item.data), filename=item.name
            )
        else:
            msg.add_attachment(item.data, maintype=major, subtype=minor, filename=item.name)
    raw = msg.as_bytes()
    if len(raw) > settings.max_email_bytes:
        raise ActionError(
            "Итоговое MIME-письмо превышает лимит. Кодирование увеличивает "
            "размер файлов; уменьшите вложения или текст."
        )
    return msg, raw, recipients


class SMTPTransport:
    def __init__(self, settings: Settings, ssl_factory=SecureSMTP, tls_factory=StarttlsSMTP):
        self.settings = settings
        self.ssl_factory, self.tls_factory = ssl_factory, tls_factory

    def send(self, sender: str, recipients: list[str], raw: bytes) -> list[str]:
        settings = self.settings
        if not settings.smtp_server:
            raise ActionError("SMTP не настроен: задайте SMTP_SERVER в приватной конфигурации.")
        client = None
        phase = "connect_tls"
        try:
            context = ssl.create_default_context(cafile=settings.smtp_ca_file or settings.ca_file)
            if settings.smtp_security == "ssl":
                client = self.ssl_factory(
                    settings.smtp_server,
                    port=settings.smtp_port,
                    context=context,
                    timeout=settings.socket_timeout,
                )
            else:
                phase = "connect_starttls"
                client = self.tls_factory(
                    settings.smtp_server, port=settings.smtp_port, timeout=settings.socket_timeout
                )
                client.ehlo()
                phase = "starttls"
                client.starttls(context=context)
                client.ehlo()
            phase = "login"
            client.login(
                settings.smtp_user or settings.email_user, settings.smtp_pass or settings.email_pass
            )
            try:
                advertised = int(client.esmtp_features.get("size", "0").split()[0])
            except (ValueError, IndexError):
                advertised = 0
            if len(raw) > settings.max_email_bytes or (advertised > 0 and len(raw) > advertised):
                raise ActionError("Письмо превышает лимит размера SMTP-сервера.")
            phase = "sendmail"
            refused = client.sendmail(sender, recipients, raw)
            return list(refused)
        except smtplib.SMTPAuthenticationError as error:
            log_failure(error, phase)
            raise ActionError(
                "SMTP отклонил авторизацию. Проверьте настройки вне Telegram."
            ) from None
        except (
            smtplib.SMTPRecipientsRefused,
            smtplib.SMTPSenderRefused,
            smtplib.SMTPDataError,
        ) as error:
            log_failure(error, phase)
            raise SubmissionRejected() from None
        except (OSError, smtplib.SMTPException) as error:
            log_failure(error, phase)
            if client is not None and client.data_started:
                raise SubmissionUnknown() from None
            raise ActionError(
                "Не удалось подключиться к SMTP или начать отправку. "
                "Проверьте TLS, сервер и порт; письмо не передавалось."
            ) from None
        finally:
            if client is not None:
                try:
                    client.close()
                except OSError:
                    pass
