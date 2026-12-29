"""单份 SKILL.md 的字节解析器。文件发现和路径校验由注册层负责。"""
import yaml
from pydantic import ValidationError

from .schemas import Skill, SkillMetadata

MAX_SKILL_BYTES = 16 * 1024
MAX_HEADER_BYTES = 2 * 1024


class SkillFormatError(ValueError):
    """拒绝无效技能，错误信息不回显文件内容。"""


def _string(node: yaml.Node) -> str:
    if not isinstance(node, yaml.ScalarNode) or node.tag != "tag:yaml.org,2002:str":
        raise SkillFormatError("文件头的字段名和文本值必须是字符串")
    return node.value


def _metadata(header: str) -> SkillMetadata:
    # 只提取顶层字符串和工具列表，不构造任意 YAML 对象。
    try:
        if any(isinstance(t, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken, yaml.tokens.TagToken))
               for t in yaml.scan(header, Loader=yaml.SafeLoader)):
            raise SkillFormatError("文件头不支持 YAML 锚点、别名或标签")
        root = yaml.compose(header, Loader=yaml.SafeLoader)
    except SkillFormatError:
        raise
    except (yaml.YAMLError, RecursionError, ValueError):
        raise SkillFormatError("文件头必须是有效的简单 YAML") from None
    if not isinstance(root, yaml.MappingNode):
        raise SkillFormatError("文件头必须是 YAML 映射")
    fields = {}
    for key, value in root.value:
        name = _string(key)
        if name not in SkillMetadata.model_fields:
            raise SkillFormatError("文件头含未知字段")
        if name in fields:
            raise SkillFormatError(f"文件头字段重复：{name}")
        if name == "capabilities":
            if not isinstance(value, yaml.SequenceNode):
                raise SkillFormatError("capabilities 必须是能力标签列表")
            fields[name] = tuple(_string(item) for item in value.value)
        else:
            fields[name] = _string(value)
    return SkillMetadata.model_validate(fields)


def parse_skill(raw: bytes) -> Skill:
    """文件按原始字节计量，文件头在统一换行后计量。"""
    if len(raw) > MAX_SKILL_BYTES:
        raise SkillFormatError("SKILL.md 超过 16 KiB")
    try:
        lines = raw.decode("utf-8-sig").replace("\r\n", "\n").split("\n")
    except UnicodeDecodeError:
        raise SkillFormatError("SKILL.md 必须使用 UTF-8") from None
    if lines[0] != "---" or "---" not in lines[1:]:
        raise SkillFormatError("文件头必须以独占一行的 --- 开始和结束")
    end = lines.index("---", 1)
    header = "\n".join(lines[1:end])
    if len(header.encode("utf-8")) > MAX_HEADER_BYTES:
        raise SkillFormatError("文件头超过 2 KiB")
    try:
        return Skill(metadata=_metadata(header), body="\n".join(lines[end + 1:]).strip())
    except ValidationError as exc:
        field = exc.errors(include_input=False)[0]["loc"][0]
        reason = {
            "name": "必填，最多 64 个字符，使用小写字母开头的短横线分隔名称",
            "description": "必填，使用 1～256 个字符的单行用途说明",
            "capabilities": "必填，能力列表不能为空、重复或含未知能力标签",
            "body": "Markdown 正文不能为空或含空字符",
        }[field]
        raise SkillFormatError(f"{field}：{reason}") from None
