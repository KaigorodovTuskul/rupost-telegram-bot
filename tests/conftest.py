"""All test data are synthetic. Block external sockets and real dotenv reads."""

import builtins
import io
import ipaddress
import os
import socket
from pathlib import Path

import pytest

from rupost_bot.config import Settings
from rupost_bot.storage import Store

FAKE_ENV = {
    "IMAP_SERVER": "imap.example.invalid",
    "EMAIL_USER": "test@example.invalid",
    "EMAIL_PASS": "synthetic-password-for-tests",
    "BOT_TOKEN": "123456789:" + "A" * 35,
    "USER_CHAT_ID": "12345",
}


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    # Do not inherit live application credentials from the invoking shell.
    for key in (
        "IMAP_SERVER",
        "EMAIL_USER",
        "EMAIL_PASS",
        "BOT_TOKEN",
        "USER_CHAT_ID",
        "IMAP_CA_FILE",
        "UV_ENV_FILE",
        "IMAP_PORT",
        "IMAP_FOLDER",
        "DATA_PATH",
        "LOG_PATH",
        "USE_IDLE",
        "POLL_INTERVAL_SECONDS",
        "IDLE_RENEW_SECONDS",
        "SOCKET_TIMEOUT_SECONDS",
        "SMTP_SERVER",
        "OUTGOING_ENABLED",
        "SMTP_PORT",
        "SMTP_SECURITY",
        "SMTP_USER",
        "SMTP_PASS",
        "SMTP_FROM",
        "SMTP_CA_FILE",
        "SMTP_SENT_FOLDER",
        "MAX_ATTACHMENT_MB",
        "MAX_EMAIL_MB",
    ):
        monkeypatch.delenv(key, raising=False)

    def guard_open(original):
        def guarded(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                path = Path(os.fsdecode(file))
                if path.name == ".env" or path.name.startswith(".env."):
                    if path.name != ".env.example":
                        raise AssertionError("Tests must not open dotenv files")
            return original(file, *args, **kwargs)

        return guarded

    monkeypatch.setattr(builtins, "open", guard_open(builtins.open))
    monkeypatch.setattr(io, "open", guard_open(io.open))
    monkeypatch.setattr(os, "open", guard_open(os.open))

    def loopback(host):
        if isinstance(host, bytes):
            host = host.decode()
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return host == "localhost"

    original_connect = socket.socket.connect
    original_lookup = socket.getaddrinfo

    def connect(sock, address):
        if isinstance(address, tuple) and not loopback(address[0]):
            raise AssertionError("External network is forbidden in tests")
        return original_connect(sock, address)

    def lookup(host, *args, **kwargs):
        if host is not None and not loopback(host):
            raise AssertionError("External DNS is forbidden in tests")
        return original_lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)


@pytest.fixture
def settings(tmp_path):
    return Settings.from_env(
        {
            **FAKE_ENV,
            "DATA_PATH": str(tmp_path / "state.sqlite3"),
            "LOG_PATH": str(tmp_path / "bot.log"),
        }
    )


@pytest.fixture
def store(settings):
    value = Store(settings.data_path)
    yield value
    value.close()
