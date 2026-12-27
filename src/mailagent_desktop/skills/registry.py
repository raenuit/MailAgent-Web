"""只在启动时扫描内置技能，运行期间按名称查找内存快照。"""
from collections.abc import Iterable
from pathlib import Path
import stat
from types import MappingProxyType

from .loader import MAX_SKILL_BYTES, SkillFormatError, parse_skill
from .schemas import Skill

BUILTIN_DIR = Path(__file__).parent / "builtin"


class SkillRegistryError(ValueError):
    """内置文件不完整或不可信，不能发布这份目录。"""


def _check_path(path: Path, root: Path) -> int:
    """拒绝符号链接和 Windows 目录联接，不沿链接枚举或读取。"""
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not path.resolve(strict=True).is_relative_to(root)):
        raise SkillRegistryError("技能路径存在链接或越界")
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise SkillRegistryError("技能文件不允许硬链接")
    return info.st_mode


class SkillRegistry:
    def __init__(self, skills: Iterable[Skill] = ()):
        entries = {}
        for skill in skills:
            name = skill.metadata.name
            if name in entries:
                raise SkillRegistryError(f"技能名称重复：{name}")
            entries[name] = skill
        self._entries = MappingProxyType(dict(sorted(entries.items())))

    def catalog(self) -> list[dict[str, str]]:
        return [skill.metadata.catalog_entry() for skill in self._entries.values()]

    def get(self, name: str) -> Skill | None:
        return self._entries.get(name)

    @classmethod
    def from_directory(cls, directory: Path) -> "SkillRegistry":
        """仅接受应用指定的目录，遇到错误时不返回半份注册表。"""
        try:
            root = directory.parent.resolve(strict=True) / directory.name
            if not stat.S_ISDIR(_check_path(root, root)):
                raise SkillRegistryError("技能根目录无效")
            entries = {}
            for folder in sorted(root.iterdir()):
                if not stat.S_ISDIR(_check_path(folder, root)):
                    continue
                source = folder / "SKILL.md"
                try:
                    mode = _check_path(source, root)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(mode):
                    raise SkillRegistryError("SKILL.md 必须是普通文件")
                with source.open("rb") as stream:
                    raw = stream.read(MAX_SKILL_BYTES + 1)
                try:
                    entries[folder.name] = parse_skill(raw)
                except SkillFormatError as exc:
                    raise SkillRegistryError(f"{folder.name}/SKILL.md 格式错误：{exc}") from None
            registry = cls(entries.values())
            for folder_name, skill in entries.items():
                if folder_name != skill.metadata.name:
                    raise SkillRegistryError(f"技能目录名与声明不一致：{skill.metadata.name}")
            return registry
        except OSError as exc:
            raise SkillRegistryError(f"无法读取内置技能目录或文件（{type(exc).__name__}）") from None


def load_builtin_skills() -> SkillRegistry:
    return SkillRegistry.from_directory(BUILTIN_DIR)
