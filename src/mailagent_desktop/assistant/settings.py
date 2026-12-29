"""模型配置（单例）。仅显式测试或已配置会话可以取得密钥。"""
import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import anyio
from fastapi import HTTPException
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam, ChatCompletionToolParam
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import select
from sqlalchemy.orm import undefer

from mailagent_desktop.llm.client import DeltaHandler, ModelClient
from mailagent_desktop.llm.openai_client import OpenAIClient
from mailagent_desktop.memory.repository import revoke_memory
from mailagent_desktop.memory.retrieval import Snapshot
from mailagent_desktop.storage.secrets import CredentialError, dpapi

from .models import ModelSettings

LOCAL = {"localhost", "127.0.0.1", "::1"}


class SettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    revision: str | None = None
    base_url: str = Field(min_length=1, max_length=512)
    model: str = Field(min_length=1, max_length=160)
    api_key: SecretStr | None = None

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


def authorized_settings():
    return select(ModelSettings).where(ModelSettings.id == 1)


class _TaskClient:
    def __init__(self, sessions, revision: str, base_url: str, client: ModelClient):
        self._sessions = sessions
        self.revision = revision
        self.base_url = base_url
        self._client = client
        self._closed = False
        self.memory: Snapshot | None = None

    async def chat(self, messages: list[ChatCompletionMessageParam], *,
                   tools: list[ChatCompletionToolParam] | None = None,
                   max_tokens: int = 1024, on_delta: DeltaHandler | None = None) -> ChatCompletion:
        if self._closed:
            raise RuntimeError("模型任务已结束")
        # 每次发起请求前实时复核配置版本与长期记忆同意地址，防止运行中途变更。
        async with self._sessions() as db:
            config_row = (await db.execute(authorized_settings().with_only_columns(
                ModelSettings.revision, ModelSettings.base_url))).one_or_none()
            if not config_row or config_row.revision != self.revision:
                raise PermissionError("模型配置已变更，请重新发起任务")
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
async def authorized_client(sessions, *,
                            memory_scope: tuple[str, str, int] | None = None) -> AsyncIterator[_TaskClient]:
    """一次问答或整理任务独享一个模型客户端。"""
    async with sessions() as db:
        row = await db.scalar(authorized_settings().options(undefer(ModelSettings.key_ciphertext)))
    if row is None or (memory_scope and (row.base_url, row.revision) != memory_scope[:2]):
        raise PermissionError("模型配置缺失或已变化，请先在 AI 模型设置中配置")
    client = await _client(row.base_url, row.model, None, row.key_ciphertext)
    task = _TaskClient(sessions, row.revision, row.base_url, client)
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
    return dict(revision=row.revision, model=row.model, base_url=row.base_url)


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
        if row and row.base_url != data.base_url:
            await revoke_memory(db)
        if not row:
            row = ModelSettings(id=1)
            db.add(row)
        row.revision = secrets.token_hex(16)
        row.base_url, row.model, row.key_ciphertext = data.base_url, data.model, blob or b""
        await db.flush()
        return await public_settings(db)


async def clear_settings(sessions, revision):
    async with sessions.begin() as db:
        await db.connection(execution_options={"immediate": True})
        row = await _current(db, revision)
        if row:
            await revoke_memory(db)
            await db.delete(row)
