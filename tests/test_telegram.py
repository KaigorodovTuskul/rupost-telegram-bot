from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, GetFile, GetMe, SendDocument, SendMessage
from aiogram.types import Chat, File, Message, Update, User

from rupost_bot.service import Service
from rupost_bot.telegram import make_dispatcher


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests = []
        self.files = {}

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - BaseSession API
        self.requests.append(method)
        if isinstance(method, GetMe):
            return User(id=123456789, is_bot=True, first_name="Synthetic", username="test_bot")
        if isinstance(method, GetFile):
            return File(
                file_id=method.file_id,
                file_unique_id="synthetic-unique",
                file_size=len(self.files[method.file_id]),
                file_path=method.file_id,
            )
        if isinstance(method, (SendMessage, SendDocument)):
            return Message(
                message_id=len(self.requests),
                date=datetime.now(UTC),
                chat=Chat(id=method.chat_id, type="private"),
                text=getattr(method, "text", None) or getattr(method, "caption", None),
            )
        if isinstance(method, AnswerCallbackQuery):
            return True
        raise AssertionError(f"Unexpected API method: {type(method).__name__}")

    async def stream_content(self, url, *args, **kwargs):
        payload = self.files[url.rsplit("/", 1)[-1]]
        for offset in range(0, len(payload), 1024):
            yield payload[offset : offset + 1024]


def update(user=12345, chat=12345, kind="private", text="/status", callback=False, file=False):
    message = {
        "message_id": 1,
        "date": 1700000000,
        "from": {"id": user, "is_bot": False, "first_name": "Synthetic"},
        "chat": {"id": chat, "type": kind},
    }
    if file:
        message["document"] = {"file_id": "fake", "file_unique_id": "fake-unique"}
    else:
        message["text"] = text
    if callback:
        return Update.model_validate(
            {
                "update_id": 1,
                "callback_query": {
                    "id": "fake-callback",
                    "from": message["from"],
                    "message": message,
                    "chat_instance": "fake-chat",
                    "data": "anything",
                },
            }
        )
    return Update.model_validate({"update_id": 1, "message": message})


@pytest.fixture
async def interface(settings, store):
    session = RecordingSession()
    bot = Bot(settings.bot_token, session=session)
    service = Service(settings, store, bot, reader=SimpleNamespace(close=lambda: None))
    store.ensure_epoch(service.account, 1, 10)
    yield make_dispatcher(service), bot, session, service
    await service.close()
    await bot.session.close()


@pytest.mark.parametrize(
    "event",
    [
        update(user=999),
        update(user=999, callback=True),
        update(user=999, file=True),
        update(chat=-100, kind="group"),
        update(chat=-100, kind="group", callback=True),
        update(chat=999),
    ],
)
async def test_unauthorized_updates_never_call_telegram_or_modify_state(interface, event):
    dp, bot, session, service = interface
    await dp.feed_update(bot, event)
    assert session.requests == []
    assert not service.store.paused(service.account)


async def test_owner_commands_pause_resume_and_status(interface):
    dp, bot, session, service = interface
    await dp.feed_update(bot, update(text="/pause"))
    assert service.store.paused(service.account)
    await dp.feed_update(bot, update(text="/status"))
    assert "В очереди:" in session.requests[-1].text
    await dp.feed_update(bot, update(text="/resume"))
    assert not service.store.paused(service.account)
    await dp.feed_update(bot, update(text="/start"))
    assert "/status" in session.requests[-1].text


async def test_owner_callback_is_acknowledged(interface):
    dp, bot, session, _ = interface
    await dp.feed_update(bot, update(callback=True))
    assert isinstance(session.requests[-1], AnswerCallbackQuery)
