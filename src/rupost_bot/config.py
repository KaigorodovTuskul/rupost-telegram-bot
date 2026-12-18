"""Read explicit process configuration; never search for dotenv files."""

import hashlib
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    """A safe error containing setting names, never supplied values."""


@dataclass(frozen=True, slots=True)
class Settings:
    imap_server: str
    email_user: str = field(repr=False)
    email_pass: str = field(repr=False)
    bot_token: str = field(repr=False)
    user_chat_id: int
    imap_port: int = 993
    imap_folder: str = "INBOX"
    data_path: Path = Path("data/state.sqlite3")
    log_path: Path = Path("data/bot.log")
    use_idle: bool = True
    poll_interval: float = 90
    idle_renew: float = 1200
    socket_timeout: float = 20
    ca_file: str | None = None
    outgoing_enabled: bool = False
    smtp_server: str | None = None
    smtp_port: int = 465
    smtp_security: str = "ssl"
    smtp_user: str | None = field(default=None, repr=False)
    smtp_pass: str | None = field(default=None, repr=False)
    smtp_from: str | None = field(default=None, repr=False)
    smtp_ca_file: str | None = None
    smtp_sent_folder: str | None = None
    max_attachment_bytes: int = 10 * 1024 * 1024
    max_email_bytes: int = 10 * 1024 * 1024

    @property
    def can_send(self) -> bool:
        return self.outgoing_enabled and bool(self.smtp_server)

    @property
    def account_key(self) -> str:
        # Namespace delivery state by mailbox AND destination, not by password.
        parts = (
            self.imap_server,
            str(self.imap_port),
            self.email_user,
            self.imap_folder,
            str(self.user_chat_id),
        )
        return hashlib.sha256("\0".join(parts).encode()).hexdigest()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env

        def required(name: str) -> str:
            value = env.get(name, "")
            if not value.strip():
                raise ConfigError(f"Не задана настройка {name}")
            return value

        def number(name: str, default: str, maximum: float) -> float:
            try:
                value = float(env.get(name, default))
            except ValueError:
                raise ConfigError(f"Настройка {name} должна быть числом") from None
            if not math.isfinite(value) or not 0 < value <= maximum:
                raise ConfigError(f"Настройка {name} вне допустимого диапазона")
            return value

        def integer(name: str, default: str, maximum: int) -> int:
            try:
                value = int(env.get(name, default))
            except ValueError:
                raise ConfigError(f"Настройка {name} должна быть целым числом") from None
            if not 0 < value <= maximum:
                raise ConfigError(f"Настройка {name} вне допустимого диапазона")
            return value

        idle = env.get("USE_IDLE", "true").lower().strip()
        if idle not in {"true", "false"}:
            raise ConfigError("USE_IDLE должна быть true или false")
        outgoing = env.get("OUTGOING_ENABLED", "false").lower().strip()
        if outgoing not in {"true", "false"}:
            raise ConfigError("OUTGOING_ENABLED должна быть true или false")
        token = required("BOT_TOKEN")
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
            raise ConfigError("Некорректный формат BOT_TOKEN")
        owner = required("USER_CHAT_ID")
        folder = env.get("IMAP_FOLDER", "INBOX").strip()
        path = env.get("DATA_PATH", "data/state.sqlite3").strip()
        log_path = env.get("LOG_PATH", "data/bot.log").strip()
        if not folder or not path:
            raise ConfigError("IMAP_FOLDER и DATA_PATH не могут быть пустыми")
        if not log_path or Path(log_path).suffix.lower() != ".log":
            raise ConfigError("LOG_PATH должен указывать на файл с расширением .log")
        if Path(log_path).resolve() == Path(path).resolve():
            raise ConfigError("LOG_PATH и DATA_PATH должны отличаться")
        smtp_security = env.get("SMTP_SECURITY", "ssl").strip().lower()
        if smtp_security not in {"ssl", "starttls"}:
            raise ConfigError("SMTP_SECURITY должна быть ssl или starttls")
        return cls(
            imap_server=required("IMAP_SERVER").strip(),
            email_user=required("EMAIL_USER").strip(),
            email_pass=required("EMAIL_PASS"),
            bot_token=token,
            user_chat_id=integer("USER_CHAT_ID", owner, 2**52),
            imap_port=integer("IMAP_PORT", "993", 65535),
            imap_folder=folder,
            data_path=Path(path),
            log_path=Path(log_path),
            use_idle=idle == "true",
            poll_interval=number("POLL_INTERVAL_SECONDS", "90", 86400),
            idle_renew=number("IDLE_RENEW_SECONDS", "1200", 1740),
            socket_timeout=number("SOCKET_TIMEOUT_SECONDS", "20", 120),
            ca_file=env.get("IMAP_CA_FILE") or None,
            outgoing_enabled=outgoing == "true",
            smtp_server=env.get("SMTP_SERVER", "").strip() or None,
            smtp_port=integer("SMTP_PORT", "465" if smtp_security == "ssl" else "587", 65535),
            smtp_security=smtp_security,
            smtp_user=env.get("SMTP_USER") or None,
            smtp_pass=env.get("SMTP_PASS") or None,
            smtp_from=env.get("SMTP_FROM") or None,
            smtp_ca_file=env.get("SMTP_CA_FILE") or None,
            smtp_sent_folder=env.get("SMTP_SENT_FOLDER") or None,
            max_attachment_bytes=integer("MAX_ATTACHMENT_MB", "10", 10) * 1024 * 1024,
            max_email_bytes=integer("MAX_EMAIL_MB", "10", 50) * 1024 * 1024,
        )
