import os
from pathlib import Path

import pytest

from mailagent_desktop.skills import SkillRegistry, SkillRegistryError, load_builtin_skills
from mailagent_desktop.skills import registry
from mailagent_desktop.skills.loader import MAX_SKILL_BYTES
from mailagent_desktop.web.app import create_app


def add(root: Path, name: str, folder=None):
    source = root / (folder or name) / "SKILL.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        f"---\nname: {name}\ndescription: 查找邮件\nallowed_tools: [search_mail]\n---\n内部操作说明",
        encoding="utf8",
    )
    return source


def test_builtin_registry():
    skills = load_builtin_skills()
    assert "next_cursor" in skills.get("interview-search").body
    assert "body" not in str(skills.catalog())


def test_sorted_snapshot_and_lookup(tmp_path):
    source = add(tmp_path, "zulu")
    add(tmp_path, "alpha")
    skills = SkillRegistry.from_directory(tmp_path)
    expected = [{"name": name, "description": "查找邮件"} for name in ("alpha", "zulu")]
    assert skills.catalog() == expected
    skills.catalog()[0]["name"] = "tamper"
    assert skills.catalog() == expected
    source.write_text("changed", encoding="utf8")
    assert skills.get("zulu").body == "内部操作说明"
    for name in ("missing", "../zulu", "zulu/SKILL.md", str(source), "ZULU"):
        assert skills.get(name) is None


def test_scan_does_not_recurse_or_import(tmp_path):
    assert SkillRegistry.from_directory(tmp_path).catalog() == []
    add(tmp_path / "ignore", "nested")
    (tmp_path / "SKILL.md").write_text("bad", encoding="utf8")
    source = add(tmp_path, "ok")
    marker = tmp_path / "executed"
    code = f"from pathlib import Path; Path({str(marker)!r}).touch()"
    source.with_name("__init__.py").write_text(code, encoding="utf8")
    source.with_name("workflow.py").write_text(code, encoding="utf8")
    assert len(SkillRegistry.from_directory(tmp_path).catalog()) == 1
    assert not marker.exists()


def test_duplicate_and_mismatched_folder(tmp_path):
    add(tmp_path, "alpha", "other")
    with pytest.raises(SkillRegistryError, match="目录名"):
        SkillRegistry.from_directory(tmp_path)
    add(tmp_path, "alpha")
    with pytest.raises(SkillRegistryError, match="重复"):
        SkillRegistry.from_directory(tmp_path)


def test_missing_bad_and_oversized(tmp_path):
    root = tmp_path / "builtin"
    with pytest.raises(SkillRegistryError, match="无法读取"):
        SkillRegistry.from_directory(root)
    source = add(root, "one")
    source.write_bytes(b"x" * (MAX_SKILL_BYTES + 1))
    with pytest.raises(SkillRegistryError, match="16 KiB"):
        SkillRegistry.from_directory(root)
    source.write_bytes(b"secret")
    with pytest.raises(SkillRegistryError, match="格式错误") as exc:
        SkillRegistry.from_directory(root)
    assert "secret" not in str(exc.value)


def test_reject_directory_as_skill_file(tmp_path):
    (tmp_path / "wrong" / "SKILL.md").mkdir(parents=True)
    with pytest.raises(SkillRegistryError, match="普通文件"):
        SkillRegistry.from_directory(tmp_path)


def test_hard_link_is_not_read(tmp_path):
    outside = add(tmp_path / "outside", "linked")
    target = tmp_path / "builtin" / "linked" / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.hardlink_to(outside)
    with pytest.raises(SkillRegistryError, match="硬链接"):
        SkillRegistry.from_directory(tmp_path / "builtin")


@pytest.mark.parametrize("at_root", [False, True])
def test_directory_link_is_not_followed(tmp_path, at_root):
    outside = add(tmp_path / "outside", "linked")
    root = tmp_path / "builtin"
    link = root if at_root else root / "linked"
    link.parent.mkdir(exist_ok=True)
    target = outside.parent.parent if at_root else outside.parent
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    try:
        with pytest.raises(SkillRegistryError, match="链接"):
            SkillRegistry.from_directory(root)
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()
    assert outside.is_file()


@pytest.mark.anyio
async def test_lifespan_registers_once_and_fails_closed(tmp_path, monkeypatch, caplog):
    root = tmp_path / "builtin"
    add(root, "ok")
    monkeypatch.setattr(registry, "BUILTIN_DIR", root)
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path / "data"))
    app = create_app()
    async with app.router.lifespan_context(app):
        assert app.state.skills.get("ok")
        add(root, "bad").write_text("secret", encoding="utf8")
        assert len(app.state.skills.catalog()) == 1
    async with app.router.lifespan_context(app):
        assert app.state.skills.catalog() == []
        assert "停用内置技能" in caplog.text and "secret" not in caplog.text
