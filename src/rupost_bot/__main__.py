"""CLI entry point. No dotenv discovery and no network access on import."""

import argparse
import asyncio
import logging
import os
import re
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramConflictError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.methods import GetUpdates

from .config import ConfigError, Settings
from .service import DeliveryConfigurationError, Service, retry_delay
from .storage import InstanceLock, Store
from .telegram import make_dispatcher

log = logging.getLogger(__name__)


class SafeFormatter(logging.Formatter):
    def __init__(self, secrets: tuple[str, ...]):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        self.secrets = sorted((s for s in secrets if s), key=len, reverse=True)

    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")

    def format(self, record):
        result = super().format(record)
        for secret in self.secrets:
            result = result.replace(secret, "<redacted>")
        return re.sub(r"\b[0-9]{5,}:[A-Za-z0-9_-]{20,}\b", "<redacted-token>", result)


class PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        stream = super()._open()
        try:
            if os.name != "nt":
                os.chmod(self.baseFilename, 0o600)
        except OSError:
            stream.close()
            raise
        return stream

    def handleError(self, record):
        # logging's default fallback can dump the unformatted message and arguments.
        sys.stderr.write("Could not write diagnostic log; check disk space and file permissions.\n")


def configure_logging(settings: Settings) -> None:
    formatter = SafeFormatter(
        (
            settings.bot_token,
            settings.email_pass,
            settings.email_user,
            settings.imap_server,
            settings.smtp_pass or "",
            settings.smtp_user or "",
            settings.smtp_server or "",
        )
    )
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    settings.log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    logfile = PrivateRotatingFileHandler(
        settings.log_path,
        maxBytes=1024 * 1024,
        backupCount=3,
        encoding="utf-8",
        errors="backslashreplace",
    )
    logfile.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[console, logfile], force=True)
    for name in ("aiogram", "aiohttp", "imapclient"):
        library_log = logging.getLogger(name)
        library_log.handlers = [logging.NullHandler()]
        library_log.propagate = False


async def guard_api(service: Service, make_request, bot, method):
    """Surface fatal polling errors which aiogram would otherwise keep retrying."""
    try:
        result = await make_request(bot, method)
    except (TelegramUnauthorizedError, TelegramConflictError):
        service.fail_telegram()
        raise
    except TelegramForbiddenError:
        # A callback may expire; stopping is needed only for private-chat delivery.
        if getattr(method, "chat_id", None) == service.settings.user_chat_id:
            service.fail_telegram()
        raise
    except (TelegramNetworkError, TelegramServerError, OSError, TimeoutError):
        if isinstance(method, GetUpdates):
            service.updates_state = "сеть недоступна; повторное подключение"
        raise
    if isinstance(method, GetUpdates):
        service.updates_state = "работает"
    return result


async def wait_for_telegram(bot: Bot, service: Service) -> None:
    attempt = 0
    while not service.stopped.is_set():
        try:
            await bot.me()
            return
        except (TelegramNetworkError, TelegramServerError, OSError, TimeoutError):
            log.warning("Telegram unavailable at startup; retry scheduled")
            await service.wait_stop(retry_delay(attempt))
            attempt += 1


async def run(settings: Settings) -> None:
    with InstanceLock(settings.data_path):
        store = Store(settings.data_path)
        bot = Bot(settings.bot_token, session=AiohttpSession(timeout=30))
        service = Service(settings, store, bot)

        async def middleware(make_request, bot, method):
            return await guard_api(service, make_request, bot, method)

        bot.session.middleware(middleware)
        tasks = []
        try:
            await wait_for_telegram(bot, service)
            if service.telegram_fatal:
                raise DeliveryConfigurationError()
            dp = make_dispatcher(service)
            tasks = [
                asyncio.create_task(service.watch(), name="imap-watch"),
                asyncio.create_task(service.deliver(), name="outbox-delivery"),
                asyncio.create_task(
                    dp.start_polling(
                        bot,
                        handle_as_tasks=False,
                        close_bot_session=False,
                        allowed_updates=["message", "callback_query"],
                    ),
                    name="telegram-polling",
                ),
            ]
            log.info("Notification service started")
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if service.telegram_fatal:
                raise DeliveryConfigurationError()
        finally:
            service.stopped.set()
            service.thread_stop.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await service.close()
            finally:
                store.close()
                await bot.session.close()
            log.info("Notification service stopped")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Уведомления RuPost в личном Telegram-чате")
    parser.add_argument(
        "--check-config", action="store_true", help="проверить настройки без подключения к сервисам"
    )
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env()
    except ConfigError as error:
        print(str(error), file=sys.stderr)
        return 2
    if args.check_config:
        print("Конфигурация корректна. Сетевые подключения не выполнялись.")
        print(
            "Исходящая почта: включена; доступность SMTP не проверялась."
            if settings.can_send
            else "Исходящая почта: недоступна; SMTP не настроен."
            if settings.outgoing_enabled
            else "Исходящая почта: отключена."
        )
        return 0
    try:
        configure_logging(settings)
    except OSError:
        print("Не удалось открыть LOG_PATH. Проверьте путь и права доступа.", file=sys.stderr)
        return 2
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        return 0
    except (TelegramUnauthorizedError, DeliveryConfigurationError):
        log.error("Telegram rejected configuration; check token and private-chat access")
        return 1
    except Exception as error:
        log.error("Service stopped after an error (%s)", type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
