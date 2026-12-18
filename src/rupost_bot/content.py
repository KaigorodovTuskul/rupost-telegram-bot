"""Bounded MIME parsing and plain-text rendering, without external resources."""

import io
import mimetypes
import re
from dataclasses import dataclass, field
from email import policy
from email.headerregistry import Address
from email.parser import BytesParser
from email.utils import getaddresses
from html.parser import HTMLParser


class ActionError(ValueError):
    """A deliberately safe, user-facing explanation."""


def addresses(value: str, *, required: bool = True) -> list[str]:
    if any(ord(c) < 32 for c in value):
        raise ActionError("В адресах недопустимы переводы строк и управляющие символы.")
    if value.strip() in {"", "-"}:
        if required:
            raise ActionError("Укажите email-адрес получателя.")
        return []
    result = []
    try:
        parsed = getaddresses([value.replace(";", ",")])
        for _, raw in parsed:
            address = Address(addr_spec=raw)
            if not address.username or not address.domain or not address.username.isascii():
                raise ValueError()
            domain = address.domain.encode("idna").decode("ascii")
            canonical = str(Address(username=address.username, domain=domain))
            if len(canonical) > 254 or any(c.isspace() for c in canonical):
                raise ValueError()
            if canonical not in result:
                result.append(canonical)
        if not result or len(result) > 20:
            raise ValueError()
    except (ValueError, IndexError, UnicodeError):
        raise ActionError("Проверьте email-адреса: адреса через запятую, не более 20.") from None
    return result


def filename(value: str) -> str:
    name = value.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable()).strip(" .")
    if len(name) > 150:
        base, dot, suffix = name.rpartition(".")
        name = base[:120] + dot + suffix[:20] if dot else name[:150]
    return name or "attachment.bin"


def check_attachment(name: str, size: int, maximum: int, *, outgoing: bool = True) -> None:
    if outgoing and filename(name).lower().endswith((".py", ".pyw", ".sql")):
        raise ActionError("Вложения .py, .pyw и .sql запрещены. Автоматическая упаковка отключена.")
    if size > maximum:
        raise ActionError(f"Вложение превышает лимит {maximum // (1024 * 1024)} МБ.")


class LimitedBuffer(io.BytesIO):
    def __init__(self, maximum: int):
        super().__init__()
        self.maximum = maximum

    def write(self, data):
        if self.tell() + len(data) > self.maximum:
            raise ActionError("Загружаемый файл превышает допустимый размер.")
        return super().write(data)


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.hidden += 1
        elif not self.hidden and tag in {"br", "p", "div", "tr", "li", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"}:
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in {"p", "div", "tr", "li"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


@dataclass(slots=True)
class Attachment:
    name: str
    content_type: str
    data: bytes = field(repr=False)


@dataclass(slots=True)
class MailContent:
    subject: str
    sender: str
    to: str
    cc: str
    reply_to: str
    message_id: str
    references: str
    body: str = field(repr=False)
    attachments: list[Attachment] = field(default_factory=list, repr=False)
    date: str = ""

    def text(self) -> str:
        return (
            f"От: {self.sender}\nКому: {self.to}\nКопия: {self.cc or '—'}\n"
            f"Тема: {self.subject}\nДата: {self.date or '—'}\n\n"
            f"{self.body or '(Текст отсутствует)'}"
        )


def parse_message(raw: bytes) -> MailContent:
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)

        def header(name, default=""):
            try:
                return " ".join(str(msg.get(name) or default).split())[:2000]
            except Exception:
                return default

        body_part = msg.get_body(preferencelist=("plain", "html"))
        body = ""
        if body_part is not None:
            payload = body_part.get_payload(decode=True) or b""
            try:
                body = payload.decode(body_part.get_content_charset() or "utf-8", errors="replace")
            except (LookupError, UnicodeError):
                body = payload.decode("utf-8", errors="replace")
            if body_part.get_content_type() == "text/html":
                html = PlainHTML()
                html.feed(body)
                body = re.sub(r"\n{3,}", "\n\n", "".join(html.parts)).strip()

        files = []

        def collect(part):
            name = part.get_filename()
            kind = part.get_content_type()
            if (
                name
                or part.get_content_disposition() == "attachment"
                or kind == "message/rfc822"
                or part.get_content_maintype() not in {"text", "multipart"}
            ):
                payload = part.get_payload(decode=True)
                if payload is None and isinstance(part.get_payload(), list):
                    payload = b"\n".join(p.as_bytes(policy=policy.SMTP) for p in part.get_payload())
                suffix = mimetypes.guess_extension(kind) or ".bin"
                files.append(
                    Attachment(
                        filename(name or f"attachment-{len(files) + 1}{suffix}"),
                        kind,
                        payload or b"",
                    )
                )
            elif part.is_multipart():
                for child in part.iter_parts():
                    collect(child)

        collect(msg)
        return MailContent(
            header("Subject", "Без темы"),
            header("From"),
            header("To"),
            header("Cc"),
            header("Reply-To") or header("From"),
            header("Message-ID"),
            header("References"),
            body,
            files,
            date=header("Date"),
        )
    except Exception:
        raise ActionError(
            "Не удалось разобрать письмо. Его можно открыть в почтовом клиенте."
        ) from None
