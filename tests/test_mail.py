import ssl
import threading
from unittest.mock import Mock

import pytest
from imapclient.exceptions import IMAPClientError, LoginError

from rupost_bot.mail import (
    HEADER_FIELDS,
    IdleEmptyPollError,
    MailAuthError,
    MailReader,
    notification,
)


class FakeIMAP:
    def __init__(self):
        self.calls = []
        self.uids = [10]
        self.idling = False
        self.supports_idle = True
        self.epoch = 1
        self.headers = {10: b"Subject: Old\r\n\r\n"}

    def login(self, user, password):
        self.calls.append("login")

    def has_capability(self, capability):
        assert capability == "IDLE"
        return self.supports_idle

    def select_folder(self, name, readonly):
        assert readonly is True
        assert not self.idling
        return {b"UIDVALIDITY": self.epoch, b"UIDNEXT": max(self.uids, default=0) + 1}

    def search(self, criteria):
        assert not self.idling
        self.calls.append(("search", criteria))
        # Return the final UID even for an empty n:* range, like a real server can.
        start = int(criteria[1].split(":")[0])
        return [uid for uid in self.uids if uid >= min(start, max(self.uids, default=start))]

    def fetch(self, uids, fields):
        assert fields == [HEADER_FIELDS]
        assert not self.idling
        return {
            uid: {b"BODY[HEADER.FIELDS (FROM SUBJECT DATE TO MESSAGE-ID)]": self.headers[uid]}
            for uid in uids
            if uid in self.headers
        }

    def idle(self):
        assert not self.idling
        self.idling = True
        self.calls.append("idle")

    def idle_check(self, timeout):
        assert self.idling
        self.calls.append("idle_check")
        return [(11, b"EXISTS")]

    def idle_done(self):
        self.calls.append("done")
        self.idling = False

    def shutdown(self):
        self.calls.append("shutdown")


def reader_for(settings, client):
    factory = Mock(return_value=client)
    reader = MailReader(settings, factory=factory)
    reader.connect()
    return reader, factory


def test_tls_readonly_uid_headers_and_no_seen_filter(settings):
    client = FakeIMAP()
    reader, factory = reader_for(settings, client)
    assert factory.call_args.kwargs["ssl_context"].verify_mode == ssl.CERT_REQUIRED
    assert factory.call_args.kwargs["ssl_context"].check_hostname
    assert reader.snapshot() == (1, 10)
    assert reader.fetch_since(10) == (10, [], False)
    client.uids += [11, 12]
    client.headers[11] = b"Subject: New already read elsewhere\r\n\r\n"
    client.headers[12] = b"Subject: Another\r\n\r\n"
    cursor, messages, more = reader.fetch_since(10)
    assert cursor == 12 and len(messages) == 2 and not more
    criteria = [call[1] for call in client.calls if isinstance(call, tuple)][-1]
    assert criteria == ["UID", "11:*"]
    assert "UNSEEN" not in criteria and "ON" not in criteria
    reader.close()


def test_batch_limit_and_expunged_message(settings):
    client = FakeIMAP()
    reader, _ = reader_for(settings, client)
    client.uids = list(range(1, 102))
    client.headers = {uid: b"Subject: sample\r\n\r\n" for uid in client.uids if uid != 1}
    cursor, messages, more = reader.fetch_since(0)
    assert cursor == 50 and len(messages) == 49 and more


def test_idle_done_before_next_search(settings):
    client = FakeIMAP()
    reader, _ = reader_for(settings, client)
    reader.wait(threading.Event())
    reader.snapshot()
    reader.fetch_since(10)
    assert (
        client.calls.index("idle") < client.calls.index("idle_check") < client.calls.index("done")
    )


def test_idle_reconciliation_bounds_missed_wakeup(settings, monkeypatch):
    client = FakeIMAP()
    reader, _ = reader_for(settings, client)
    clock = iter([0, settings.poll_interval])
    monkeypatch.setattr("rupost_bot.mail.time.monotonic", lambda: next(clock))
    reader.wait(threading.Event())
    assert "done" in client.calls
    assert "idle_check" not in client.calls


def test_empty_early_idle_poll_does_not_spin_until_renewal(settings, monkeypatch, caplog):
    client = FakeIMAP()
    reader, _ = reader_for(settings, client)
    client.idle_check = Mock(return_value=[])
    monkeypatch.setattr("rupost_bot.mail.time.monotonic", lambda: 0)
    with pytest.raises(IdleEmptyPollError):
        reader.wait(threading.Event())
    assert client.idle_check.call_count == 1
    assert "done" in client.calls
    assert reader.operation == "idle_check"
    assert "primary failure (IdleEmptyPollError)" in caplog.text
    assert "check_timeout=1.000s check_elapsed=0.000s" in caplog.text


@pytest.mark.parametrize("primary_type", [OSError, IdleEmptyPollError])
def test_primary_idle_error_survives_cleanup_failure(settings, caplog, primary_type):
    client = FakeIMAP()
    reader, _ = reader_for(settings, client)
    primary = primary_type(104, "private primary response")
    secondary = ssl.SSLEOFError(8, "private cleanup response")
    client.idle_check = Mock(side_effect=primary)
    client.idle_done = Mock(side_effect=secondary)
    with pytest.raises(OSError) as caught:
        reader.wait(threading.Event())
    assert caught.value is primary
    assert reader.operation == "idle_check"
    client.idle_done.assert_called_once()
    assert caplog.text.index(f"primary failure ({type(primary).__name__})") < caplog.text.index(
        "cleanup failure (SSLEOFError)"
    )
    assert "primary_phase=idle_check" in caplog.text
    assert "private primary response" not in caplog.text
    assert "private cleanup response" not in caplog.text


def test_primary_idle_error_logged_before_cleanup_even_if_cleanup_succeeds(settings, caplog):
    client = FakeIMAP()
    reader, _ = reader_for(settings, client)
    primary = ssl.SSLEOFError(8, "private response")

    def done():
        assert "primary failure (SSLEOFError)" in caplog.text
        client.idling = False

    client.idle_check = Mock(side_effect=primary)
    client.idle_done = done
    with pytest.raises(ssl.SSLEOFError) as caught:
        reader.wait(threading.Event())
    assert caught.value is primary
    assert reader.operation == "idle_check"
    assert "cleanup failure" not in caplog.text
    assert "private response" not in caplog.text


def test_cleanup_only_failure_stays_the_primary_reason(settings, caplog):
    client = FakeIMAP()
    reader, _ = reader_for(settings, client)
    secondary = ssl.SSLEOFError(8, "private cleanup response")
    client.idle_done = Mock(side_effect=secondary)
    with pytest.raises(ssl.SSLEOFError) as caught:
        reader.wait(threading.Event())
    assert caught.value is secondary
    assert reader.operation == "idle_done"
    assert "primary failure" not in caplog.text


def test_advertised_but_broken_idle_falls_back_after_reconnect(settings):
    client = FakeIMAP()
    reader, _ = reader_for(settings, client)
    client.idle = Mock(side_effect=IMAPClientError("sensitive server response"))
    with pytest.raises(IMAPClientError):
        reader.wait(threading.Event())
    reader.connect()
    assert not reader.can_idle
    event = threading.Event()
    reader.wake.set()
    reader.wait(event)
    assert not reader.wake.is_set()


def test_polling_when_no_idle_capability(settings):
    client = FakeIMAP()
    client.supports_idle = False
    reader, _ = reader_for(settings, client)
    event = threading.Event()
    reader.wake.set()
    reader.wait(event)
    assert not reader.can_idle
    assert not reader.wake.is_set()


def test_bad_credentials_close_socket_without_exposing_server_text(settings):
    client = FakeIMAP()
    client.login = Mock(side_effect=LoginError("secret password in response"))
    reader = MailReader(settings, factory=Mock(return_value=client))
    with pytest.raises(MailAuthError) as error:
        reader.connect()
    assert "secret" not in str(error.value)
    assert reader.client is None and "shutdown" in client.calls


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"Subject: =?bad-codec?b?YWJj?=\r\n\r\n",
        b"not a header\xff\r\n\r\n",
        b"From: \xff\r\n\r\n",
    ],
)
def test_malformed_or_missing_headers_are_not_fatal(raw):
    result = notification(raw, "test@example.invalid")
    assert "Ящик:" in result and "Тема:" in result


def test_unicode_folded_headers_and_message_size():
    raw = (
        b"Subject: =?UTF-8?B?0J/RgNC40LLQtdGC?=\r\n"
        b" =?UTF-8?B?INC80LjRgA==?=\r\nFrom: Alice <alice@example.invalid>\r\n\r\n"
    )
    assert "Привет мир" in notification(raw, "test@example.invalid")
    huge = notification(b"Subject: " + b"x" * 20000 + b"\r\n\r\n", "test@example.invalid")
    assert len(huge.encode("utf-16-le")) // 2 < 4096
