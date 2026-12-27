"""业务层使用的邮箱操作和异常。"""
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING

from pydantic import SecretStr

from .metadata import EmailBatch, EmailMetadata, SyncCursor


if TYPE_CHECKING:
    from .imap import PartReader


class AuthorizationRejected(Exception):
    """凭证无效或没有收件箱访问权限。"""


class ProviderUnavailable(Exception):
    """连接异常或服务商返回了无法处理的响应。"""


class TemporaryProviderError(ProviderUnavailable):
    """连接超时或中断等可稍后重试的网络故障。"""


class MailboxChanged(Exception):
    """服务器上的 UID 版本已变化，必须先重新同步。"""


class BodyParseError(ProviderUnavailable):
    """单封邮件正文无法解析。"""


class MessageMissing(Exception):
    """邮件已从原文件夹移走或删除。"""


class MessageTooLarge(Exception):
    """邮件超过单次读取上限。"""


class BaseEmailAdapter(ABC):
    def header_reader(
        self, address: str, credential: SecretStr, *, cursor: SyncCursor | None = None,
    ) -> AbstractContextManager[tuple[int, int, list[int], Callable[[list[int]], list[EmailMetadata]]]]:
        """一次只读登录，提供版本、可见总数、候选 UID 和分批读取函数。"""
        raise NotImplementedError

    async def fetch_reply_headers(
        self, address: str, credential: SecretStr, *, uid_validity: int, uid: int,
    ) -> EmailMetadata:
        """按 UID 补查一封历史邮件的回复信息。"""
        raise NotImplementedError

    def body_reader(
        self, address: str, credential: SecretStr, *, uid_validity: int,
    ) -> AbstractContextManager["PartReader"]:
        """供同步线程在同一个连接中按 UID 逐封读取。"""
        raise NotImplementedError

    @abstractmethod
    async def fetch_body(
        self, address: str, credential: SecretStr, *, uid_validity: int, uid: int,
    ) -> str:
        """按需读取收件箱中指定版本和 UID 的正文，保留远程已读状态。"""

    @abstractmethod
    async def inbox_count(self, address: str, credential: SecretStr) -> int:
        """只读检查收件箱访问权限，返回邮件数量，空收件箱返回 0。"""

    @abstractmethod
    async def fetch_emails(
        self, address: str, credential: SecretStr, *,
        cursor: SyncCursor | None = None, limit: int = 20,
    ) -> EmailBatch:
        """只读获取一批收件箱元数据，调用方在入库成功后保存进度。"""
