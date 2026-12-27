"""MIME 文本解码和 HTML 转纯文本。只处理内存中的数据，不加载任何 URL。"""
import base64
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
import quopri
import re


def decode_transfer(raw: bytes, encoding: str) -> bytes:
    match encoding.lower():
        case "base64":
            return base64.b64decode(b"".join(raw.split()), validate=True)
        case "quoted-printable":
            return quopri.decodestring(raw)
        case "7bit" | "8bit" | "binary" | "":
            return raw
    raise ValueError("不支持的传输编码")


def decode_text(raw: bytes, charset: str) -> str:
    for codec in (charset, "utf-8-sig", "gb18030"):
        try:
            return raw.decode(codec).lstrip("\ufeff")
        except (UnicodeError, LookupError, ValueError):
            pass
    return raw.decode("utf-8", errors="replace")


class _TextExtractor(HTMLParser):
    hidden = {"script", "style", "head", "template"}
    blocks = {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "hr", "section"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.depth = 0
        self.links = []
        self.cells = []

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.depth += 1
        if self.depth:
            return
        attributes = dict(attrs)
        if tag in self.blocks:
            self.parts.append("\n")
        elif tag == "tr":
            self.cells.append(0)
            self.parts.append("\n")
        elif tag in ("td", "th") and self.cells:
            if self.cells[-1]:
                self.parts.append("\t")
            self.cells[-1] += 1
        elif tag == "a":
            self.links.append(((attributes.get("href") or "").strip(), len(self.parts)))
        elif tag == "img":
            alt = (attributes.get("alt") or "").strip()
            if alt:
                self.parts.append(f"[图片：{alt}]")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            self.depth = max(0, self.depth - 1)
        elif not self.depth:
            if tag in self.blocks:
                self.parts.append("\n")
            elif tag == "tr" and self.cells:
                self.cells.pop()
            elif tag == "a" and self.links:
                url, start = self.links.pop()
                if re.fullmatch(r"https?://[^\s<>]{1,2048}", url, re.I):
                    if "".join(self.parts[start:]).strip() != url:
                        self.parts.append(f" ({url})")

    def handle_data(self, data):
        if not self.depth:
            self.parts.append(data)


def render_text(raw: bytes, charset: str, html: bool) -> str:
    text = decode_text(raw, charset).replace("\r\n", "\n").replace("\r", "\n")
    if html:
        parser = _TextExtractor()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"(?m)^[ \t\u200b\ufeff]+$", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip(" \t\n\u200b\ufeff")


def parse_body(raw: bytes) -> str:
    """处理离线 MIME 样本，与 IMAP 分段解析共用同一渲染方法。"""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    for kind in ("plain", "html"):
        part = message.get_body(preferencelist=(kind,))
        if part is not None:
            text = render_text(part.get_payload(decode=True) or b"",
                               part.get_content_charset() or "", kind == "html")
            if text:
                return text
    return ""
