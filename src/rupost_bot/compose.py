"""One short-lived in-memory draft; payload is never written to SQLite."""

import secrets
import time
from dataclasses import dataclass, field

from .content import ActionError, MailContent, addresses, check_attachment, filename


@dataclass(slots=True)
class Upload:
    file_id: str = field(repr=False)
    name: str
    size: int


@dataclass(slots=True, repr=False)
class Draft:
    id: str
    kind: str
    phase: str
    expires: float
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    subject: str = ""
    body: str = ""
    source: MailContent | None = None
    files: list[Upload] = field(default_factory=list)
    include_source: bool = True
    sending: bool = False
    wizard: bool = False
    revision: int = 0

    def outgoing_body(self) -> str:
        if self.kind == "forward" and self.source is not None:
            return f"{self.body}\n\n----- Пересланное письмо -----\n{self.source.text()}".lstrip()
        return self.body

    def original_files(self):
        return (
            self.source.attachments
            if self.kind == "forward" and self.source and self.include_source
            else []
        )

    def preview(self) -> str:
        text = (
            f"Черновик\nКому: {', '.join(self.to) or '—'}\n"
            f"Копия: {', '.join(self.cc) or '—'}\nТема: {self.subject or '—'}\n\n"
            f"{self.body or '(Без текста)'}"
        )
        if self.kind == "forward":
            text += "\n\nИсходное письмо будет добавлено полностью."
        names = [a.name for a in self.original_files()] + [a.name for a in self.files]
        text += "\n\nВложения: " + (", ".join(names) if names else "нет")
        return text


class Composer:
    def __init__(self, maximum: int):
        self.maximum = maximum
        self.active: Draft | None = None

    def expire(self):
        if self.active and self.active.expires <= time.monotonic() and not self.active.sending:
            self.active = None

    def get(self, draft_id: str | None = None) -> Draft:
        self.expire()
        draft = self.active
        if draft is None or (draft_id is not None and draft.id != draft_id):
            raise ActionError("Черновик истёк или закрыт. Создайте новый.")
        return draft

    def create(self, kind: str, source: MailContent | None = None) -> Draft:
        try:
            current = self.get()
        except ActionError:
            current = None
        if current is not None:
            raise ActionError("Уже есть черновик. Используйте /preview или /cancel.")
        draft = Draft(
            secrets.token_hex(6),
            kind,
            "to",
            time.monotonic() + 1800,
            source=source,
            wizard=kind == "new",
        )
        if kind == "reply" and source:
            draft.to = addresses(source.reply_to)
            draft.subject = (
                source.subject
                if source.subject.lower().startswith("re:")
                else ("Re: " + source.subject)
            )
            draft.phase = "body"
        elif kind == "forward" and source:
            draft.subject = "Fwd: " + source.subject
        self.active = draft
        return draft

    def consume(self, text: str) -> Draft:
        draft = self.get()
        if draft.sending:
            raise ActionError("Письмо уже отправляется. Дождитесь результата.")
        if draft.phase in {"to", "cc"}:
            values = addresses(text, required=draft.phase == "to")
            other = draft.cc if draft.phase == "to" else draft.to
            if len(set(values + other)) > 20:
                raise ActionError("Суммарно допускается не более 20 адресатов.")
            setattr(draft, draft.phase, values)
            draft.phase = "subject" if draft.wizard else "editing"
        elif draft.phase == "subject":
            if any(ord(c) < 32 for c in text) or len(text) > 500:
                raise ActionError("Тема должна быть одной строкой длиной до 500 символов.")
            draft.subject = text.strip() or "Без темы"
            draft.phase = "body" if draft.wizard else "editing"
        else:
            draft.body = text
            draft.phase = "editing"
            draft.wizard = False
        draft.expires = time.monotonic() + 1800
        draft.revision += 1
        return draft

    def add_file(self, file_id: str, name: str, size: int) -> Draft:
        draft = self.get()
        if draft.sending or draft.phase not in {"body", "editing"}:
            raise ActionError("Сначала заполните адресатов и тему письма.")
        name = filename(name)
        check_attachment(name, size, self.maximum)
        if len(draft.files) + len(draft.original_files()) >= 10:
            raise ActionError("Допускается не более 10 вложений.")
        if sum(f.size for f in draft.files) + size > self.maximum:
            raise ActionError("Суммарный размер добавленных файлов превышает лимит.")
        draft.files.append(Upload(file_id, name, size))
        draft.revision += 1
        draft.expires = time.monotonic() + 1800
        draft.phase, draft.wizard = "editing", False
        return draft

    def discard(self) -> None:
        if self.active and self.active.sending:
            raise ActionError("Отправка уже началась. Дождитесь результата.")
        self.active = None
