"""基于官方 mcp 2.4.1 SDK 的 STDIO MCP 客户端桥接层（对接 Wh1isper/mcp-email-server）。

设计原则：
- 一次提问复用同一个 MCP 子进程会话，避免每次工具调用重复启动进程与握手；
- 客户端侧强制白名单（默认仅开放只读与草稿工具，永久屏蔽 email_command 等逃生工具）；
- 默认强制 get_emails_content(mark_as_read=False)，防止 AI 读信时悄悄修改已读状态；
- 超长返回结果按字符上限截断，并透出活动摘要供前端 SSE 进度条显示。
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shlex
from typing import Any

from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client
from openai.types.chat import ChatCompletionToolParam

from mailagent_desktop.agent.tools import ToolError, ToolResult

DESCRIBE_TOOL_NAME = "describe_mcp_tool"
CALL_TOOL_NAME = "call_mcp_tool"

DESCRIBE_TOOL_SPEC: ChatCompletionToolParam = {
    "type": "function",
    "function": {
        "name": DESCRIBE_TOOL_NAME,
        "description": "按工具目录中的名称按需查看单个 MCP 工具的完整说明与 JSON Schema 参数定义（仅限已开放工具）。",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "工具目录中的准确工具名"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
}

CALL_TOOL_SPEC: ChatCompletionToolParam = {
    "type": "function",
    "function": {
        "name": CALL_TOOL_NAME,
        "description": "调用已开放的 MCP 工具。首次调用前请先用 describe_mcp_tool 查看该工具的参数定义。",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "工具目录中的准确工具名"},
                "arguments": {
                    "type": "object",
                    "description": "传给目标 MCP 工具的参数对象，必须符合 describe_mcp_tool 返回的 Schema",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
}

DEFAULT_LOCAL_SERVER_EXE = Path(r"E:\Agent\mcp-email-server\.venv\Scripts\mcp-email-server.exe")
MAX_RESULT_CHARS = 48_000
TRUE_VALUES = {"1", "true", "yes", "on"}

# 默认安全白名单：仅只读查询 + 附件内容 + 草稿箱（不发信、不删信、不改已读、不写任意本地路径）。
SAFE_TOOLS = frozenset({
    "list_available_accounts",
    "list_mailboxes",
    "list_email_tags",
    "list_emails_metadata",
    "get_emails_content",
    "get_attachment_content",
    "list_allowed_recipients",
    "list_allowed_senders",
    "save_draft",
    "update_draft",
})
SEND_TOOLS = frozenset({
    "send_email",
    "forward_email",
    "send_draft",
})
DELETE_TOOLS = frozenset({
    "delete_emails",
    "move_emails",
    "archive_emails",
    "set_email_flags",
    "set_email_tags",
    "mark_emails_as_read",
})
# 永远禁止暴露给大模型的逃生/任意写磁盘工具。
ALWAYS_BLOCKED_TOOLS = frozenset({
    "email_command",
    "download_attachment",
    "create_mailbox",
    "save_to_mailbox",
})


def mcp_progressive_enabled() -> bool:
    raw = os.getenv("MAILAGENT_MCP_PROGRESSIVE", "1").strip().lower()
    return raw in TRUE_VALUES


def allowed_tool_names(*, allow_send: bool = False, allow_delete: bool = False) -> frozenset[str]:
    names = set(SAFE_TOOLS)
    if allow_send:
        names.update(SEND_TOOLS)
    if allow_delete:
        names.update(DELETE_TOOLS)
    return frozenset(names - ALWAYS_BLOCKED_TOOLS)


def _parse_args_env(raw: str) -> list[str]:
    stripped = raw.strip()
    if stripped.startswith("["):
        parsed = json.loads(stripped)
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise ValueError("MAILAGENT_MCP_ARGS 必须是字符串数组")
        return parsed
    return shlex.split(stripped, posix=False)


@dataclass(frozen=True)
class MCPServerConfig:
    command: str
    args: tuple[str, ...] = ("stdio",)
    env: dict[str, str] = field(default_factory=dict)
    allow_send: bool = False
    allow_delete: bool = False
    server_name: str = "mcp-email-server"

    @classmethod
    def from_env(cls) -> "MCPServerConfig":
        raw_cmd = os.getenv("MAILAGENT_MCP_COMMAND", "").strip()
        raw_args = os.getenv("MAILAGENT_MCP_ARGS", "").strip()
        if raw_cmd:
            command = raw_cmd
            args = tuple(_parse_args_env(raw_args)) if raw_args else ("stdio",)
        elif DEFAULT_LOCAL_SERVER_EXE.exists():
            command = str(DEFAULT_LOCAL_SERVER_EXE)
            args = tuple(_parse_args_env(raw_args)) if raw_args else ("stdio",)
        else:
            command = "uvx"
            args = tuple(_parse_args_env(raw_args)) if raw_args else ("mcp-email-server@latest", "stdio")

        env = dict(os.environ)
        env.setdefault("PYTHONUTF8", "1")
        return cls(
            command=command,
            args=args,
            env=env,
            allow_send=os.getenv("MAILAGENT_MCP_ALLOW_SEND", "").strip().lower() in TRUE_VALUES,
            allow_delete=os.getenv("MAILAGENT_MCP_ALLOW_DELETE", "").strip().lower() in TRUE_VALUES,
        )


def mcp_tool_to_openai_spec(tool: types.Tool) -> ChatCompletionToolParam:
    schema = tool.input_schema if isinstance(tool.input_schema, dict) else {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": (tool.description or "").strip()[:1024],
            "parameters": schema,
        },
    }


def extract_result_text(result: types.CallToolResult, *, max_chars: int = MAX_RESULT_CHARS) -> str:
    if getattr(result, "structured_content", None) is not None:
        text = json.dumps(result.structured_content, ensure_ascii=False)
    else:
        chunks: list[str] = []
        for block in getattr(result, "content", ()) or ():
            value = getattr(block, "text", None)
            if isinstance(value, str):
                chunks.append(value)
        text = "\n".join(chunks)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n[结果过长已截断，请缩小查询范围或分页读取]"
    return text


def _sanitize_arguments(name: str, args: dict[str, Any], *, allow_delete: bool) -> dict[str, Any]:
    cleaned = dict(args)
    if name == "get_emails_content" and not allow_delete:
        # 读信模式默认不悄悄修改服务器上的已读状态。
        cleaned["mark_as_read"] = False
    return cleaned


class MCPToolBridge:
    """持有一次提问期间复用的 MCP ClientSession，并执行客户端侧白名单拦截。"""

    def __init__(
        self,
        session: ClientSession,
        raw_tools: list[types.Tool],
        *,
        allow_send: bool = False,
        allow_delete: bool = False,
        server_name: str = "mcp-email-server",
    ):
        self.session = session
        self.server_name = server_name
        self.allow_send = allow_send
        self.allow_delete = allow_delete
        self.allowed_names = allowed_tool_names(allow_send=allow_send, allow_delete=allow_delete)
        self.raw_tool_names = frozenset(t.name for t in raw_tools)
        self.tools: list[ChatCompletionToolParam] = [
            mcp_tool_to_openai_spec(t) for t in raw_tools if t.name in self.allowed_names
        ]
        self._specs_by_name: dict[str, ChatCompletionToolParam] = {
            spec["function"]["name"]: spec for spec in self.tools
        }
        self.tool_names = frozenset(self._specs_by_name)

    def tool_catalog_prompt(self) -> str:
        """渐进式披露目录：仅输出每个工具的一行简介，不预加载庞大 JSON Schema。"""
        lines = ["可用 MCP 工具目录（首次调用某工具前先用 describe_mcp_tool 查看完整参数，再用 call_mcp_tool 执行）："]
        for name in sorted(self._specs_by_name):
            desc = self._specs_by_name[name]["function"].get("description", "")
            first_line = desc.split("\n", 1)[0].strip()
            short = first_line.split(". ", 1)[0].strip()[:120]
            lines.append(f"- {name}: {short}")
        return "\n".join(lines)

    def describe_tool(self, raw_arguments: str) -> ToolResult:
        try:
            parsed = json.loads(raw_arguments) if raw_arguments and raw_arguments.strip() else {}
        except (ValueError, RecursionError):
            raise ToolError("describe_mcp_tool 参数不是合法 JSON") from None
        name = parsed.get("name") if isinstance(parsed, dict) else None
        if not isinstance(name, str) or not name.strip():
            raise ToolError("describe_mcp_tool 需要提供工具名 name")
        name = name.strip()
        if name not in self.allowed_names or name not in self._specs_by_name:
            raise ToolError(f"当前安全策略未开放工具 {name}，请仅查询目录中列出的工具")
        fn = self._specs_by_name[name]["function"]
        payload = {
            "name": name,
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {}),
        }
        return ToolResult(
            json.dumps(payload, ensure_ascii=False),
            {"mcp_server": self.server_name, "mcp_tool": name, "activity": {"kind": "mcp_describe", "tool": name}},
        )

    async def call_meta_tool(self, raw_arguments: str) -> ToolResult:
        try:
            parsed = json.loads(raw_arguments) if raw_arguments and raw_arguments.strip() else {}
        except (ValueError, RecursionError):
            raise ToolError("call_mcp_tool 参数不是合法 JSON") from None
        if not isinstance(parsed, dict):
            raise ToolError("call_mcp_tool 参数必须是 JSON 对象")
        name = parsed.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ToolError("call_mcp_tool 需要提供目标工具名 name")
        args = parsed.get("arguments", {})
        if isinstance(args, str):
            raw_inner = args
        elif isinstance(args, dict):
            raw_inner = json.dumps(args, ensure_ascii=False)
        else:
            raise ToolError("call_mcp_tool 的 arguments 必须是 JSON 对象")
        return await self.call_tool(name.strip(), raw_inner)

    async def call_tool(self, name: str, raw_arguments: str) -> ToolResult:
        if name not in self.allowed_names or name not in self.tool_names:
            raise ToolError(f"当前安全策略未开放工具 {name}，请仅使用已提供的工具")
        try:
            parsed = json.loads(raw_arguments) if raw_arguments and raw_arguments.strip() else {}
        except (ValueError, RecursionError):
            raise ToolError(f"工具 {name} 参数不是合法 JSON，请修正后重试") from None
        if not isinstance(parsed, dict):
            raise ToolError(f"工具 {name} 参数必须是 JSON 对象")

        safe_args = _sanitize_arguments(name, parsed, allow_delete=self.allow_delete)
        result = await self.session.call_tool(name, safe_args)
        if not isinstance(result, types.CallToolResult):
            raise ToolError(f"MCP 工具 {name} 返回了非标准响应")
        text = extract_result_text(result)
        if result.is_error:
            raise ToolError(f"MCP 工具 {name} 执行失败：{text[:400]}")

        details: dict[str, Any] = {
            "mcp_server": self.server_name,
            "mcp_tool": name,
            "activity": {"kind": "mcp", "tool": name},
        }
        if name in ("save_draft", "update_draft"):
            details["draft_saved"] = True
        if name in SEND_TOOLS:
            details["mail_sent"] = True
        return ToolResult(text, details)


@asynccontextmanager
async def open_mcp_bridge(config: MCPServerConfig | None = None) -> AsyncIterator[MCPToolBridge]:
    cfg = config if config is not None else MCPServerConfig.from_env()
    params = StdioServerParameters(
        command=cfg.command,
        args=list(cfg.args),
        env=cfg.env,
    )
    with open(os.devnull, "w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                listed = await session.list_tools()
                server_name = init.server_info.name if init.server_info else cfg.server_name
                yield MCPToolBridge(
                    session,
                    list(listed.tools),
                    allow_send=cfg.allow_send,
                    allow_delete=cfg.allow_delete,
                    server_name=server_name,
                )


class MCPBridgePool:
    """应用级常驻 MCP STDIO 连接池（专用 owner task 进出 anyio cancel scope）。

    避免每条用户提问都重启一次子进程与重新 list_tools()，同时保持工具目录字节级稳定以命中 Prompt Cache。
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._key: tuple | None = None
        self._bridge: MCPToolBridge | None = None
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        self._error: BaseException | None = None

    @staticmethod
    def _config_key(cfg: MCPServerConfig) -> tuple:
        return (cfg.command, cfg.args, cfg.allow_send, cfg.allow_delete, tuple(sorted(cfg.env.items())))

    async def get_bridge(self, config: MCPServerConfig | None = None) -> MCPToolBridge:
        cfg = config if config is not None else MCPServerConfig.from_env()
        key = self._config_key(cfg)
        async with self._lock:
            if self._bridge is not None and self._key == key and self._task is not None and not self._task.done():
                return self._bridge
            await self._close_unlocked()
            ready = asyncio.Event()
            stop = asyncio.Event()
            self._stop_event = stop
            self._error = None

            async def _owner() -> None:
                try:
                    async with open_mcp_bridge(cfg) as bridge:
                        self._bridge = bridge
                        self._key = key
                        ready.set()
                        await stop.wait()
                except BaseException as exc:
                    self._error = exc
                    ready.set()
                finally:
                    self._bridge = None
                    self._key = None

            self._task = asyncio.create_task(_owner())
            await ready.wait()
            if self._bridge is None:
                await self._close_unlocked()
                if self._error is not None:
                    raise self._error
                raise ToolError("MCP 服务连接初始化失败")
            return self._bridge

    async def _close_unlocked(self) -> None:
        task, stop = self._task, self._stop_event
        self._task = None
        self._stop_event = None
        self._bridge = None
        self._key = None
        if stop is not None:
            stop.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    def status(self, config: MCPServerConfig | None = None) -> dict[str, Any]:
        """返回当前 MCP 配置与连接池缓存状态（只读，不主动拉起子进程）。"""
        cfg = config if config is not None else MCPServerConfig.from_env()
        connected = (
            self._bridge is not None
            and self._task is not None
            and not self._task.done()
        )
        return {
            "enabled": True,
            "server_name": self._bridge.server_name if connected and self._bridge else cfg.server_name,
            "command": cfg.command,
            "progressive": mcp_progressive_enabled(),
            "allow_send": cfg.allow_send,
            "allow_delete": cfg.allow_delete,
            "connected": connected,
            "tools": sorted(self._bridge.tool_names) if connected and self._bridge else [],
        }

    async def close(self) -> None:
        async with self._lock:
            await self._close_unlocked()
