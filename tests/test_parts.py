from email.message import EmailMessage
from unittest.mock import Mock

import pytest

from mailagent_desktop.adapters.body import parse_body, render_text
from mailagent_desktop.adapters.imap import PartReader
from mailagent_desktop.adapters.parts import parse_structure
from mailagent_desktop.adapters.base import BodyParseError, ProviderUnavailable


def test_html_and_empty_plain():
    msg = EmailMessage()
    msg.set_content("  \n")
    msg.add_alternative('<style>hide</style><table><tr><th>数量</th><th>价格</th></tr>'
                        '<tr><td>2</td><td>100</td></tr></table><br>'
                        '<a href="https://example.org">详情</a><img src="cid:logo" alt="图示">'
                        '<a href="javascript:bad()">x</a><script>hidden</script>', subtype="html")
    text = parse_body(msg.as_bytes())
    assert "数量\t价格\n2\t100" in text
    assert "详情 (https://example.org)[图片：图示]" in text
    assert "javascript" not in text and "hide" not in text and "hidden" not in text
    assert render_text(b"a\r\n \r\n\r\n\r\nb", "", False) == "a\n\nb"


def test_nested_related_and_large_attachment():
    raw = [b'7 (UID 11 BODYSTRUCTURE (((("TEXT" "PLAIN" NIL NIL NIL "7bit" 1 1)'
           b'("TEXT" "HTML" NIL NIL NIL "quoted-printable" 10 1) "ALTERNATIVE")'
           b'("IMAGE" "PNG" ("NAME" "logo.png") "<logo>" NIL "BASE64" 123) "RELATED")'
           b'("APPLICATION" "PDF" NIL NIL NIL "BASE64" 20000000 NIL '
           b'("ATTACHMENT" ("FILENAME*" "utf-8\'\'%E4%B8%AD.pdf"))) "MIXED"))']
    mailbox = Mock()
    mailbox.uid.side_effect = [
        ("OK", raw),
        ("OK", [(b"7 (UID 11 BODY[1.1.1]<0>", b" "), b")"]),
        ("OK", [(b"7 (UID 11 BODY[1.1.2]<0>", b"<b>abc</b>"), b")"]),
    ]
    reader = PartReader(mailbox)
    parts = reader.structure(11)
    assert [(p.part_id, p.filename) for p in parts.attachments] == [("2", "中.pdf")]
    assert reader.text(11, parts) == "abc"
    assert mailbox.uid.call_count == 3


def test_no_html_fetch_when_plain_present():
    mailbox = Mock()
    mailbox.uid.side_effect = [
        ("OK", [b'7 (UID 11 BODYSTRUCTURE (("TEXT" "PLAIN" NIL NIL NIL "7bit" 1 1)'
                b'("TEXT" "HTML" NIL NIL NIL "7bit" 10 1) "alternative"))']),
        ("OK", [(b"7 (UID 11 BODY[1]<0>", b"x"), b")"]),
    ]
    assert PartReader(mailbox)(11) == "x"
    assert mailbox.uid.call_count == 2


def test_bad_structure_and_uid():
    with pytest.raises(BodyParseError):
        parse_structure([b'broken'], 1)
    with pytest.raises(ProviderUnavailable):
        parse_structure([b'1 (UID 2 BODYSTRUCTURE NIL)'], 1)


@pytest.mark.parametrize("declared", [0, 2, 3, 5, 99])
def test_body_ignores_declared_length(declared):
    from mailagent_desktop.adapters.parts import Part
    mailbox = Mock()
    mailbox.uid.return_value = ("OK", [(b"1 (UID 42 BODY[1]<0>", b"abc"), b")"])
    part = Part("1", "text/plain", "8bit", declared)
    assert PartReader(mailbox).section(42, part, 10, body=True) == b"abc"
    mailbox.uid.assert_called_once_with("FETCH", "42", "(UID BODY.PEEK[1]<0.11>)")


def test_short_attachment_stays_strict():
    from mailagent_desktop.adapters.parts import Part
    mailbox = Mock()
    mailbox.uid.return_value = ("OK", [(b"1 (UID 42 BODY[1]<0>", b"abc"), b")"])
    with pytest.raises(ProviderUnavailable):
        PartReader(mailbox).section(42, Part("1", "text/plain", "8bit", 6), 10)
    assert mailbox.uid.call_count == 1
