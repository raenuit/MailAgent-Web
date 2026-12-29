from pathlib import Path

import pytest
from pydantic import ValidationError

from mailagent_desktop.assistant.prompts import HISTORY_SYSTEM
from mailagent_desktop.skills import SkillFormatError, parse_skill
from mailagent_desktop.skills.loader import MAX_HEADER_BYTES, MAX_SKILL_BYTES

EXAMPLE = Path(__file__).parents[1] / "src/mailagent_desktop/skills/builtin/interview-search/SKILL.md"
HEADER = "name: test-1\ndescription: 检索邮件\ncapabilities: [mail:list]"


def document(header=HEADER, body="# 步骤\n\n读取预览"):
    return f"---\n{header}\n---\n{body}".encode()


def test_interview_rules_are_scoped_to_skill():
    skill = parse_skill(EXAMPLE.read_bytes())
    for term in ("面试", "招聘平台", "岗位", "轮次", "高校复试"):
        assert term in skill.body
        assert term not in HISTORY_SYSTEM


def test_example_and_catalog():
    skill = parse_skill(EXAMPLE.read_bytes())
    entry = skill.metadata.catalog_entry()
    assert entry == {
        "name": "interview-search",
        "description": "查找企业面试邀请，区分个人邀约、招聘宣传、笔试和高校复试，并合并改期与取消。",
    }
    assert skill.metadata.capabilities == ("mail:list", "mail:read")
    # 确认技能正文不再硬编码具体供应商或旧工具名
    for stale in ("search_mail", "read_mail", "analyze_emails", "list_emails_metadata", "get_emails_content"):
        assert stale not in skill.body
    with pytest.raises(ValidationError):
        skill.metadata.name = "other"


def test_windows_format_and_body_divider():
    header = HEADER.replace("[mail:list]", "\n  - mail:list\n  - mail:read")
    raw = document(header, "第一步\n---\n第二步")
    skill = parse_skill(b"\xef\xbb\xbf" + raw.replace(b"\n", b"\r\n"))
    assert skill.metadata.capabilities == ("mail:list", "mail:read")
    assert skill.body == "第一步\n---\n第二步"


@pytest.mark.parametrize("field", ["name", "description", "capabilities"])
def test_required(field):
    header = "\n".join(line for line in HEADER.splitlines() if not line.startswith(field))
    with pytest.raises(SkillFormatError, match=field):
        parse_skill(document(header))


@pytest.mark.parametrize("name", ["../a", "Upper", "a--b", "x-", "a_b", "1mail", "a" * 65])
def test_name(name):
    with pytest.raises(SkillFormatError, match="name"):
        parse_skill(document(HEADER.replace("test-1", name)))


@pytest.mark.parametrize("caps", ["[]", "mail:list", "[search_mail]", "[load_skill]",
                                  "[mail:list, mail:list]", "[mail:delete]"])
def test_bad_capabilities(caps):
    with pytest.raises(SkillFormatError, match="capabilities"):
        parse_skill(document(HEADER.replace("[mail:list]", caps)))


@pytest.mark.parametrize("header", [
    "", "a", "name: [", HEADER + "\nname: shadow", HEADER + "\nscript: secret-value",
    HEADER.replace("检索邮件", "'   '"), HEADER.replace("检索邮件", "多" * 257),
    HEADER.replace("检索邮件", "true"), HEADER.replace("检索邮件", "|\n  第一行\n  第二行"),
    HEADER.replace("检索邮件", "&x hello"), HEADER.replace("检索邮件", "!!str hello"),
    HEADER.replace("[mail:list]", "[[mail:list]]"), HEADER.replace("检索邮件", "*x"),
])
def test_bad_header(header):
    with pytest.raises(SkillFormatError) as exc:
        parse_skill(document(header))
    assert "secret-value" not in str(exc.value)


@pytest.mark.parametrize("raw", [b"\xff", b"no header", b"---\nname: test",
                                 document(body=" \n "), document(body="a\0b")])
def test_bad_document(raw):
    with pytest.raises(SkillFormatError):
        parse_skill(raw)


def test_byte_limits():
    header = HEADER + "\n#"
    header += "x" * (MAX_HEADER_BYTES - len(header.encode()))
    parse_skill(document(header))
    with pytest.raises(SkillFormatError, match="2 KiB"):
        parse_skill(document(header + "字"))
    raw = document(body="字")
    raw += b"x" * (MAX_SKILL_BYTES - len(raw))
    parse_skill(raw)
    with pytest.raises(SkillFormatError, match="16 KiB"):
        parse_skill(raw + b"x")
