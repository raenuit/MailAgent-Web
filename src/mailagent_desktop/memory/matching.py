"""手动写入与整理共用内容去重。"""
import unicodedata


def content_key(text: str) -> str:
    # 保留大小写、数字、符号和否定词，避免误合并 C 与 C++ 等不同内容。
    compact = " ".join(unicodedata.normalize("NFC", text).split())
    return compact.rstrip("。").rstrip() or compact
