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
    assert not session.has_capability("mail:read")
    with pytest.raises(ToolError) as exc:
        session.load(bad)
    assert session.active is None and "secret" not in str(exc.value)
    assert session.load(ARGS).content.endswith(session.active.body)
    assert session.has_capability("mail:list") and session.has_capability("mail:read")


def test_multiple_skills_and_capabilities():
    other = parse_skill(b"---\nname: other\ndescription: demo\ncapabilities: [draft:write]\n---\nDemo")
    session = SkillSession(SkillRegistry([other, load_builtin_skills().get(NAME)]))
    session.load('{"name":"other"}')
    session.load(ARGS)
    assert session.loaded["other"] == other
    assert session.has_capability("draft:write")
    assert session.has_capability("mail:list")
    assert session.has_capability("mail:read")
    assert not session.has_capability("mail:send")
