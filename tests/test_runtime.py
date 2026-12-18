import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramConflictError, TelegramNetworkError
from aiogram.methods import GetMe, GetUpdates

from rupost_bot.__main__ import configure_logging, guard_api, wait_for_telegram
from rupost_bot.service import Service
from rupost_bot.storage import InstanceLock

from .test_telegram import RecordingSession


@pytest.fixture
async def runtime(settings, store):
    bot = SimpleNamespace(me=AsyncMock())
    value = Service(settings, store, bot, reader=SimpleNamespace(close=lambda: None))
    yield bot, value
    await value.close()


async def test_duplicate_polling_stops_all_workers(runtime):
    bot, service = runtime
    method = GetUpdates()
    request = AsyncMock(side_effect=TelegramConflictError(method=method, message="synthetic"))
    with pytest.raises(TelegramConflictError):
        await guard_api(service, request, bot, method)
    assert service.stopped.is_set() and service.thread_stop.is_set()
    assert service.telegram_fatal


async def test_polling_network_status_and_recovery(runtime):
    bot, service = runtime
    method = GetUpdates()
    request = AsyncMock(side_effect=TelegramNetworkError(method=method, message="synthetic"))
    with pytest.raises(TelegramNetworkError):
        await guard_api(service, request, bot, method)
    assert not service.telegram_fatal
    assert "недоступна" in service.updates_state
    await guard_api(service, AsyncMock(return_value=[]), bot, method)
    assert service.updates_state == "работает"


async def test_startup_network_failure_retries(runtime):
    bot, service = runtime
    bot.me.side_effect = [TelegramNetworkError(method=GetMe(), message="synthetic"), object()]
    service.wait_stop = AsyncMock()
    await wait_for_telegram(bot, service)
    assert bot.me.await_count == 2
    service.wait_stop.assert_awaited_once()


def test_third_party_payloads_do_not_reach_logs(settings, capsys):
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    name = logging.getLogger("aiogram")
    saved_library = name.handlers[:], name.propagate
    try:
        configure_logging(settings)
        logging.getLogger("aiogram.event").error("private email body %s", settings.bot_token)
        logging.getLogger("rupost_bot.test").error("Connection failed: %s", settings.email_pass)
        output = capsys.readouterr().err
        assert "private email body" not in output
        assert settings.bot_token not in output and settings.email_pass not in output
        assert "Connection failed" in output
        file_text = settings.log_path.read_text(encoding="utf-8")
        assert "Connection failed" in file_text
        assert "private email body" not in file_text
        assert settings.email_pass not in file_text and settings.bot_token not in file_text
        assert "+00:00" in file_text
    finally:
        for handler in root.handlers:
            if handler not in saved_handlers:
                handler.close()
        root.handlers, root.level = saved_handlers, saved_level
        name.handlers, name.propagate = saved_library


async def test_runtime_supervision_closes_workers_session_and_lock(settings, monkeypatch):
    import rupost_bot.__main__ as cli

    session = RecordingSession()
    session.close = AsyncMock()
    made = []

    def factory(config, store, bot):
        reader = SimpleNamespace(
            connect=lambda: None,
            snapshot=lambda: (1, 10),
            fetch_since=lambda cursor: (cursor, [], False),
            wait=lambda event: event.wait(0.01),
            close=lambda: None,
            can_idle=False,
        )
        value = Service(config, store, bot, reader=reader)
        made.append(value)
        return value

    async def poll(*args, **kwargs):
        await asyncio.sleep(0.02)

    monkeypatch.setattr(cli, "AiohttpSession", lambda **kwargs: session)
    monkeypatch.setattr(cli, "Service", factory)
    monkeypatch.setattr(cli, "make_dispatcher", lambda value: SimpleNamespace(start_polling=poll))
    await cli.run(settings)
    assert made[0].executor._shutdown
    assert made[0].stopped.is_set() and made[0].thread_stop.is_set()
    session.close.assert_awaited_once()
    with InstanceLock(settings.data_path):
        pass
