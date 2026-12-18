import logging
from pathlib import Path

from rupost_bot.__main__ import PrivateRotatingFileHandler, SafeFormatter


def test_rotation_is_bounded_and_redacts_every_file(settings):
    handler = PrivateRotatingFileHandler(
        settings.log_path,
        maxBytes=250,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(SafeFormatter((settings.email_pass, settings.bot_token)))
    try:
        for i in range(30):
            handler.emit(
                logging.LogRecord(
                    "test",
                    logging.WARNING,
                    __file__,
                    1,
                    "event=%s token=%s pass=%s",
                    (i, settings.bot_token, settings.email_pass),
                    None,
                )
            )
    finally:
        handler.close()
    files = list(settings.log_path.parent.glob("bot.log*"))
    assert len(files) == 4
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert settings.email_pass not in text and settings.bot_token not in text
        assert "<redacted>" in text
        assert path.stat().st_size <= 250


def test_log_write_failure_does_not_dump_record_or_exception(settings, monkeypatch, capsys):
    handler = PrivateRotatingFileHandler(settings.log_path, encoding="utf-8")
    handler.setFormatter(SafeFormatter((settings.email_pass,)))

    def fail(*args):
        raise OSError("sensitive error details")

    monkeypatch.setattr(handler.stream, "write", fail)
    try:
        handler.emit(
            logging.LogRecord(
                "test",
                logging.ERROR,
                __file__,
                1,
                "pass=%s",
                (settings.email_pass,),
                None,
            )
        )
    finally:
        handler.close()
    output = capsys.readouterr().err
    assert "Could not write diagnostic log" in output
    assert settings.email_pass not in output and "sensitive error details" not in output


def test_log_path_rejects_credentials_and_database_paths(settings):
    import pytest

    from rupost_bot.config import ConfigError, Settings

    from .conftest import FAKE_ENV

    for path in (".env", "", "state.sqlite3"):
        with pytest.raises(ConfigError, match="LOG_PATH"):
            Settings.from_env({**FAKE_ENV, "LOG_PATH": path})
    same = str(Path(settings.log_path))
    with pytest.raises(ConfigError, match="LOG_PATH"):
        Settings.from_env({**FAKE_ENV, "LOG_PATH": same, "DATA_PATH": same})
