"""Real smtplib protocol exchange with a synthetic loopback-only SMTP server."""

import smtplib
import socketserver
import threading
from dataclasses import replace

import pytest

from rupost_bot.content import parse_message
from rupost_bot.smtp import SMTPTransport, build_message

from .test_compose_smtp import new_draft


class SMTPServer(socketserver.StreamRequestHandler):
    def handle(self):
        def send(value):
            self.wfile.write(value)
            self.wfile.flush()

        send(b"220 test.invalid synthetic SMTP\r\n")
        while line := self.rfile.readline():
            command = line.split(b" ", 1)[0].strip().upper()
            self.server.commands.append(command)
            if command == b"EHLO":
                send(b"250-test.invalid\r\n250-SIZE 10485760\r\n250 AUTH PLAIN\r\n")
            elif command == b"AUTH":
                send(b"235 2.7.0 synthetic authentication accepted\r\n")
            elif command == b"MAIL":
                send(b"250 2.1.0 sender accepted\r\n")
            elif command == b"RCPT":
                self.server.recipients.append(line.decode().strip())
                send(b"250 2.1.5 recipient accepted\r\n")
            elif command == b"DATA":
                send(b"354 send synthetic mail\r\n")
                payload = []
                while row := self.rfile.readline():
                    if row == b".\r\n":
                        break
                    payload.append(row[1:] if row.startswith(b"..") else row)
                self.server.payload = b"".join(payload)
                if self.server.drop_after_data:
                    return
                send(b"250 2.0.0 message accepted\r\n")
            else:
                send(b"500 unsupported synthetic command\r\n")


@pytest.fixture
def server():
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), SMTPServer) as value:
        value.daemon_threads = True
        value.commands, value.recipients, value.payload = [], [], b""
        value.drop_after_data = False
        thread = threading.Thread(target=value.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield value
        finally:
            value.shutdown()
            thread.join(timeout=2)


def test_real_smtp_submits_to_and_cc_and_transfers_mime(settings, server):
    class LocalSMTP(smtplib.SMTP):
        data_started = False

        def data(self, msg):
            self.data_started = True
            return super().data(msg)

    def local_factory(*args, **kwargs):
        # Only this test uses plaintext loopback. Production always uses SSL or STARTTLS.
        host, port = server.server_address
        return LocalSMTP(host, port, local_hostname="test.invalid", timeout=2)

    settings = replace(settings, smtp_server="smtp.example.invalid")
    _, draft = new_draft()
    draft.cc = ["copy@example.invalid"]
    msg, raw, recipients = build_message(settings, draft, [])
    transport = SMTPTransport(settings, ssl_factory=local_factory)
    assert transport.send(str(msg["From"]), recipients, raw) == []
    assert b"AUTH" in server.commands and b"DATA" in server.commands
    assert any("to@example.invalid" in value for value in server.recipients)
    assert any("copy@example.invalid" in value for value in server.recipients)
    content = parse_message(server.payload)
    assert content.cc == "copy@example.invalid"
    assert "Тестовый текст" in content.body


def test_real_smtp_disconnect_after_data_reports_unknown(settings, server):
    from rupost_bot.smtp import SubmissionUnknown

    class LocalSMTP(smtplib.SMTP):
        data_started = False

        def data(self, msg):
            self.data_started = True
            return super().data(msg)

    def local_factory(*args, **kwargs):
        host, port = server.server_address
        return LocalSMTP(host, port, local_hostname="test.invalid", timeout=2)

    server.drop_after_data = True
    settings = replace(settings, smtp_server="smtp.example.invalid")
    _, draft = new_draft()
    msg, raw, recipients = build_message(settings, draft, [])
    transport = SMTPTransport(settings, ssl_factory=local_factory)
    with pytest.raises(SubmissionUnknown):
        transport.send(str(msg["From"]), recipients, raw)
    assert server.payload
