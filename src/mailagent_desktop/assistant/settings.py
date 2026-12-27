"""模型配置和邮箱授权。仅显式测试或已授权的业务操作可以取得密钥。"""
import asyncio
import secrets
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import urlsplit

import anyio
from fastapi import HTTPException
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam, ChatCompletionToolParam
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.orm import undefer

from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.llm.client import DeltaHandler, ModelClient
from mailagent_desktop.llm.openai_client import OpenAIClient
from mailagent_desktop.llm.practice import ENDPOINT as PRACTICE_ENDPOINT, PracticeClient
from mailagent_desktop.memory.repository import revoke_memory
from mailagent_desktop.memory.retrieval import Snapshot
from mailagent_desktop.storage.secrets import CredentialError, dpapi

from .models import AIGrant, ModelSettings

LOCAL = {"localhost", "127.0.0.1", "::1"}


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    revision: str | None = None
    base_url: str = Field(min_length=1, max_length=512)
    model: str = Field(min_length=1, max_length=160)
    api_key: SecretStr | None = None
    account_ids: list[Annotated[int, Field(gt=0, le=2**63 - 1)]] = Field(default_factory=list)

    @field_validator("base_url")
    @classmethod
    def endpoint(cls, value: str) -> str:
        url = urlsplit(value)
        if (not url.hostname or url.username is not None or url.port == 0
                or any(c in value for c in "?#\\") or any(c.isspace() for c in value)
                or not value.isascii() or not value.isprintable()
                or not (url.scheme == "https" or url.scheme == "http" and url.hostname in LOCAL)):
            raise ValueError("服务地址无效")
        return value.rstrip("/")

    @field_validator("api_key")
    @classmethod
    def valid_key(cls, value: SecretStr | None):
        if value is not None:
            key = value.get_secret_value()
            if not 1 <= len(key) <= 4096 or not all(33 <= ord(c) <= 126 for c in key):
                raise ValueError("密钥格式无效")
        return value


def _context(url: str) -> bytes:
    return b"MailAgent:model-key:v1:" + url.encode()


async def _client(url: str, model: str, key: SecretStr | None, blob: bytes | None):
    if key is not None:
        plain = key.get_secret_value()
    elif blob:
        plain = (await asyncio.to_thread(dpapi, blob, _context(url), protect=False)).decode()
    elif urlsplit(url).hostname in LOCAL:
        plain = "local"
    else:
        raise CredentialError("远程服务缺少密钥")
    return OpenAIClient(base_url=url, model=model, api_key=plain)


def authorized_settings(ids: frozenset[int]):
    # account_id 是主键，数量相等说明本次任务的每个邮箱仍有授权。
    grants = select(func.count()).select_from(AIGrant).where(
        AIGrant.account_id.in_(ids), AIGrant.settings_id == ModelSettings.id,
    ).scalar_subquery()
    return select(ModelSettings).where(grants == len(ids))


class _TaskClient:
    def __init__(self, sessions, ids: frozenset[int], revision: str, client: ModelClient, *, config_revision=None):
        self._sessions = sessions
        self._ids = ids
        self._revision = revision
        self._config_revision = config_revision
        self._client = client
        self._closed = False
        self.memory: Snapshot | None = None

    async def chat(self, messages: list[ChatCompletionMessageParam], *,
                   tools: list[ChatCompletionToolParam] | None = None,
                   max_tokens: int = 1024, on_delta: DeltaHandler | None = None) -> ChatCompletion:
        if self._closed:
            raise RuntimeError("模型任务已结束")
        # 包括首次发送，避免解密或工具执行期间配置已发生变化。
        async with self._sessions() as db:
            if self._config_revision is not None:
                config = await asyncio.to_thread(db.info["practice_config"])
                if config[2] != self._config_revision:
                    raise PermissionError("DeepSeek 配置已变化，请重新提问")
            config_row = (await db.execute(authorized_settings(self._ids).with_only_columns(
                ModelSettings.revision, ModelSettings.base_url))).one_or_none()
            if not config_row or config_row.revision != self._revision:
                raise PermissionError("模型配置或邮箱授权已变更，请重新发起任务")
            if self.memory:
                await self.memory.verify_consent(db, config_row.base_url)
        options = {"on_delta": on_delta} if on_delta else {}
        return await self._client.chat(messages, tools=tools, max_tokens=max_tokens, **options)

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            with anyio.CancelScope(shield=True):
                await self._client.aclose()


@asynccontextmanager
async def authorized_client(sessions, account_ids: Iterable[int], *,
                            memory_scope: tuple[str, str, int] | None = None) -> AsyncIterator[_TaskClient]:
    """一次摘要、问答或拟稿独享一个客户端。只传入本次实际使用的邮箱集合。"""
    ids = frozenset(account_ids)
    if not ids and memory_scope is None:
        raise PermissionError("未选择已授权邮箱")
    async with sessions() as db:
        config = db.info.get("practice_config")
        row = await db.scalar(authorized_settings(ids).options(undefer(ModelSettings.key_ciphertext)))
    if row is None or (memory_scope and (row.base_url, row.revision) != memory_scope[:2]):
        raise PermissionError("此邮箱未启用 AI 或模型配置已变化")
    config_revision = None
    if config:
        url, model, config_revision, blob = await asyncio.to_thread(config)
        if row.base_url != url:
            raise PermissionError("练习库的模型服务地址与当前配置不一致")
        client = await _client(url, model, None, blob)
    elif row.base_url == PRACTICE_ENDPOINT:
        client = PracticeClient()
    else:
        client = await _client(row.base_url, row.model, None, row.key_ciphertext)
    task = _TaskClient(sessions, ids, row.revision, client, config_revision=config_revision)
    if memory_scope:
        task.memory = Snapshot(None, memory_scope[2], ())
    try:
        yield task
    finally:
        await task.aclose()


async def public_settings(db):
    row = await db.get(ModelSettings, 1)
    if not row:
        return None
    ids = await db.scalars(select(AIGrant.account_id).order_by(AIGrant.account_id))
    return dict(revision=row.revision, model=row.model, base_url=row.base_url,
                account_ids=list(ids))


async def _current(db, revision):
    row = await db.get(ModelSettings, 1, options=[undefer(ModelSettings.key_ciphertext)])
    if (row.revision if row else None) != revision:
        raise HTTPException(409, "配置已变更，请重新打开设置")
    return row


def _previous_key(row, data):
    if data.api_key:
        return None
    if row and row.base_url == data.base_url:
        return row.key_ciphertext
    if urlsplit(data.base_url).hostname in LOCAL:
        return None
    raise HTTPException(422, "请为当前服务地址填写新的 API Key")


async def test_client(sessions, data):
    async with sessions() as db:
        blob = _previous_key(await _current(db, data.revision), data)
    return await _client(data.base_url, data.model, data.api_key, blob)


async def save_settings(sessions, data):
    encrypted = None
    if data.api_key:
        encrypted = await asyncio.to_thread(
            dpapi, data.api_key.get_secret_value().encode(), _context(data.base_url), protect=True,
        )
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        row = await _current(db, data.revision)
        blob = encrypted or _previous_key(row, data)
        ids = set(data.account_ids)
        if row and row.base_url != data.base_url and ids:
            raise HTTPException(422, "更换服务地址时请先关闭全部邮箱授权，保存后再选择邮箱")
        if ids:
            bound = await db.scalars(select(EmailAccount.id).where(
                EmailAccount.id.in_(ids), EmailAccount.provider != "demo"))
            if set(bound) != ids:
                raise HTTPException(409, "邮箱列表已变更，请刷新页面")
        if row and row.base_url != data.base_url:
            await revoke_memory(db)
        if not row:
            row = ModelSettings(id=1)
            db.add(row)
        row.revision = secrets.token_hex(16)
        row.base_url, row.model, row.key_ciphertext = data.base_url, data.model, blob or b""
        await db.flush()
        await db.execute(delete(AIGrant))
        db.add_all(AIGrant(account_id=i, settings_id=1) for i in ids)
        await db.flush()
        return await public_settings(db)


async def clear_settings(sessions, revision):
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        row = await _current(db, revision)
        if row:
            await revoke_memory(db)
            await db.delete(row)
