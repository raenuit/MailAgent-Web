"""IMAP 收件箱的一批元数据，时间按项目约定使用无时区 UTC。"""
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime


@dataclass(frozen=True)
class SyncCursor:
    uid_validity: int
    last_uid: int

    def __post_init__(self):
        # 创建同步游标时校验 UID 版本和位置的取值范围。
        if not (1 <= self.uid_validity < 2**32 and 0 <= self.last_uid < 2**32):
            raise ValueError("无效的 IMAP 同步位置")


@dataclass(frozen=True)
class EmailMetadata:
    uid: int
    subject: str | None
    sender: str | None
    recipients: list[str]
    received_at: datetime
    reply_from: str | None
    reply_to: str | None
    message_id: str | None
    in_reply_to: str | None
    references_header: str | None

    def reply_fields(self) -> dict:
        return dict(reply_from=self.reply_from, reply_to=self.reply_to,
                    message_id=self.message_id, in_reply_to=self.in_reply_to,
                    references_header=self.references_header, reply_headers_checked=True)


@dataclass(frozen=True)
class EmailBatch:
    messages: list[EmailMetadata]
    next_cursor: SyncCursor
    has_more: bool


def parse_message(attributes: bytes, headers: bytes) -> EmailMetadata:
    # 解析单封邮件的 UID、收件时间和邮件头，生成 EmailMetadata。
    uid = re.search(rb"\bUID +(\d+)\b", attributes, re.I)
    date = re.search(rb'\bINTERNALDATE +"([^"]+)"', attributes, re.I)
    if not uid or not date:
        raise ValueError("邮件缺少 UID 或 INTERNALDATE")
    stamp = parsedate_to_datetime(date[1].decode("ascii").replace("-", " ", 2))
    if stamp.tzinfo is None:
        raise ValueError("收件时间缺少时区")
    message = BytesHeaderParser(policy=policy.default).parsebytes(headers)
    # 保留地址原始语法，避免将解码后的显示名误当成第二个地址。
    # None 表示不存在，空字符串表示头存在但为空、重复或损坏。
    def field(name: str) -> str | None:
        values = [v for k, v in message.raw_items() if k.lower() == name]
        if not values:
            return None
        if len(values) != 1:
            return ""
        value = re.sub(r"\r?\n[ \t]+", " ", values[0]).strip()
        if re.search(r"[\x00-\x08\x0a-\x1f\x7f]", value):
            return ""
        return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")

    subject = message.get("Subject")
    sender = message.get("From")
    recipients = [a.addr_spec for field in ("To", "Cc")
                  for header in message.get_all(field, []) for a in header.addresses]
    return EmailMetadata(
        uid=int(uid[1]),
        reply_from=field("from"),
        reply_to="" if message.defects else field("reply-to"),
        message_id=field("message-id"),
        in_reply_to=field("in-reply-to"),
        references_header=field("references"),
        subject=str(subject) if subject is not None else None,
        sender=str(sender) if sender is not None else None,
        recipients=recipients,
        received_at=stamp.astimezone(UTC).replace(tzinfo=None),
    )
