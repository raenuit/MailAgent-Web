"""识别模型的短引用。仅缓存一个可能的标记，绝不把短号当成数据库 ID。"""
import json
import re

from mailagent_desktop.agent.tools import ToolError

MAX_DIGITS = 6
MAX_SOURCES = 200


class CitationParser:
    """输出文字或短号。0 表示损坏的数字标记，普通括号原样保留。"""

    def __init__(self):
        self.pending = ""
        self.overflow = False
        self.ref_tail = ""

    def feed(self, text: str) -> list[str | int]:
        # 历史追问时模型偶尔会原样抄出内部 ref。分块时最多暂存 16 个字符。
        text = re.sub(r"[MSDPA][0-9a-fA-F]{16}", "[[0]]", self.ref_tail + text)
        tail = re.search(r"[MSDPA][0-9a-fA-F]{0,15}\Z", text)
        self.ref_tail = tail[0] if tail else ""
        return self._consume(text[:tail.start()] if tail else text)

    def _consume(self, text):
        parts = []
        plain = []

        def emit(number):
            if plain:
                parts.append("".join(plain))
                plain.clear()
            parts.append(number)
            self.pending = ""
            self.overflow = False

        for ch in text:
            token = self.pending
            if token.startswith("[["):
                if token.endswith("]"):
                    if ch == "]":
                        emit(0 if self.overflow or token[2] == "0" else int(token[2:-1]))
                        continue
                elif "0" <= ch <= "9":
                    if len(token) < MAX_DIGITS + 2:
                        self.pending += ch
                    else:
                        self.overflow = True
                    continue
                elif len(token) > 2 and ch == "]":
                    self.pending += ch
                    continue
                if len(token) > 2:
                    emit(0)
                elif ch == "[":
                    plain.append("[")
                    continue
                else:
                    plain.append(token)
            elif token == "[":
                if ch == "[":
                    self.pending = "[["
                    continue
                plain.append("[")
            self.pending = "[" if ch == "[" else ""
            if ch != "[":
                plain.append(ch)
        if plain:
            parts.append("".join(plain))
        return parts

    def finish(self) -> list[str | int]:
        parts = self._consume(self.ref_tail)
        self.ref_tail = ""
        token, self.pending = self.pending, ""
        self.overflow = False
        if token:
            parts.append(token if token == "[" else 0)
        return parts


_ITEM = re.compile(r"^\s*\d{1,3}[.、)）]\s*\S")
_CODES = re.compile(r"[A-Za-z]{1,5}\d{2,6}")


def _mark_missing(text, scope):
    # 只认有证据的清单结构，纯计数、澄清和普通段落不推测来源。
    if not (scope.listed or scope.read):
        return text
    lines = text.split("\n")
    # 以顶层编号为边界。缩进的时间、地点是同一项，说明性项目符号不强制引用。
    for i, line in enumerate(lines):
        if not _ITEM.match(line) or line.rstrip().endswith(("：", ":")):
            continue
        end = i
        indent = len(line) - len(line.lstrip())
        while end + 1 < len(lines):
            following = lines[end + 1]
            if not following.strip() or len(following) - len(following.lstrip()) <= indent:
                break
            end += 1
        if not any("[[" in lines[j] for j in range(i, end + 1)):
            lines[end] += "[[0]]"
    # 纯编号清单也可能只漏掉中间一项。不要把它后面的标签移给它。
    plain = re.sub(r"\[\[[0-9]+\]\]", "", text)
    if len(plain.split()) > 1 and all(_CODES.fullmatch(x) for x in plain.split()):
        return _CODES.sub(lambda m: m[0] if text[m.end():].lstrip().startswith("[[")
                          else m[0] + "[[0]]", text)
    return "\n".join(lines)


def review(text, scope):
    _, parts, _ = _parse(text, scope)
    if 0 in parts and (scope.read or scope.listed):
        return ("【引用修正】原回答存在无效或缺失的原信标记。只修复标记，保留原文字和顺序。"
                "每个结果紧跟工具已提供的 cite，如 [[3]]，编号清单也逐项引用。禁止猜测、调用工具或补充解释。"
                "无法核实时保留 [[0]]。返回完整回答。")
    return None


def _anchors(parts, refs):
    # 只忽略空白差异。已核实的引用不得在修正时被换掉或移到另一项。
    pos = 0
    for part in parts:
        if isinstance(part, str):
            pos += len("".join(part.split()))
        elif part:
            yield pos, refs[part - 1]


def accept_revision(original, candidate, scope):
    before, previous, old_refs = _parse(original, scope)
    after, parts, refs = _parse(candidate, scope)
    return (0 not in parts and bool(refs) and "".join(before.split()) == "".join(after.split())
            and set(_anchors(previous, old_refs)) <= set(_anchors(parts, refs)))


def finalize(text, scope):
    clean, parts, scope.selected = _parse(text, scope)
    return clean, parts


def _parse(text, scope):
    """以最终文本为准，忽略早期工具轮次的临时输出。正整数是卡片序号，0 表示失效。"""
    parser = CitationParser()
    text = _mark_missing(text, scope)
    parts, selected = [], {}
    group = set()
    for token in parser.feed(text) + parser.finish():
        if isinstance(token, str):
            if token.strip() or "\n" in token:
                group.clear()
            parts.append(token)
            continue
        try:
            ref = scope.citation_source(token).ref
        except ToolError:
            parts.append(0)
            continue
        if ref not in selected and len(selected) >= MAX_SOURCES:
            parts.append(0)
            continue
        if ref in group:
            continue
        group.add(ref)
        parts.append(selected.setdefault(ref, len(selected) + 1))
    clean = "".join(p for p in parts if isinstance(p, str))
    if not clean.strip():
        clean = "未生成有效的回答文字。"
        parts = [clean, *(p for p in parts if isinstance(p, int))]
    return clean, parts, tuple(selected)


def encode_offsets(answer, parts, count):
    """偏移量按 Python 字符计算，前端只消费已切好的片段。"""
    if parts is None:
        return None
    offsets = []
    pos = 0
    for part in parts:
        if isinstance(part, str):
            if not answer.startswith(part, pos):
                raise ValueError("引用与回答文字不一致")
            pos += len(part)
        elif type(part) is int and 0 <= part <= count:
            offsets.append((pos, part))
        else:
            raise ValueError("引用序号越界")
    if pos != len(answer):
        raise ValueError("回答文字不完整")
    return json.dumps(offsets, separators=(",", ":"))


def restore_parts(answer, raw, count):
    """旧版保持底部卡片。损坏的布局不猜测锚点。"""
    if raw is None:
        return None
    try:
        offsets = json.loads(raw)
        if not isinstance(offsets, list):
            return None
        parts = []
        start = 0
        for pair in offsets:
            if not isinstance(pair, list) or len(pair) != 2:
                return None
            pos, ordinal = pair
            if (type(pos) is not int or type(ordinal) is not int
                    or not start <= pos <= len(answer) or not 0 <= ordinal <= count):
                return None
            if start < pos:
                parts.append(answer[start:pos])
            parts.append(ordinal)
            start = pos
        if start < len(answer):
            parts.append(answer[start:])
        return parts
    except (ValueError, RecursionError):
        return None


def citation_groups(parts):
    """紧邻或仅隔水平空白的标签属于同一项。0 保留失效位置。"""
    groups = []
    new_item = True
    for part in parts or ():
        if isinstance(part, str):
            if part.strip() or "\n" in part:
                new_item = True
        else:
            if new_item:
                groups.append([])
                new_item = False
            groups[-1].append(part)
    return groups
