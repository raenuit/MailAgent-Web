import json

import pytest

from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.assistant.tools.load_skill import SkillSession
from mailagent_desktop.skills import SkillRegistry, load_builtin_skills, parse_skill

NAME = "interview-search"
ARGS = json.dumps({"name": NAME})


@pytest.mark.parametrize("bad", ["{}", "{", '{"name":123}', '{"name":"../secret"}',
                                  '{"name":"interview-search","path":"secret"}'])
def test_bad_args_do_not_activate(bad):
    session = SkillSession(load_builtin_skills())
    with pytest.raises(ToolError, match="不跨提问生效"):
        session.check_tool("analyze_emails")
    with pytest.raises(ToolError) as exc:
        session.load(bad)
    assert session.active is None and "secret" not in str(exc.value)
    assert session.load(ARGS).content.endswith(session.active.body)


def test_multiple_skills_and_business_tools_only():
    other = parse_skill(b"---\nname: other\ndescription: demo\nallowed_tools: [search_mail]\n---\nDemo")
    session = SkillSession(SkillRegistry([other, load_builtin_skills().get(NAME)]))
    session.load('{"name":"other"}')
    session.load(ARGS)
    assert session.loaded["other"] == other
    session.check_tool("read_mail")
    session.check_tool("search_mail")
    with pytest.raises(ToolError, match="不允许"):
        session.check_tool("unknown")
