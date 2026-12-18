import smtplib
import ssl
import time
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from unittest.mock import Mock

import pytest

from rupost_bot.compose import Composer
from rupost_bot.content import ActionError, Attachment, parse_message
from rupost_bot.smtp import SMTPTransport, SubmissionRejected, SubmissionUnknown, build_message

from .test_content import sample_mail


def new_draft():
    composer = Composer(10 * 1024 * 1024)
    draft = composer.create("new")
    composer.consume("to@example.invalid")
    composer.consume("Тестовая тема")
    composer.consume("Тестовый текст")
    return composer, draft


class FakeSMTP:
    def __init__(self):
        self.steps = []
        self.esmtp_features = {"size": "10485760"}
        self.data_started = False
        self.error = None
        self.refused = {}
        self.wire = None

    def ehlo(self):
        self.steps.append("ehlo")

    def starttls(self, context):
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        self.steps.append("starttls")

    def login(self, user, password):
        self.steps.append("login")

    def sendmail(self, sender, recipients, raw):
        self.steps.append("sendmail")
        self.data_started = True
        if self.error:
            raise self.error
        self.wire = raw
        self.recipients = recipients
        return self.refused

    def close(self):
        self.steps.append("close")


def test_new_reply_forward_and_cc_headers(settings):
    composer, draft = new_draft()
    draft.phase = "cc"
    composer.consume("copy@example.invalid, to@example.invalid")
    _, wire, recipients = build_message(settings, draft, [])
    parsed = BytesParser(policy=policy.default).parsebytes(wire)
    assert str(parsed["Cc"]) == "copy@example.invalid, to@example.invalid"
    assert recipients == ["to@example.invalid", "copy@example.invalid"]
    assert parsed["In-Reply-To"] is None
    composer.discard()
    source = parse_message(sample_mail().as_bytes())
    reply = composer.create("reply", source)
    composer.consume("Ответ")
    msg, _, recipients = build_message(settings, reply, [])
    assert recipients == ["reply@example.invalid"]
    assert msg["In-Reply-To"] == "<original@example.invalid>"
    assert "<parent@example.invalid>" in msg["References"]
    composer.discard()
    forward = composer.create("forward", source)
    composer.consume("forward@example.invalid")
    msg, wire, _ = build_message(settings, forward, forward.original_files())
    assert msg["In-Reply-To"] is None
    assert "Полный текст" in msg.get_body(preferencelist=("plain",)).get_content()
    assert len(list(msg.iter_attachments())) == 2
    assert b"Content-Disposition: attachment" in wire


def test_draft_expires_and_cannot_be_replaced_implicitly():
    composer, draft = new_draft()
    with pytest.raises(ActionError, match="Уже есть"):
        composer.create("new")
    draft.expires = time.monotonic() - 1
    with pytest.raises(ActionError, match="истёк"):
        composer.get(draft.id)
    assert composer.create("new").id != draft.id


def test_files_blocking_and_sending_draft_cannot_be_edited():
    composer, draft = new_draft()
    with pytest.raises(ActionError):
        composer.add_file("synthetic", "test.sql", 1)
    composer.add_file("synthetic", "test.zip", 100)
    draft.sending = True
    with pytest.raises(ActionError):
        composer.consume("new text")
    with pytest.raises(ActionError):
        composer.discard()


def test_mime_size_checked_after_base64_and_crlf_injection_rejected(settings):
    _, draft = new_draft()
    small = replace(settings, max_email_bytes=1500)
    with pytest.raises(ActionError, match="MIME"):
        build_message(small, draft, [Attachment("test.zip", "application/zip", b"a" * 1000)])
    draft.subject = "subject\r\nBcc: attacker@example.invalid"
    with pytest.raises(ActionError):
        build_message(settings, draft, [])


def test_starttls_precedes_auth_and_ssl_context_is_verified(settings):
    client = FakeSMTP()
    factory = Mock(return_value=client)
    transport = SMTPTransport(
        replace(
            settings, smtp_server="smtp.example.invalid", smtp_security="starttls", smtp_port=587
        ),
        tls_factory=factory,
    )
    assert transport.send("from@example.invalid", ["to@example.invalid"], b"message") == []
    assert client.steps == ["ehlo", "starttls", "ehlo", "login", "sendmail", "close"]
    ssl_client = FakeSMTP()
    ssl_factory = Mock(return_value=ssl_client)
    transport = SMTPTransport(
        replace(settings, smtp_server="smtp.example.invalid"), ssl_factory=ssl_factory
    )
    transport.send("from@example.invalid", ["to@example.invalid"], b"message")
    assert ssl_factory.call_args.kwargs["context"].check_hostname


def test_failed_starttls_never_sends_credentials(settings):
    client = FakeSMTP()
    client.starttls = Mock(side_effect=smtplib.SMTPNotSupportedError("private response"))
    transport = SMTPTransport(
        replace(settings, smtp_server="smtp.example.invalid", smtp_security="starttls"),
        tls_factory=Mock(return_value=client),
    )
    with pytest.raises(ActionError) as error:
        transport.send("from@example.invalid", ["to@example.invalid"], b"message")
    assert "login" not in client.steps
    assert "private response" not in str(error.value)


def test_server_size_prevents_data(settings):
    client = FakeSMTP()
    client.esmtp_features["size"] = "2"
    transport = SMTPTransport(
        replace(settings, smtp_server="smtp.example.invalid"), ssl_factory=Mock(return_value=client)
    )
    with pytest.raises(ActionError, match="размера"):
        transport.send("from@example.invalid", ["to@example.invalid"], b"message")
    assert "sendmail" not in client.steps


def test_data_disconnect_is_unknown_but_explicit_rejection_is_known(settings):
    client = FakeSMTP()
    transport = SMTPTransport(
        replace(settings, smtp_server="smtp.example.invalid"), ssl_factory=Mock(return_value=client)
    )
    client.error = smtplib.SMTPServerDisconnected("private network response")
    with pytest.raises(SubmissionUnknown):
        transport.send("from@example.invalid", ["to@example.invalid"], b"message")
    client.error = smtplib.SMTPDataError(552, b"private size rejection")
    with pytest.raises(SubmissionRejected) as error:
        transport.send("from@example.invalid", ["to@example.invalid"], b"message")
    assert "private" not in str(error.value)


def test_partial_refusal_and_close_failure_do_not_invalidate_acceptance(settings):
    client = FakeSMTP()
    client.refused = {"bad@example.invalid": (550, b"no")}
    client.close = Mock(side_effect=OSError("close failed"))
    transport = SMTPTransport(
        replace(settings, smtp_server="smtp.example.invalid"), ssl_factory=Mock(return_value=client)
    )
    assert transport.send("from@example.invalid", ["to@example.invalid"], b"message") == [
        "bad@example.invalid",
    ]


def test_eml_attachment_round_trips_without_invalid_base64_message_container(settings):
    _, draft = new_draft()
    _, wire, _ = build_message(
        settings,
        draft,
        [
            Attachment("source.eml", "message/rfc822", sample_mail().as_bytes()),
        ],
    )
    attached = parse_message(wire).attachments[0]
    assert attached.name == "source.eml"
    assert "Полный текст" in parse_message(attached.data).body


def test_smtp_diagnostics_log_code_and_phase_without_server_response(settings, caplog):
    client = FakeSMTP()
    client.login = Mock(side_effect=smtplib.SMTPAuthenticationError(535, b"private auth response"))
    transport = SMTPTransport(
        replace(settings, smtp_server="smtp.example.invalid"), ssl_factory=Mock(return_value=client)
    )
    with pytest.raises(ActionError):
        transport.send("from@example.invalid", ["to@example.invalid"], b"message")
    assert "phase=login smtp_code=535" in caplog.text
    assert "private auth response" not in caplog.text
