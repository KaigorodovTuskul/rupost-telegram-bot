import logging
from dataclasses import replace

import pytest

from rupost_bot.__main__ import SafeFormatter, main
from rupost_bot.config import ConfigError, Settings

from .conftest import FAKE_ENV


@pytest.mark.parametrize("key", FAKE_ENV)
def test_missing_setting_is_safe(key):
    env = dict(FAKE_ENV)
    env.pop(key)
    with pytest.raises(ConfigError) as error:
        Settings.from_env(env)
    assert key in str(error.value)
    assert FAKE_ENV["EMAIL_PASS"] not in str(error.value)
    assert FAKE_ENV["BOT_TOKEN"] not in str(error.value)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("USER_CHAT_ID", "-1"),
        ("USER_CHAT_ID", "abc"),
        ("IMAP_PORT", "0"),
        ("POLL_INTERVAL_SECONDS", "nan"),
        ("POLL_INTERVAL_SECONDS", "inf"),
        ("IDLE_RENEW_SECONDS", "1800"),
        ("SOCKET_TIMEOUT_SECONDS", "0"),
        ("USE_IDLE", "sometimes"),
        ("OUTGOING_ENABLED", "sometimes"),
        ("BOT_TOKEN", "bad-secret-token"),
    ],
)
def test_invalid_settings_rejected_without_values(key, value):
    with pytest.raises(ConfigError) as error:
        Settings.from_env({**FAKE_ENV, key: value})
    assert key in str(error.value)
    assert "bad-secret-token" not in str(error.value)


def test_repr_hides_credentials_and_password_change_keeps_cursor_namespace(settings):
    assert settings.email_pass not in repr(settings)
    assert settings.bot_token not in repr(settings)
    assert settings.email_user not in repr(settings)
    assert replace(settings, email_pass="rotated").account_key == settings.account_key
    assert replace(settings, user_chat_id=999).account_key != settings.account_key


def test_cli_check_config_no_secrets_no_network(monkeypatch, capsys):
    for key, value in FAKE_ENV.items():
        monkeypatch.setenv(key, value)
    assert main(["--check-config"]) == 0
    output = capsys.readouterr()
    assert "Сетевые подключения не выполнялись" in output.out
    assert FAKE_ENV["EMAIL_PASS"] not in output.out + output.err


def test_cli_missing_config_does_not_discover_project_env(capsys):
    # The test fixture rejects opening the actual project .env.
    assert main(["--check-config"]) == 2
    assert "BOT_TOKEN" in capsys.readouterr().err


def test_log_formatter_redacts_secrets(settings):
    formatter = SafeFormatter((settings.email_pass, settings.bot_token))
    record = logging.LogRecord(
        "test",
        logging.ERROR,
        __file__,
        1,
        "Failed URL: /bot%s password=%s",
        (settings.bot_token, settings.email_pass),
        None,
    )
    text = formatter.format(record)
    assert settings.bot_token not in text
    assert settings.email_pass not in text
    assert "<redacted>" in text


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, False),
        ({"SMTP_SERVER": "smtp.example.invalid"}, False),
        ({"OUTGOING_ENABLED": "true"}, False),
        ({"OUTGOING_ENABLED": "true", "SMTP_SERVER": "smtp.example.invalid"}, True),
    ],
)
def test_outgoing_requires_explicit_opt_in_and_server(extra, expected):
    assert Settings.from_env({**FAKE_ENV, **extra}).can_send is expected
