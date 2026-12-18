from email import policy
from email.message import EmailMessage

import pytest

from rupost_bot.content import (
    ActionError,
    LimitedBuffer,
    addresses,
    check_attachment,
    filename,
    parse_message,
)


def sample_mail():
    msg = EmailMessage()
    msg["Subject"] = "Проверка письма"
    msg["From"] = "Sender <sender@example.invalid>"
    msg["Reply-To"] = "reply@example.invalid"
    msg["To"] = "owner@example.invalid"
    msg["Cc"] = "original-copy@example.invalid"
    msg["Message-ID"] = "<original@example.invalid>"
    msg["References"] = "<parent@example.invalid>"
    msg.set_content("Полный текст\nВторая строка")
    msg.add_alternative("<p>HTML version</p>", subtype="html")
    msg.add_attachment(
        b"synthetic zip bytes", maintype="application", subtype="zip", filename="archive.zip"
    )
    msg.add_attachment(b"plain text", maintype="text", subtype="plain", filename="notes.txt")
    return msg


def test_mime_body_headers_and_attachments():
    result = parse_message(sample_mail().as_bytes())
    assert "Полный текст\nВторая строка" in result.body
    assert "HTML version" not in result.body
    assert result.reply_to == "reply@example.invalid"
    assert result.cc == "original-copy@example.invalid"
    assert [a.name for a in result.attachments] == ["archive.zip", "notes.txt"]
    assert result.attachments[0].data == b"synthetic zip bytes"


def test_html_does_not_include_scripts_or_fetch_external_resources():
    msg = EmailMessage()
    msg.set_content(
        "<html><head><style>secret-style</style></head><body>"
        "<p>Hello<br>world</p><script>secret-script</script>"
        '<img src="https://external.example.invalid/tracker"></body></html>',
        subtype="html",
    )
    result = parse_message(msg.as_bytes())
    assert "Hello\nworld" in result.body
    assert "secret-style" not in result.body and "secret-script" not in result.body
    assert "tracker" not in result.body


def test_single_part_file_and_attached_eml():
    single = EmailMessage()
    single.set_content(b"pdf", maintype="application", subtype="pdf")
    assert parse_message(single.as_bytes()).attachments[0].data == b"pdf"
    msg = EmailMessage()
    msg.set_content("outer")
    original = sample_mail()
    msg.add_attachment(original, filename="original.eml")
    parsed = parse_message(msg.as_bytes())
    assert len(parsed.attachments) == 1
    assert b"multipart" in parsed.attachments[0].data


@pytest.mark.parametrize(
    "value",
    ["bad", "a@example.invalid\r\nBcc: b@example.invalid", "a@example.invalid, invalid", "", "a@"],
)
def test_bad_or_injected_addresses_rejected(value):
    with pytest.raises(ActionError):
        addresses(value)


def test_recipient_lists_and_cc_are_canonical_and_deduplicated():
    assert addresses(
        "Alice <alice@example.invalid>; bob@example.invalid, alice@example.invalid"
    ) == [
        "alice@example.invalid",
        "bob@example.invalid",
    ]
    assert addresses("-", required=False) == []


def test_attachment_policy_and_bounded_download():
    assert filename("../../folder\\report.txt") == "report.txt"
    for name in ("script.py", "query.SQL", "script.pyw", "foo.py "):
        with pytest.raises(ActionError):
            check_attachment(name, 1, 10)
    check_attachment("archive.zip", 10, 10)
    check_attachment("script.py.txt", 10, 10)
    with LimitedBuffer(5) as buffer:
        buffer.write(b"1234")
        with pytest.raises(ActionError):
            buffer.write(b"56")
        assert buffer.getvalue() == b"1234"


def test_malformed_charset_falls_back():
    raw = b'Content-Type: text/plain; charset="unknown-codec"\r\n\r\nhello\xff'
    assert "hello" in parse_message(raw).body


def test_forwarded_original_attachment_is_not_recursively_duplicated():
    msg = EmailMessage()
    msg.set_content("outer")
    msg.add_attachment(sample_mail(), filename="forwarded.eml")
    result = parse_message(msg.as_bytes(policy=policy.SMTP))
    assert [a.name for a in result.attachments] == ["forwarded.eml"]
