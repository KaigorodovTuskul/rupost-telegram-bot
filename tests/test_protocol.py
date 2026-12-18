"""Exercise the real IMAPClient parser against a local synthetic IMAP server."""

import socketserver
import threading
from dataclasses import replace

import pytest
from aiogram import Bot
from imapclient import IMAPClient

from rupost_bot.mail import MailReader
from rupost_bot.service import Service

from .test_telegram import RecordingSession


class SyntheticIMAP(socketserver.StreamRequestHandler):
    def handle(self):
        def send(value):
            self.wfile.write(value)
            self.wfile.flush()

        send(b"* OK synthetic test server\r\n")
        idle_tag = None
        while line := self.rfile.readline():
            words = line.decode("ascii").strip().split()
            if words == ["DONE"]:
                send(idle_tag + b" OK IDLE completed\r\n")
                continue
            tag, command = words[0].encode(), words[1].upper()
            # Record command names only: even synthetic passwords need not be logged.
            self.server.commands.append(command)
            if command == "CAPABILITY":
                send(b"* CAPABILITY IMAP4rev1 IDLE\r\n")
            elif command == "LOGIN":
                pass
            elif command == "EXAMINE":
                count = 2 if self.server.new_mail else 1
                send(
                    f"* {count} EXISTS\r\n* FLAGS (\\Seen)\r\n"
                    f"* OK [UIDVALIDITY 7] epoch\r\n"
                    f"* OK [UIDNEXT {count + 1}] next\r\n".encode()
                )
            elif command == "UID" and words[2].upper() == "SEARCH":
                send(b"* SEARCH 1 2\r\n" if self.server.new_mail else b"* SEARCH 1\r\n")
            elif command == "UID" and words[2].upper() == "FETCH":
                if b"RFC822.SIZE" in line:
                    send(
                        b"* 2 FETCH (UID 2 RFC822.SIZE "
                        + str(len(self.server.raw)).encode()
                        + b")\r\n"
                    )
                else:
                    assert b"BODY.PEEK[" in line
                    if b"BODY.PEEK[]" in line:
                        key, raw = b"BODY[]<0>", self.server.raw
                    else:
                        key = b"BODY[HEADER.FIELDS (FROM SUBJECT DATE TO MESSAGE-ID)]"
                        raw = (
                            b"Subject: Synthetic protocol message\r\n"
                            b"From: test@example.invalid\r\n\r\n"
                        )
                    send(
                        b"* 2 FETCH (UID 2 "
                        + key
                        + b" {"
                        + str(len(raw)).encode()
                        + b"}\r\n"
                        + raw
                        + b")\r\n"
                    )
            elif command == "IDLE":
                idle_tag = tag
                send(b"+ idling\r\n")
                self.server.new_mail = True
                send(b"* 2 EXISTS\r\n")
                continue
            else:
                send(tag + b" BAD unexpected command\r\n")
                continue
            send(tag + b" OK completed\r\n")


@pytest.fixture
def imap_server():
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), SyntheticIMAP) as server:
        server.daemon_threads = True
        server.new_mail = False
        server.raw = (
            b"Subject: Synthetic protocol message\r\nFrom: test@example.invalid\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n\r\nFull synthetic body\r\n"
        )
        server.commands = []
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=2)


async def test_real_imap_idle_fetch_sqlite_to_telegram(settings, store, imap_server):
    settings = replace(settings, poll_interval=0.2)

    def local_client(*args, **kwargs):
        # Only this synthetic loopback test uses plaintext. Production always requires TLS.
        host, port = imap_server.server_address
        return IMAPClient(host, port=port, ssl=False, timeout=2, use_uid=True)

    reader = MailReader(settings, factory=local_client)
    session = RecordingSession()
    bot = Bot(settings.bot_token, session=session)
    service = Service(settings, store, bot, reader)
    try:
        await service.mail_call(reader.connect)
        await service.synchronize()
        assert store.pending(service.account) == 0
        await service.mail_call(reader.wait, service.thread_stop)
        await service.synchronize()
        assert store.pending(service.account) == 1
        assert await service.send_once()
        assert "Synthetic protocol message" in session.requests[-1].text
        assert store.pending(service.account) == 0
        assert "IDLE" in imap_server.commands
        assert "EXAMINE" in imap_server.commands
        assert "SELECT" not in imap_server.commands
        job_id = store.recent(service.account)[0]["id"]
        content = await service.content(job_id)
        assert "Full synthetic body" in content.body
    finally:
        await service.close()
        await bot.session.close()
