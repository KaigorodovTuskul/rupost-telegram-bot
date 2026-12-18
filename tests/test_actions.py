import asyncio
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from rupost_bot.content import ActionError, parse_message
from rupost_bot.service import Service
from rupost_bot.smtp import SubmissionUnknown
from rupost_bot.storage import Store

from .test_content import sample_mail
from .test_mail import FakeIMAP, reader_for


class FullMailIMAP(FakeIMAP):
    def __init__(self, raw):
        super().__init__()
        self.raw = raw
        self.requested = []

    def fetch(self, uids, fields):
        self.requested += fields
        if fields == ["RFC822.SIZE"]:
            return {10: {b"RFC822.SIZE": len(self.raw)}}
        assert fields[0].startswith("BODY.PEEK[]<0.")
        return {10: {b"BODY[]<0>": self.raw}}


def test_read_uses_size_partial_peek_and_checks_epoch(settings):
    client = FullMailIMAP(sample_mail().as_bytes())
    reader, _ = reader_for(settings, client)
    assert "Полный текст" in reader.read_message(1, 10).body
    assert any(field.startswith("BODY.PEEK[]<0.") for field in client.requested)
    assert "RFC822" not in client.requested
    with pytest.raises(ActionError, match="устарела"):
        reader.read_message(999, 10)
    reader.settings = replace(settings, max_email_bytes=10)
    with pytest.raises(ActionError, match="лимит"):
        reader.read_message(1, 10)


def test_actual_payload_larger_than_advertised_is_rejected(settings):
    client = FullMailIMAP(b"x" * 100)
    reader, _ = reader_for(replace(settings, max_email_bytes=50), client)
    original = client.fetch
    client.fetch = lambda uids, fields: (
        {10: {b"RFC822.SIZE": 1}} if fields == ["RFC822.SIZE"] else original(uids, fields)
    )
    with pytest.raises(ActionError, match="лимит"):
        reader.read_message(1, 10)


@pytest.fixture
async def outgoing(settings, store):
    config = replace(
        settings, outgoing_enabled=True, smtp_server="smtp.example.invalid", smtp_sent_folder="Sent"
    )
    reader = SimpleNamespace(close=lambda: None, save_sent=Mock(), wake=Mock())
    bot = SimpleNamespace(download=AsyncMock())
    service = Service(config, store, bot, reader)
    service.smtp = SimpleNamespace(send=Mock(return_value=[]))
    service.composer.create("new")
    service.composer.consume("to@example.invalid")
    service.composer.consume("synthetic subject")
    service.composer.consume("synthetic body")
    yield service
    await service.close()


async def test_confirm_once_sent_copy_failure_does_not_resend(outgoing):
    value = outgoing
    draft = value.composer.get()
    value.reader.save_sent.side_effect = OSError("synthetic copy failure")
    refused, saved = await value.send_draft(draft.id)
    assert refused == [] and saved is False
    assert value.store.send_state(value.account, draft.id)["state"] == "sent"
    with pytest.raises(ActionError, match="уже принято"):
        await value.send_draft(draft.id)
    assert value.smtp.send.call_count == 1


async def test_ambiguous_smtp_result_cannot_be_retried(outgoing):
    draft = outgoing.composer.get()
    outgoing.smtp.send.side_effect = SubmissionUnknown()
    with pytest.raises(SubmissionUnknown):
        await outgoing.send_draft(draft.id)
    assert outgoing.store.send_state(outgoing.account, draft.id)["state"] == "unknown"
    with pytest.raises(ActionError, match="неизвестен"):
        await outgoing.send_draft(draft.id)
    assert outgoing.smtp.send.call_count == 1


async def test_known_failure_keeps_draft_for_explicit_retry(outgoing):
    draft = outgoing.composer.get()
    outgoing.smtp.send.side_effect = ActionError("synthetic rejection")
    with pytest.raises(ActionError):
        await outgoing.send_draft(draft.id)
    assert outgoing.store.send_state(outgoing.account, draft.id)["state"] == "failed"
    assert not draft.sending
    outgoing.smtp.send.side_effect = None
    await outgoing.send_draft(draft.id)
    assert outgoing.store.send_state(outgoing.account, draft.id)["state"] == "sent"


async def test_two_simultaneous_confirmations_submit_only_once(outgoing):
    draft = outgoing.composer.get()
    results = await asyncio.gather(
        outgoing.send_draft(draft.id), outgoing.send_draft(draft.id), return_exceptions=True
    )
    assert sum(isinstance(r, ActionError) for r in results) == 1
    assert outgoing.smtp.send.call_count == 1


async def test_limited_download_and_restart_unknown_ledger(outgoing, settings):
    value = outgoing
    draft = value.composer.get()
    value.composer.add_file("synthetic", "notes.txt", 7)

    async def download(file_id, destination):
        destination.write(b"content")

    value.bot.download.side_effect = download
    await value.send_draft(draft.id)
    _, recipients, wire = value.smtp.send.call_args.args
    assert recipients == ["to@example.invalid"]
    assert parse_message(wire).attachments[0].data == b"content"
    # Interrupted sends are retained across a real SQLite reopen, without payloads.
    assert value.store.claim_send(value.account, "interrupted")
    other = Store(settings.data_path)
    try:
        other.recover_sends(value.account)
        assert other.send_state(value.account, "interrupted")["state"] == "unknown"
        columns = set(other.send_state(value.account, draft.id).keys())
        assert columns == {"id", "account", "state", "message_id", "updated"}
    finally:
        other.close()


async def test_account_scoped_cards_and_persistent_reply_links(outgoing):
    value = outgoing
    value.store.ensure_epoch(value.account, 1, 0)
    value.store.enqueue(value.account, 1, 10, [(10, "synthetic card")])
    job = value.store.ready(value.account, 0)
    value.store.link_message(value.account, 123, job["id"])
    assert value.store.job_for_message(value.account, 123)["uid"] == 10
    assert value.store.job_for_message("another-account", 123) is None
    with pytest.raises(ActionError):
        await value.content(999)


async def test_draft_payload_expires_without_another_user_command(outgoing):
    outgoing.composer.get().expires = 0
    outgoing.wait_stop = AsyncMock(side_effect=lambda seconds: outgoing.stopped.set())
    await outgoing.deliver()
    assert outgoing.composer.active is None


async def test_cancelled_inflight_submission_is_not_retried(outgoing):
    draft = outgoing.composer.get()
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def send(*args):
        loop.call_soon_threadsafe(started.set)
        release.wait(2)
        return []

    outgoing.smtp.send.side_effect = send
    task = asyncio.create_task(outgoing.send_draft(draft.id))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert outgoing.store.send_state(outgoing.account, draft.id)["state"] == "unknown"
    finally:
        release.set()


async def test_incomplete_telegram_download_never_reaches_smtp(outgoing):
    draft = outgoing.composer.get()
    outgoing.composer.add_file("synthetic", "notes.txt", 100)

    async def truncated(file_id, destination):
        destination.write(b"short")

    outgoing.bot.download.side_effect = truncated
    with pytest.raises(ActionError, match="не полностью"):
        await outgoing.send_draft(draft.id)
    assert outgoing.smtp.send.call_count == 0
