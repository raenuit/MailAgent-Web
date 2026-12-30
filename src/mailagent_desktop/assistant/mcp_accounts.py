"""通过 mcp-email-server 官方管理 CLI 管理外部邮箱账号。

设计原则：
- MailAgent 本机 SQLite（7 张表）绝不保存邮箱地址、授权码或服务器密码；
- 账号元信息保存在 mcp-email-server 的受管目录（默认 ~/.config/mcp-email-server/catalog.sqlite3），
  授权码/密码通过 --password-stdin 经内存管道交给 mcp-email-server 存入系统凭据管理器（OS Keyring）；
- 解除绑定时调用 account remove（软移除并自动清理凭据管理器中的密钥），并透出清理状态；
- 任何报错、日志或响应都不会回显密码或原始 stderr 堆栈。
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .mcp_client import MCPServerConfig

CLI_TIMEOUT_SECONDS = 30.0
NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$")
EMAIL_RE = re.compile(r"^[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+$")
HOST_RE = re.compile(r"^[a-zA-Z0-9.-]+$")
DEFAULT_CONFIG_FILE = Path("~/.config/mcp-email-server/config.toml")

EMAIL_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "qq",
        "label": "QQ 邮箱",
        "domains": ["qq.com", "foxmail.com"],
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "imap_ssl": True,
        "imap_starttls": False,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "smtp_ssl": True,
        "smtp_starttls": False,
        "drafts_mailbox": "Drafts",
        "hint": "密码请填写 QQ 邮箱设置中生成的 16 位 IMAP/SMTP 授权码。",
    },
    {
        "id": "163",
        "label": "网易 163 邮箱",
        "domains": ["163.com"],
        "imap_host": "imap.163.com",
        "imap_port": 993,
        "imap_ssl": True,
        "imap_starttls": False,
        "smtp_host": "smtp.163.com",
        "smtp_port": 465,
        "smtp_ssl": True,
        "smtp_starttls": False,
        "hint": "密码请填写 163 邮箱开启 IMAP/SMTP 后生成的授权密码。",
    },
    {
        "id": "126",
        "label": "网易 126 邮箱",
        "domains": ["126.com"],
        "imap_host": "imap.126.com",
        "imap_port": 993,
        "imap_ssl": True,
        "imap_starttls": False,
        "smtp_host": "smtp.126.com",
        "smtp_port": 465,
        "smtp_ssl": True,
        "smtp_starttls": False,
        "hint": "密码请填写 126 邮箱开启 IMAP/SMTP 后生成的授权密码。",
    },
    {
        "id": "gmail",
        "label": "Gmail",
        "domains": ["gmail.com", "googlemail.com"],
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_ssl": True,
        "imap_starttls": False,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "smtp_ssl": True,
        "smtp_starttls": False,
        "hint": "需使用 Google 账号两步验证生成的 16 位应用专用密码。",
    },
    {
        "id": "outlook",
        "label": "Outlook / Hotmail",
        "domains": ["outlook.com", "hotmail.com", "live.com"],
        "imap_host": "outlook.office365.com",
        "imap_port": 993,
        "imap_ssl": True,
        "imap_starttls": False,
        "smtp_host": "smtp.office365.com",
        "smtp_port": 587,
        "smtp_ssl": False,
        "smtp_starttls": True,
        "hint": "个人微软邮箱可能要求 OAuth，如提示认证失败请改用支持应用密码的邮箱。",
    },
)

_ERROR_MESSAGES = {
    "invalid_input": "填写的邮箱信息不符合要求，请检查账号代号、邮箱地址和服务器配置。",
    "revision_conflict": "邮箱账号状态已变化，请刷新列表后重试。",
    "managed_catalog_unavailable": "外部邮箱目录暂不可用，请确认 mcp-email-server 正常安装且目录权限正确。",
    "managed_mode_required": "当前尚未初始化外部邮箱目录，请重试添加或检查本机配置。",
    "account_not_found": "未找到该邮箱账号，请刷新列表后重试。",
    "duplicate_account": "该账号代号已存在，请换一个代号。",
    "account_exists": "该账号代号已存在，请换一个代号。",
    "auth_failed": "认证失败，请核对邮箱地址与授权码（不是网页登录密码）。",
    "authentication_failed": "认证失败，请核对邮箱地址与授权码（不是网页登录密码）。",
    "connectivity_failed": "连接邮件服务器失败，请检查 IMAP/SMTP 地址、端口、加密方式和网络。",
    "timeout": "连接邮件服务器超时，请检查网络或代理设置后重试。",
    "keyring_unavailable": "系统凭据管理器不可用，无法安全保存授权码。",
    "storage_error": "写入外部邮箱目录失败，请检查磁盘空间与本机用户权限。",
}


class MCPAccountError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _clean_secret(value: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("授权码不能包含换行或控制字符")
    if not value.strip():
        raise ValueError("授权码不能为空")
    return value


class AccountCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=512)
    name: str | None = Field(default=None, max_length=40)
    full_name: str | None = Field(default=None, max_length=120)
    imap_host: str = Field(min_length=1, max_length=253)
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_ssl: bool = True
    imap_starttls: bool = False
    smtp_host: str | None = Field(default=None, max_length=253)
    smtp_port: int = Field(default=465, ge=1, le=65535)
    smtp_ssl: bool = True
    smtp_starttls: bool = False
    smtp_password: str | None = Field(default=None, max_length=512)
    drafts_mailbox: str | None = Field(default=None, max_length=255)

    @field_validator("email")
    @classmethod
    def _validate_email(cls, v: str) -> str:
        if not EMAIL_RE.match(v):
            raise ValueError("邮箱地址格式不正确")
        return v

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if not NAME_RE.match(v):
            raise ValueError("账号代号仅支持字母、数字、下划线和短横线，且以字母或数字开头")
        return v

    @field_validator("imap_host")
    @classmethod
    def _validate_imap_host(cls, v: str) -> str:
        if not HOST_RE.match(v):
            raise ValueError("IMAP 服务器地址格式不正确")
        return v

    @field_validator("smtp_host")
    @classmethod
    def _validate_smtp_host(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if not HOST_RE.match(v):
            raise ValueError("SMTP 服务器地址格式不正确")
        return v

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v: str) -> str:
        return _clean_secret(v)

    @field_validator("smtp_password")
    @classmethod
    def _validate_smtp_password(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        return _clean_secret(v)

    @field_validator("drafts_mailbox")
    @classmethod
    def _validate_drafts_mailbox(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
            raise ValueError("草稿箱文件夹名称不能包含控制字符")
        return v


class AccountTestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["incoming", "outgoing"] = "incoming"


def cli_prefix(cfg: MCPServerConfig) -> list[str]:
    """去掉 MCPServerConfig.args 末尾的 'stdio' 子命令，得到管理 CLI 调用前缀。"""
    args = list(cfg.args)
    if args and args[-1] == "stdio":
        args = args[:-1]
    return [cfg.command, *args]


def default_catalog_path(env: dict[str, str] | None = None) -> Path:
    source_env = os.environ if env is None else env
    raw_cfg = source_env.get("MCP_EMAIL_SERVER_CONFIG_PATH", "").strip()
    base_cfg = Path(raw_cfg).expanduser() if raw_cfg else DEFAULT_CONFIG_FILE.expanduser()
    return base_cfg.resolve().with_name("catalog.sqlite3")


def derive_account_name(email: str, existing: set[str]) -> str:
    local = email.split("@", 1)[0]
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", local).strip("-_")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"mail-{cleaned}".strip("-_") if cleaned else "mail"
    base = cleaned[:34].lower()
    candidate = base
    idx = 2
    existing_lower = {x.lower() for x in existing}
    while candidate.lower() in existing_lower:
        suffix = f"-{idx}"
        candidate = f"{base[: 40 - len(suffix)]}{suffix}"
        idx += 1
    return candidate


def _map_cli_error(payload: dict[str, Any] | None, *, returncode: int) -> MCPAccountError:
    if isinstance(payload, dict):
        err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        code = str(err.get("code") or "")
        if code in _ERROR_MESSAGES:
            status = 409 if code in ("revision_conflict", "duplicate_account", "account_exists") else (
                404 if code == "account_not_found" else (
                    422 if code == "invalid_input" else 502
                )
            )
            return MCPAccountError(status, _ERROR_MESSAGES[code])
        raw_msg = str(err.get("message") or "").lower()
        if "exist" in raw_msg or "duplicate" in raw_msg:
            return MCPAccountError(409, "该账号代号已存在，请换一个代号。")
        if "auth" in raw_msg or "login" in raw_msg or "credential" in raw_msg:
            return MCPAccountError(502, _ERROR_MESSAGES["auth_failed"])
    if returncode != 0:
        return MCPAccountError(502, "外部邮箱服务命令执行失败，请检查配置与本机安装状态。")
    return MCPAccountError(502, "外部邮箱服务返回了无法解析的响应。")


async def _run_cli(
    cfg: MCPServerConfig,
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    cmd = [*cli_prefix(cfg), *args, "--json"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=cfg.env,
        )
    except FileNotFoundError:
        raise MCPAccountError(503, "未找到 mcp-email-server 可执行文件，请检查本机环境配置。") from None
    except OSError:
        raise MCPAccountError(503, "无法启动 mcp-email-server 管理命令，请检查执行权限。") from None

    input_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
    try:
        stdout_b, _stderr_b = await asyncio.wait_for(proc.communicate(input=input_bytes), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise MCPAccountError(504, "外部邮箱服务响应超时，请稍后重试。") from None

    text = stdout_b.decode("utf-8", errors="replace").strip()
    payload: dict[str, Any] | None = None
    if text:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        payload = parsed
                        break
                except ValueError:
                    continue

    if proc.returncode != 0 or not payload or payload.get("ok") is not True:
        raise _map_cli_error(payload, returncode=proc.returncode or 1)
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


async def _config_status(cfg: MCPServerConfig) -> dict[str, Any]:
    return await _run_cli(cfg, ["config", "status"])


async def _ensure_managed_catalog(cfg: MCPServerConfig) -> dict[str, Any]:
    status = await _config_status(cfg)
    mode = status.get("mode")
    cat_status = status.get("catalog_status")
    if mode == "managed" and cat_status == "available":
        return status
    if cat_status == "unavailable":
        raise MCPAccountError(503, _ERROR_MESSAGES["managed_catalog_unavailable"])
    if mode == "legacy" and cat_status == "not_configured":
        init_res = await _run_cli(cfg, ["config", "init", "--database", str(default_catalog_path(cfg.env))])
        if init_res.get("mode") != "managed":
            raise MCPAccountError(
                409,
                "检测到旧版 legacy 配置文件，暂未自动切换；请先在终端运行 mcp-email-server config import-legacy --apply。",
            )
        return await _config_status(cfg)
    raise MCPAccountError(503, _ERROR_MESSAGES["managed_mode_required"])


async def list_accounts(config: MCPServerConfig | None = None) -> dict[str, Any]:
    cfg = config if config is not None else MCPServerConfig.from_env()
    status = await _config_status(cfg)
    mode = str(status.get("mode") or "legacy")
    cat_status = str(status.get("catalog_status") or "not_configured")
    accounts: list[dict[str, Any]] = []
    if mode == "managed" and cat_status == "available":
        data = await _run_cli(cfg, ["account", "list"])
        raw_accounts = data.get("accounts")
        if isinstance(raw_accounts, list):
            accounts = [item for item in raw_accounts if isinstance(item, dict)]
    return {
        "mode": mode,
        "catalog_status": cat_status,
        "catalog_path": str(default_catalog_path(cfg.env)),
        "accounts": accounts,
        "presets": list(EMAIL_PRESETS),
        "storage_note": "账号元信息由 mcp-email-server 独立保存，授权码存入系统凭据管理器，不写入 MailAgent 数据库。",
    }


async def add_account(payload: AccountCreateInput, config: MCPServerConfig | None = None) -> dict[str, Any]:
    cfg = config if config is not None else MCPServerConfig.from_env()
    await _ensure_managed_catalog(cfg)
    listed = await _run_cli(cfg, ["account", "list"])
    existing_names = {
        str(item["name"]) for item in (listed.get("accounts") or [])
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    account_name = payload.name or derive_account_name(payload.email, existing_names)
    if account_name.lower() in {x.lower() for x in existing_names}:
        raise MCPAccountError(409, f"账号代号「{account_name}」已存在，请换一个代号。")
    full_name = payload.full_name or payload.email.split("@", 1)[0]

    args = [
        "account", "add", account_name,
        "--email", payload.email,
        "--full-name", full_name,
        "--imap-host", payload.imap_host,
        "--imap-port", str(payload.imap_port),
        "--imap-ssl" if payload.imap_ssl else "--no-imap-ssl",
        "--imap-starttls" if payload.imap_starttls else "--no-imap-starttls",
        "--password-stdin",
    ]
    if payload.drafts_mailbox:
        args.extend(["--drafts-mailbox", payload.drafts_mailbox])
    if payload.smtp_host:
        args.extend([
            "--smtp-host", payload.smtp_host,
            "--smtp-port", str(payload.smtp_port),
            "--smtp-ssl" if payload.smtp_ssl else "--no-smtp-ssl",
            "--smtp-starttls" if payload.smtp_starttls else "--no-smtp-starttls",
        ])
        outgoing_pw = payload.smtp_password or payload.password
        stdin_text = f"{payload.password}\n{outgoing_pw}\n"
    else:
        stdin_text = f"{payload.password}\n"

    result = await _run_cli(cfg, args, stdin_text=stdin_text)
    return {
        "name": str(result.get("name") or account_name),
        "email_address": payload.email,
        "has_outgoing": bool(payload.smtp_host),
        "result": result,
    }


async def test_account(
    name: str,
    role: Literal["incoming", "outgoing"] = "incoming",
    config: MCPServerConfig | None = None,
) -> dict[str, Any]:
    if not NAME_RE.match(name):
        raise MCPAccountError(422, "无效的账号代号。")
    cfg = config if config is not None else MCPServerConfig.from_env()
    data = await _run_cli(cfg, ["account", "test", name, role], timeout=40.0)
    return {
        "name": str(data.get("name") or name),
        "role": str(data.get("role") or role),
        "status": str(data.get("status") or "ok"),
        "message": "连接成功" if data.get("status") == "ok" else str(data.get("message") or ""),
    }


async def remove_account(
    name: str,
    expected_revision: int,
    config: MCPServerConfig | None = None,
) -> dict[str, Any]:
    if not NAME_RE.match(name):
        raise MCPAccountError(422, "无效的账号代号。")
    if expected_revision < 1:
        raise MCPAccountError(422, "无效的账号版本号。")
    cfg = config if config is not None else MCPServerConfig.from_env()
    data = await _run_cli(
        cfg,
        ["account", "remove", name, "--expected-revision", str(expected_revision), "--confirm", name],
    )
    return {
        "name": str(data.get("name") or name),
        "revision": int(data.get("revision") or expected_revision),
        "credentials_examined": int(data.get("credentials_examined") or 0),
        "credentials_cleaned": int(data.get("credentials_cleaned") or 0),
        "cleanup_required": int(data.get("cleanup_required") or 0),
    }
