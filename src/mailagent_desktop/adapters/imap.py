import asyncio
import imaplib
import re
import ssl
import socket
from contextlib import contextmanager
from functools import partial
from collections.abc import Iterator

from pydantic import SecretStr

from mailagent_desktop.sync_timing import sync_stage

from .base import (
    AuthorizationRejected, BaseEmailAdapter, BodyParseError, MailboxChanged, MessageMissing,
    MessageTooLarge, ProviderUnavailable, TemporaryProviderError,
)
from .body import decode_transfer, render_text
from .parts import Part, Structure, parse_structure
from .metadata import EmailBatch, SyncCursor, parse_message
from .providers import IMAPSettings

MAX_MESSAGE_BYTES = 8 * 1024 * 1024


@contextmanager
def _imap_step(stage: str):
    """报告失败阶段，不回显服务器原文、邮箱地址或凭证。"""
    error = TemporaryProviderError
    try:
        yield
    except TimeoutError:
        reason = "请求超时"
    except socket.gaierror:
        reason = "域名解析失败"
    except ssl.SSLError:
        error = ProviderUnavailable
        reason = "TLS 连接或证书验证失败"
    except (imaplib.IMAP4.abort, ConnectionError):
        reason = "连接中断"
    except imaplib.IMAP4.error:
        error = ProviderUnavailable
        reason = "IMAP 命令被拒绝或响应异常"
    except OSError:
        reason = "网络异常"
    else:
        return
    raise error(f"{stage}失败（{reason}）") from None


class IMAPAdapter(BaseEmailAdapter):
    def __init__(self, settings: IMAPSettings):
        self.settings = settings

    async def inbox_count(self, address: str, credential: SecretStr) -> int:
        # 在工作线程中验证登录并读取收件箱邮件数，供绑定时使用。
        # imaplib 是同步库，整次连接在同一个工作线程内打开、使用和关闭。
        return await asyncio.to_thread(self._inbox_count, address, credential)

    def _inbox_count(self, address: str, credential: SecretStr) -> int:
        # 登录邮箱并以只读方式打开收件箱，返回邮件总数。
        with self._connect(address, credential) as mailbox:
            return self._select_inbox(mailbox)

    @staticmethod
    def _select_inbox(mailbox: imaplib.IMAP4_SSL) -> int:
        # 只读选中 INBOX 并解析服务器返回的邮件数。
        with _imap_step("打开收件箱 SELECT"):
            status, data = mailbox.select("INBOX", readonly=True)
        if status != "OK":
            raise AuthorizationRejected
        if not data or not isinstance(data[0], bytes) or not data[0].isdigit():
            raise ProviderUnavailable("收件箱数量响应异常")
        return int(data[0])

    @staticmethod
    def _uid_validity(mailbox) -> int:
        # 读取刚选中的文件夹版本，供同步和正文读取共同使用。
        _, values = mailbox.response("UIDVALIDITY")
        if not values or not isinstance(values[0], bytes) or not values[0].isdigit():
            raise ProviderUnavailable("缺少 UIDVALIDITY")
        version = int(values[0])
        if not 1 <= version < 2**32:
            raise ProviderUnavailable("无效的 UIDVALIDITY")
        return version

    async def fetch_reply_headers(self, address, credential, *, uid_validity, uid):
        def fetch():
            with self._connect(address, credential) as mailbox:
                self._select_inbox(mailbox)
                if self._uid_validity(mailbox) != uid_validity:
                    raise MailboxChanged
                return self._fetch_headers(mailbox, [uid])[0]

        return await asyncio.to_thread(fetch)

    async def fetch_body(
        self, address: str, credential: SecretStr, *, uid_validity: int, uid: int,
    ) -> str:
        # 在工作线程内完成阻塞的 IMAP 请求和 MIME 解析。
        return await asyncio.to_thread(self._fetch_body, address, credential, uid_validity, uid)

    def _fetch_body(self, address, credential, uid_validity, uid) -> str:
        with self.body_reader(address, credential, uid_validity=uid_validity) as read:
            return read(uid)

    @contextmanager
    def body_reader(self, address, credential, *, uid_validity):
        # 在同一只读连接中先核对版本，再按 UID 读取，避免读到重新编号的其他邮件。
        with self._connect(address, credential) as mailbox:
            self._select_inbox(mailbox)
            if self._uid_validity(mailbox) != uid_validity:
                raise MailboxChanged
            yield PartReader(mailbox)

    @contextmanager
    def header_reader(self, address, credential, *, cursor=None):
        with self._connect(address, credential) as mailbox:
            count = self._select_inbox(mailbox)
            version = self._uid_validity(mailbox)
            sync_stage("检查邮件编号")
            if cursor is not None and cursor.uid_validity == version:
                uids = self._new_uids(mailbox, count, cursor.last_uid)
                yield version, count, uids, partial(self._fetch_headers, mailbox)
                return
            # 分段查询邮件序号对应的 UID，避免大邮箱一次 SEARCH ALL 响应过长。
            uids = []
            for start in range(1, count + 1, 2000):
                end = min(count, start + 1999)
                block = self._search_uids(mailbox, end, end - start + 1, True, 0)
                if len(block) != end - start + 1 or (uids and block[0] <= uids[-1]):
                    raise ProviderUnavailable("收件箱编号发生变化，请重试")
                uids.extend(block)
            yield version, count, uids, partial(self._fetch_headers, mailbox)

    async def fetch_emails(
        self, address: str, credential: SecretStr, *,
        cursor: SyncCursor | None = None, limit: int = 20,
    ) -> EmailBatch:
        # 把阻塞的 IMAP 读取交给工作线程，异步返回一批邮件和下一次同步位置。
        if not 1 <= limit <= 20:
            raise ValueError("每批读取 1 到 20 封邮件")
        return await asyncio.to_thread(self._fetch_emails, address, credential, cursor, limit)

    def _fetch_emails(self, address, credential, cursor, limit) -> EmailBatch:
        # 根据 UID 版本和上次进度，选择首次读取或增量读取。
        with self._connect(address, credential) as mailbox:
            count = self._select_inbox(mailbox)
            version = self._uid_validity(mailbox)
            initial = cursor is None or cursor.uid_validity != version
            last_uid = 0 if initial else cursor.last_uid
            if not count or last_uid == 2**32 - 1:
                return EmailBatch([], SyncCursor(version, last_uid), False)

            if initial:
                uids = self._search_uids(mailbox, count, limit, True, 0)
            else:
                uids = self._new_uids(mailbox, count, last_uid)
            if initial and len(uids) != min(limit, count):
                raise ProviderUnavailable("收件箱在读取时发生变化，请重试")
            if not uids:
                return EmailBatch([], SyncCursor(version, last_uid), False)

            # 增量按从小到大的顺序取一批，避免跳过尚未处理的新邮件。
            selected = uids[:limit]
            messages = self._fetch_headers(mailbox, selected)
            return EmailBatch(messages, SyncCursor(version, selected[-1]), len(uids) > limit)

    def _new_uids(self, mailbox, count, last_uid):
        if not count or last_uid == 2**32 - 1:
            return []
        # UIDNEXT 只是无新信时的快捷判断，不能用它推进同步游标。
        _, values = mailbox.response("UIDNEXT")
        if (values and isinstance(values[0], bytes) and values[0].isdigit()
                and int(values[0]) == last_uid + 1):
            return []
        return self._search_uids(mailbox, count, count, False, last_uid)

    @staticmethod
    def _search_uids(mailbox, count, limit, initial, last_uid):
        # 查询候选邮件的 UID，过滤旧记录、去重并升序排列。
        stage = "首次查询 UID SEARCH" if initial else "增量查询 UID SEARCH"
        with _imap_step(stage):
            if initial:
                # 首次按邮件序号选最后一段，不能假定 UID 连续。
                span = f"{max(1, count - limit + 1)}:{count}"
                status, data = mailbox.uid("SEARCH", None, span)
            else:
                try:
                    status, data = mailbox.uid("SEARCH", None, "UID", f"{last_uid + 1}:*")
                except imaplib.IMAP4.abort:
                    raise
                except imaplib.IMAP4.error as exc:
                    # imaplib 遇到 BAD 会抛异常。只对命令不兼容回退，断线不重试。
                    if "BAD" not in str(exc).upper():
                        raise
                    status, data = "BAD", None
                if status in ("BAD", "NO"):
                    # 只取编号，不下载正文；必须保留所有待处理 UID，不能只看最后 20 封。
                    sync_stage("兼容查询全部编号")
                    with _imap_step("兼容查询 UID SEARCH ALL"):
                        status, data = mailbox.uid("SEARCH", None, "ALL")
                    stage = "兼容查询 UID SEARCH ALL"
        if status != "OK" or not data or not isinstance(data[0], bytes):
            raise ProviderUnavailable(f"{stage}失败（未返回有效编号列表）")
        parts = data[0].split()
        if any(not part.isdigit() or not 1 <= int(part) < 2**32 for part in parts):
            raise ProviderUnavailable("邮件编号异常")
        # IMAP 范围起点超过最大 UID 时，星号仍可能匹配最后一封旧邮件。
        return sorted({int(part) for part in parts if int(part) > last_uid})

    @staticmethod
    def _fetch_headers(mailbox, uids):
        # 批量读取邮件头，检查结果是否完整并按请求的 UID 顺序返回。
        with _imap_step("读取邮件头 UID FETCH"):
            status, data = mailbox.uid(
                "FETCH", ",".join(map(str, uids)),
                "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO CC "
                "REPLY-TO MESSAGE-ID IN-REPLY-TO REFERENCES)])",
            )
        if status != "OK" or not data:
            raise ProviderUnavailable("邮件头读取失败")
        messages = {}
        for index, item in enumerate(data):
            if not isinstance(item, tuple):
                continue
            attributes, headers = item
            # 部分服务器在邮件头字面量之后才返回 UID。
            if index + 1 < len(data) and isinstance(data[index + 1], bytes):
                attributes += b" " + data[index + 1]
            try:
                message = parse_message(attributes, headers)
            except (ValueError, IndexError, OverflowError, TypeError):
                raise ProviderUnavailable("邮件元数据解析失败") from None
            if message.uid in messages:
                raise ProviderUnavailable("邮件头响应包含重复编号")
            messages[message.uid] = message
        if set(messages) != set(uids):
            raise ProviderUnavailable("邮件返回不完整，请重试")
        return [messages[uid] for uid in uids]

    @contextmanager
    def _connect(self, address: str, credential: SecretStr) -> Iterator[imaplib.IMAP4_SSL]:
        # 建立加密连接并登录邮箱，退出上下文时关闭连接。
        sync_stage("IMAP 连接及登录")
        with _imap_step("建立或关闭 IMAP 连接"):
            with imaplib.IMAP4_SSL(
                self.settings.host, self.settings.port,
                ssl_context=ssl.create_default_context(), timeout=12,
            ) as mailbox:
                with _imap_step("邮箱登录 LOGIN"):
                    try:
                        mailbox.login(address, credential.get_secret_value())
                    except imaplib.IMAP4.abort:
                        raise
                    except imaplib.IMAP4.error:
                        raise AuthorizationRejected from None
                try:
                    sync_stage("打开收件箱")
                    yield mailbox
                finally:
                    sync_stage("断开连接")


class PartReader:
    """一次登录内按编号读结构和选定的 MIME 部分。"""

    def __init__(self, mailbox):
        self.mailbox = mailbox

    def _fetch(self, uid, fields):
        stage = "读取邮件结构" if fields == "BODYSTRUCTURE" else "读取邮件分段"
        with _imap_step(stage):
            status, data = self.mailbox.uid("FETCH", str(uid), f"(UID {fields})")
        if status != "OK":
            raise ProviderUnavailable("邮件部分读取失败")
        if not data or data == [None]:
            raise MessageMissing
        return data

    def structure(self, uid: int) -> Structure:
        return parse_structure(self._fetch(uid, "BODYSTRUCTURE"), uid)

    def section(self, uid: int, part: Part, limit: int, *, body=False) -> bytes:
        if not re.fullmatch(r"[1-9]\d*(?:\.[1-9]\d*)*", part.part_id):
            raise ProviderUnavailable("邮件部分编号无效")
        # 正文只按实际返回内容解码，BODYSTRUCTURE 的声明大小仅用于附件校验。
        if not body:
            if part.size_bytes > limit:
                raise MessageTooLarge
            if not part.size_bytes:
                return b""
        data = self._fetch(uid, f"BODY.PEEK[{part.part_id}]<0.{limit + 1}>")
        for index, item in enumerate(data):
            if not isinstance(item, tuple):
                continue
            attributes, raw = item
            if index + 1 < len(data) and isinstance(data[index + 1], bytes):
                attributes += b" " + data[index + 1]
            match = re.search(rb"\bUID +(\d+)\b", attributes, re.I)
            section = re.search(rb"BODY\[([\d.]+)\](?:<(\d+)>)?", attributes, re.I)
            if (not match or int(match[1]) != uid or not isinstance(raw, bytes)
                    or not section or section[1].decode() != part.part_id or section[2] not in (None, b"0")):
                raise ProviderUnavailable("邮件部分与请求不匹配")
            if len(raw) > limit:
                raise MessageTooLarge
            if not body and len(raw) != part.size_bytes:
                raise ProviderUnavailable("邮件部分长度不匹配")
            try:
                return decode_transfer(raw, part.encoding)
            except ValueError:
                raise BodyParseError("传输编码错误") from None
        raise ProviderUnavailable("邮件部分响应异常")

    def text(self, uid: int, structure: Structure) -> str:
        failure = None
        for part in structure.bodies:
            try:
                data = self.section(uid, part, MAX_MESSAGE_BYTES, body=True)
                text = render_text(data, part.charset, part.content_type == "text/html")
                if text:
                    return text
            except (MessageTooLarge, BodyParseError) as exc:
                failure = exc
            except (ValueError, TypeError, IndexError, AssertionError, RecursionError, LookupError):
                failure = BodyParseError("正文解析失败")
        if failure:
            raise failure
        return ""

    def __call__(self, uid: int) -> str:
        return self.text(uid, self.structure(uid))
