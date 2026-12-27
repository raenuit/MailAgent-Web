"""从 IMAP BODYSTRUCTURE 选取可读正文与独立附件。"""
from dataclasses import dataclass, field
from email.header import decode_header
from email.message import Message
from email.utils import collapse_rfc2231_value
import re

from imapclient.response_parser import parse_response

from .base import BodyParseError, ProviderUnavailable
from .body import decode_text


@dataclass(frozen=True)
class Part:
    part_id: str
    content_type: str
    encoding: str
    size_bytes: int  # IMAP 报告的传输编码后大小
    filename: str = ""
    charset: str = ""


@dataclass
class Structure:
    bodies: list[Part] = field(default_factory=list)
    attachments: list[Part] = field(default_factory=list)


def _text(value) -> str:
    return decode_text(value, "utf-8") if isinstance(value, bytes) else str(value or "")


def _parameter(params, name):
    if not params:
        return ""
    message = Message()
    message["Content-Type"] = "application/octet-stream"
    for key, value in zip(params[::2], params[1::2]):
        key = _text(key).lower()
        if key == name or key.startswith(name + "*"):
            # 参数来自已分词的响应；重新加引号供标准库处理 RFC 2231 分段。
            value = _text(value).replace("\\", "\\\\").replace('"', '\\"')
            message.replace_header("Content-Type", f'{message["Content-Type"]}; {key}="{value}"')
    return collapse_rfc2231_value(message.get_param(name, ""))


def _filename(value):
    label = "".join(decode_text(data, codec or "") if isinstance(data, bytes) else data
                    for data, codec in decode_header(value))
    return re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", label).strip()[:240]


def _visit(node, prefix, result, related=False):
    if isinstance(node[0], tuple):
        count = next(i for i, value in enumerate(node) if not isinstance(value, tuple))
        is_related = _text(node[count]).lower() == "related"
        for i, child in enumerate(node[:count], 1):
            _visit(child, f"{prefix}.{i}" if prefix else str(i), result, related or is_related)
        return

    major, minor, params, cid, _, encoding, size = node[:7]
    mime = f"{_text(major)}/{_text(minor)}".lower()
    # 单段的扩展字段依次为 MD5、disposition。文本多一个行数，嵌套邮件多三个字段。
    index = 11 if mime == "message/rfc822" else 9 if mime.startswith("text/") else 8
    disposition = node[index] if len(node) > index else None
    kind = _text(disposition[0]).lower() if disposition else ""
    name = _parameter(disposition[1], "filename") if disposition else ""
    name = _filename(name or _parameter(params, "name"))
    if not isinstance(size, int) or not 0 <= size < 2**63:
        raise ValueError
    part = Part(prefix or "1", mime, _text(encoding).lower(), size, name,
                _parameter(params, "charset"))
    if kind != "attachment":
        if mime.startswith("image/") and (kind == "inline" or cid or related):
            return
        if mime in ("text/plain", "text/html") and not name:
            result.bodies.append(part)
            return
        if kind == "inline" and not name:
            return
    result.attachments.append(part)


def parse_structure(data, uid: int) -> Structure:
    try:
        _, fields = parse_response(data)
        attrs = {k.upper(): v for k, v in zip(fields[::2], fields[1::2], strict=True)}
        if attrs.get(b"UID") != uid:
            raise ProviderUnavailable("邮件结构编号不匹配")
        result = Structure()
        _visit(attrs[b"BODYSTRUCTURE"], "", result)
        result.bodies.sort(key=lambda p: p.content_type != "text/plain")
        return result
    except ProviderUnavailable:
        raise
    except Exception:
        raise BodyParseError("邮件结构无法解析") from None
