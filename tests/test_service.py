import asyncio
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramUnauthorizedError
from aiogram.methods import SendMessage

from rupost_bot.mail import MailAuthError, MailReader
from rupost_bot.service import DeliveryConfigurationError, Service, error_details, retry_delay
from rupost_bot.storage import Store

from .test_mail import FakeIMAP


@pytest.fixture
async def service(settings, store):
    client = FakeIMAP()
    reader = MailReader(settings, factory=Mock(return_value=client))
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=77)))
    value = Service(settings, store, bot, reader)
    await value.mail_call(reader.connect)
    yield value, client
    await value.close()


def add_mail(client, uid):
    client.uids.append(uid)
    client.headers[uid] = b"Subject: A message\r\nDate: Mon, 1 Jan 2024 10:00:00 +0000\r\n\r\n"


async def test_baseline_then_delivery_despite_old_date_and_no_duplicates(service):
    value, client = service
    await value.synchronize()
    assert value.store.pending(value.account) == 0
    add_mail(client, 11)
    await value.synchronize()
    await value.synchronize()
    assert value.store.pending(value.account) == 1
    assert await value.send_once()
    assert value.store.pending(value.account) == 0
    assert not await value.send_once()
    value.bot.send_message.assert_awaited_once()


async def test_telegram_failure_retains_job_and_restart_recovers(service, settings):
    value, client = service
    await value.synchronize()
    add_mail(client, 11)
    await value.synchronize()
    value.bot.send_message.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=12345, text="test"),
        message="simulated failure",
    )
    assert not await value.send_once()
    assert value.store.state(value.account)["cursor"] == 11
    assert value.store.pending(value.account) == 1
    # A second connection observes the committed outbox, just as a restarted process does.
    reopened = Store(settings.data_path)
    try:
        row = reopened.db.execute("SELECT * FROM outbox WHERE state='pending'").fetchone()
        assert row["uid"] == 11 and row["attempts"] == 1
        assert reopened.ensure_epoch(value.account, 1, 999) == "existing"
        assert reopened.state(value.account)["cursor"] == 11
    finally:
        reopened.close()
    value.bot.send_message.side_effect = None
    value.store.retry(row["id"], 0)
    assert await value.send_once()


async def test_pause_keeps_receiving_and_resume_delivers(service):
    value, client = service
    await value.synchronize()
    value.store.pause(value.account, True)
    add_mail(client, 11)
    await value.synchronize()
    assert not await value.send_once()
    value.bot.send_message.assert_not_awaited()
    assert value.store.pending(value.account) == 1
    value.store.pause(value.account, False)
    assert await value.send_once()


async def test_epoch_reset_obsoletes_stale_jobs_without_dumping_history(service):
    value, client = service
    await value.synchronize()
    add_mail(client, 11)
    await value.synchronize()
    client.epoch = 2
    await value.synchronize()
    assert value.store.pending(value.account) == 0
    assert value.epoch_reset and "UIDVALIDITY" in value.status()


async def test_auth_failure_stops_repeated_logins_and_does_not_leak(service, caplog):
    value, _ = service
    value.reader.connect = Mock(side_effect=MailAuthError("synthetic-secret"))
    alerted = asyncio.Event()

    async def alert(**kwargs):
        alerted.set()

    value.bot.send_message.side_effect = alert
    task = asyncio.create_task(value.watch())
    await asyncio.wait_for(alerted.wait(), timeout=2)
    assert value.reader.connect.call_count == 1
    assert "credentials" in value.imap_state
    assert "synthetic-secret" not in caplog.text
    value.stopped.set()
    await asyncio.wait_for(task, timeout=2)


async def test_transient_imap_failure_reconnects(service, caplog):
    caplog.set_level("INFO", logger="rupost_bot.service")
    value, _ = service
    original = value.reader.connect
    attempts = []

    def connect():
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("simulated network outage")
        original()

    loop = asyncio.get_running_loop()
    value.reader.connect = connect
    value.reader.wait = lambda event: loop.call_soon_threadsafe(value.stopped.set)
    value.wait_stop = AsyncMock()
    await asyncio.wait_for(value.watch(), timeout=3)
    assert len(attempts) == 2
    assert value.last_sync is not None
    assert value.imap_failures == value.imap_recoveries == 1
    assert value.last_imap_error[1] == "OSError"
    assert "connection restored" in caplog.text
    assert "simulated network outage" not in caplog.text


async def test_ssl_eof_during_idle_is_diagnosed_and_recovers(service, caplog):
    value, _ = service
    caplog.set_level("INFO", logger="rupost_bot.service")
    loop = asyncio.get_running_loop()
    waits = []

    def wait(event):
        waits.append(1)
        if len(waits) == 1:
            value.reader.operation = "idle_check"
            raise ssl.SSLEOFError(8, "synthetic private response")
        loop.call_soon_threadsafe(value.stopped.set)

    value.reader.wait = wait
    value.wait_stop = AsyncMock()
    await asyncio.wait_for(value.watch(), timeout=3)
    assert value.imap_failures == value.imap_recoveries == 1
    assert "SSLEOFError" in value.status()
    assert "phase=idle_check" in caplog.text
    assert "connection_age=" in caplog.text and "retry_in=" in caplog.text
    assert "stack=" in caplog.text and "connection restored" in caplog.text
    assert "synthetic private response" not in caplog.text


def test_safe_error_details_exclude_exception_text_and_locals():
    try:
        raise ssl.SSLEOFError(8, "a private server response")
    except ssl.SSLEOFError as error:
        error.reason = "UNEXPECTED_EOF_WHILE_READING"
        details = error_details(error)
    assert "UNEXPECTED_EOF_WHILE_READING" in details
    assert "test_service.py" in details
    assert "a private server response" not in details


async def test_retry_after_preserved_and_configuration_error_fails_closed(service):
    value, client = service
    await value.synchronize()
    add_mail(client, 11)
    await value.synchronize()
    method = SendMessage(chat_id=12345, text="test")
    value.bot.send_message.side_effect = TelegramRetryAfter(
        method=method,
        message="limited",
        retry_after=10,
    )
    value.wait_stop = AsyncMock()
    assert not await value.send_once()
    value.wait_stop.assert_awaited_once_with(10)
    assert value.store.pending(value.account) == 1
    job = value.store.db.execute("SELECT id FROM outbox").fetchone()[0]
    value.store.retry(job, 0)
    value.bot.send_message.side_effect = TelegramUnauthorizedError(method=method, message="invalid")
    with pytest.raises(DeliveryConfigurationError):
        await value.send_once()
    assert value.store.pending(value.account) == 1


def test_backoff_is_bounded():
    assert 5 <= retry_delay(0) <= 6
    assert 300 <= retry_delay(100000) <= 301
