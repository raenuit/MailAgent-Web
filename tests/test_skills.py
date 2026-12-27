from pathlib import Path

import pytest
from pydantic import ValidationError

from mailagent_desktop.assistant.prompts import HISTORY_SYSTEM, MAIL_SYSTEM
from mailagent_desktop.assistant.tools import READ_ONLY_TOOLS, analyze_emails
from mailagent_desktop.skills import SkillFormatError, parse_skill
from mailagent_desktop.skills.loader import MAX_HEADER_BYTES, MAX_SKILL_BYTES

EXAMPLE = Path(__file__).parents[1] / "src/mailagent_desktop/skills/builtin/interview-search/SKILL.md"
HEADER = "name: test-1\ndescription: 检索邮件\nallowed_tools: [search_mail]"


def document(header=HEADER, body="# 步骤\n\n读取预览"):
    return f"---\n{header}\n---\n{body}".encode()


def test_interview_rules_are_scoped_to_skill():
    batch_system = analyze_emails.messages("按用户要求核实", [])[0]["content"]
    skill = parse_skill(EXAMPLE.read_bytes())
    for term in ("面试", "招聘推广", "岗位", "轮次", "高校复试"):
        assert term in skill.body
        assert all(term not in prompt for prompt in (MAIL_SYSTEM, HISTORY_SYSTEM, batch_system))


def test_example_and_catalog():
    skill = parse_skill(EXAMPLE.read_bytes())
    entry = skill.metadata.catalog_entry()
    assert entry == {"name": "interview-search",
                     "description": "从已授权收件箱中查找企业面试邀请，区分个人邀约、招聘宣传和高校复试。"}
    assert skill.metadata.allowed_tools == ("search_mail", "read_mail", "analyze_emails")
    assert set(skill.metadata.allowed_tools) <= {t["function"]["name"] for t in [*READ_ONLY_TOOLS, analyze_emails.SPEC]}
    for rule in ("search_ref", "criteria", "limit=0", "limit=10", "route=direct", "route=batch", "改期", "取消", "待核实", "cite"):
        assert rule in skill.body
    assert skill.body.startswith("# 查找面试邀请") and "next_cursor" in skill.body
    with pytest.raises(ValidationError):
        skill.metadata.name = "other"


def test_windows_format_and_body_divider():
    header = HEADER.replace("[search_mail]", "\n  - search_mail\n  - read_mail")
    raw = document(header, "第一步\n---\n第二步")
    skill = parse_skill(b"\xef\xbb\xbf" + raw.replace(b"\n", b"\r\n"))
    assert skill.metadata.allowed_tools == ("search_mail", "read_mail")
    assert skill.body == "第一步\n---\n第二步"


@pytest.mark.parametrize("field", ["name", "description", "allowed_tools"])
def test_required(field):
    header = "\n".join(line for line in HEADER.splitlines() if not line.startswith(field))
    with pytest.raises(SkillFormatError, match=field):
        parse_skill(document(header))


@pytest.mark.parametrize("name", ["../a", "Upper", "a--b", "x-", "a_b", "1mail", "a"*65])
def test_name(name):
    with pytest.raises(SkillFormatError, match="name"):
        parse_skill(document(HEADER.replace("test-1", name)))


@pytest.mark.parametrize("tools", ["[]", "search_mail", "[send_mail]", "[load_skill]",
                                  "[search_mail, search_mail]", "[analyze_unknown]"])
def test_bad_tools(tools):
    with pytest.raises(SkillFormatError, match="allowed_tools"):
        parse_skill(document(HEADER.replace("[search_mail]", tools)))


@pytest.mark.parametrize("header", [
    "", "a", "name: [", HEADER + "\nname: shadow", HEADER + "\nscript: secret-value",
    HEADER.replace("检索邮件", "'   '"), HEADER.replace("检索邮件", "多"*257),
    HEADER.replace("检索邮件", "true"), HEADER.replace("检索邮件", "|\n  第一行\n  第二行"),
    HEADER.replace("检索邮件", "&x hello"), HEADER.replace("检索邮件", "!!str hello"),
    HEADER.replace("[search_mail]", "[[search_mail]]"), HEADER.replace("检索邮件", "*x"),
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
