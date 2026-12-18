from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiogram import Bot
from aiogram.methods import SendDocument, SendMessage

from rupost_bot.content import ActionError, Attachment, parse_message
from rupost_bot.service import Service
from rupost_bot.telegram import make_dispatcher

from .test_content import sample_mail
from .test_telegram import RecordingSession, update


def callback(data, user=12345):
    event = update(user=user, callback=True)
    query = event.callback_query.model_copy(update={"data": data})
    return event.model_copy(update={"callback_query": query})


@pytest.fixture
async def interactive(settings, store):
    settings = replace(settings, outgoing_enabled=True, smtp_server="smtp.example.invalid")
    session = RecordingSession()
    bot = Bot(settings.bot_token, session=session)
    content = parse_message(sample_mail().as_bytes())
    reader = SimpleNamespace(close=lambda: None, read_message=Mock(return_value=content))
    service = Service(settings, store, bot, reader=reader)
    service.smtp = SimpleNamespace(send=Mock(return_value=[]))
    store.ensure_epoch(service.account, 1, 10)
    store.enqueue(service.account, 1, 11, [(11, "synthetic card")])
    job_id = store.ready(service.account, 0)["id"]
    store.delivered(job_id, 555)
    yield make_dispatcher(service), bot, session, service, job_id
    await service.close()
    await bot.session.close()


async def feed(interface, text):
    dp, bot, *_ = interface
    await dp.feed_update(bot, update(text=text))


async def click(interface, data, user=12345):
    dp, bot, *_ = interface
    await dp.feed_update(bot, callback(data, user=user))


@pytest.mark.parametrize("smtp_server", [None, "smtp.example.invalid"])
async def test_incoming_only_keeps_reading_and_downloads_without_outgoing_buttons(
    interactive, smtp_server
):
    _, _, session, service, job_id = interactive
    service.settings = replace(service.settings, outgoing_enabled=False, smtp_server=smtp_server)
    await feed(interactive, "/help")
    assert "/compose" not in session.requests[-1].text
    assert "/reply" not in session.requests[-1].text
    await feed(interactive, "/recent")
    await click(interactive, f"m:read:{job_id}")
    for request in session.requests:
        markup = getattr(request, "reply_markup", None)
        if markup:
            actions = [button.callback_data for row in markup.inline_keyboard for button in row]
            assert not any(action.startswith(("m:reply:", "m:forward:")) for action in actions)
    await click(interactive, f"m:files:{job_id}")
    await click(interactive, f"m:file:{job_id}:0")
    assert isinstance(session.requests[-1], SendDocument)
    assert "Исходящая почта: отключена" in service.status()
    service.smtp.send.assert_not_called()


@pytest.mark.parametrize("action", ["compose", "reply", "forward"])
async def test_incoming_only_blocks_old_outgoing_commands_and_buttons(interactive, action):
    _, _, session, service, job_id = interactive
    service.settings = replace(service.settings, outgoing_enabled=False)
    if action == "compose":
        await feed(interactive, "/compose")
    else:
        await click(interactive, f"m:{action}:{job_id}")
    assert "Исходящая почта отключена" in session.requests[-1].text
    assert service.composer.active is None
    service.reader.read_message.assert_not_called()
    service.smtp.send.assert_not_called()


async def test_incoming_only_blocks_previously_created_draft(interactive):
    _, _, _, service, _ = interactive
    draft = await service.create_draft("new")
    service.settings = replace(service.settings, outgoing_enabled=False)
    with pytest.raises(ActionError, match="Исходящая почта отключена"):
        await service.send_draft(draft.id, draft.revision)
    service.smtp.send.assert_not_called()


async def test_compose_cc_upload_confirm_and_duplicate_confirmation(interactive):
    dp, bot, session, service, _ = interactive
    await feed(interactive, "/compose")
    await feed(interactive, "recipient@example.invalid")
    await feed(interactive, "Новая тема")
    await feed(interactive, "Новый текст")
    draft = service.composer.get()
    await click(interactive, f"d:cc:{draft.id}")
    await feed(interactive, "copy@example.invalid")
    event = update(file=True)
    document = event.message.document.model_copy(update={"file_name": "notes.txt", "file_size": 7})
    event = event.model_copy(
        update={"message": event.message.model_copy(update={"document": document})}
    )
    session.files["fake"] = b"payload"
    await dp.feed_update(bot, event)
    assert service.smtp.send.call_count == 0
    confirm = f"d:send:{draft.id}:{draft.revision}"
    await click(interactive, confirm)
    _, recipients, raw = service.smtp.send.call_args.args
    result = parse_message(raw)
    assert recipients == ["recipient@example.invalid", "copy@example.invalid"]
    assert result.subject == "Новая тема" and "Новый текст" in result.body
    assert result.attachments[0].data == b"payload"
    await click(interactive, confirm)
    assert service.smtp.send.call_count == 1
    assert "уже принято" in session.requests[-1].text


async def test_full_text_and_download_attachment(interactive):
    _, _, session, service, job = interactive
    await click(interactive, f"m:read:{job}")
    assert "Полный текст" in session.requests[-1].text
    await click(interactive, f"m:files:{job}")
    assert "archive.zip" in session.requests[-1].text
    await click(interactive, f"m:file:{job}:1")
    request = session.requests[-1]
    assert isinstance(request, SendDocument)
    assert request.document.filename == "notes.txt"
    assert request.document.data == b"plain text"
    assert service.store.job_for_message(service.account, len(session.requests))["id"] == job


async def test_long_full_text_is_not_truncated(interactive):
    _, _, session, service, job = interactive
    source = service.reader.read_message.return_value
    source.body = "Полный текст " * 2000
    await click(interactive, f"m:read:{job}")
    assert isinstance(session.requests[-1], SendDocument)
    assert source.body in session.requests[-1].document.data.decode("utf-8")


async def test_reply_to_card_uses_reply_to_and_thread_headers(interactive):
    dp, bot, _, service, _ = interactive
    event = update(text="Ответ из Telegram")
    card = event.message.model_copy(update={"message_id": 555, "text": "synthetic card"})
    event = event.model_copy(
        update={"message": event.message.model_copy(update={"reply_to_message": card})}
    )
    await dp.feed_update(bot, event)
    draft = service.composer.get()
    assert draft.to == ["reply@example.invalid"]
    assert not draft.source.attachments
    await click(interactive, f"d:send:{draft.id}:{draft.revision}")
    result = parse_message(service.smtp.send.call_args.args[2])
    assert result.message_id
    assert "<original@example.invalid>" in result.references
    assert "Ответ из Telegram" in result.body


async def test_email_forward_preserves_original_body_and_files(interactive):
    _, _, _, service, job = interactive
    await click(interactive, f"m:forward:{job}")
    await feed(interactive, "forward@example.invalid")
    draft = service.composer.get()
    await click(interactive, f"d:send:{draft.id}:{draft.revision}")
    raw = service.smtp.send.call_args.args[2]
    result = parse_message(raw)
    assert "Пересланное письмо" in result.body and "Полный текст" in result.body
    assert [a.name for a in result.attachments] == ["archive.zip", "notes.txt"]


async def test_stale_confirmation_does_not_send_changed_recipients(interactive):
    _, _, session, service, _ = interactive
    for text in ("/compose", "first@example.invalid", "subject", "body"):
        await feed(interactive, text)
    draft = service.composer.get()
    old = f"d:send:{draft.id}:{draft.revision}"
    await click(interactive, f"d:to:{draft.id}")
    await feed(interactive, "second@example.invalid")
    await click(interactive, old)
    assert service.smtp.send.call_count == 0
    assert "Черновик изменился" in session.requests[-1].text


async def test_forbidden_upload_oversize_and_foreign_callback(interactive):
    dp, bot, session, service, job = interactive
    await click(interactive, f"m:read:{job}", user=999)
    service.reader.read_message.assert_not_called()
    for text in ("/compose", "recipient@example.invalid", "subject", "body"):
        await feed(interactive, text)
    for name, size in (("query.sql", 5), ("archive.zip", 11 * 1024 * 1024)):
        event = update(file=True)
        document = event.message.document.model_copy(update={"file_name": name, "file_size": size})
        event = event.model_copy(
            update={"message": event.message.model_copy(update={"document": document})}
        )
        await dp.feed_update(bot, event)
        assert isinstance(session.requests[-1], SendMessage)
    assert service.composer.get().files == []
    assert service.smtp.send.call_count == 0


async def test_recent_recovers_buttons_for_existing_notifications(interactive):
    _, _, session, _, job = interactive
    await feed(interactive, "/recent")
    buttons = session.requests[-1].reply_markup.inline_keyboard
    assert buttons[0][0].callback_data == f"m:read:{job}"


async def test_forward_blocked_original_can_be_explicitly_removed(interactive):
    _, _, session, service, job = interactive
    service.reader.read_message.return_value.attachments.append(
        Attachment("blocked.py", "text/plain", b"synthetic")
    )
    await click(interactive, f"m:forward:{job}")
    await feed(interactive, "recipient@example.invalid")
    draft = service.composer.get()
    await click(interactive, f"d:send:{draft.id}:{draft.revision}")
    assert service.smtp.send.call_count == 0
    assert "запрещены" in session.requests[-1].text
    await click(interactive, f"d:clear:{draft.id}")
    await click(interactive, f"d:send:{draft.id}:{draft.revision}")
    assert service.smtp.send.call_count == 1
    assert parse_message(service.smtp.send.call_args.args[2]).attachments == []


async def test_existing_mail_attachment_can_be_downloaded_without_executing_or_renaming(
    interactive,
):
    _, _, session, service, job = interactive
    service.reader.read_message.return_value.attachments = [
        Attachment("source.py", "text/plain", b"synthetic source text"),
    ]
    await click(interactive, f"m:file:{job}:0")
    assert isinstance(session.requests[-1], SendDocument)
    assert session.requests[-1].document.filename == "source.py"
    assert session.requests[-1].document.data == b"synthetic source text"
