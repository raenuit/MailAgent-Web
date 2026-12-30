import asyncio
import json
import os
from pathlib import Path as FilePath
import re
import shutil
from typing import Annotated
import uuid

import anyio
from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import UploadFile

from mailagent_desktop.config import database_path
from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.memory.retrieval import MemoryChanged
from mailagent_desktop.skills import SkillRegistry
from mailagent_desktop.storage.secrets import CredentialError

from . import digest, history, mcp_accounts, settings
from .chat import ChatRun
from .conversation import FollowUp
from .history import HistoryConflict, HistoryScope, create_conversation
from .mcp_client import MCPBridgePool
from .mcp_service import ask_mail_mcp
from .models import ModelSettings
from mailagent_desktop.agent.tools import ToolError

router = APIRouter(prefix="/api/assistant")


async def _input(request: Request):
    # 不让 FastAPI 的默认 422 响应回显含密钥的输入。
    try:
        return settings.SettingsInput.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "检查模型名、密钥与服务地址。远程地址需 HTTPS，不能含账号、查询参数或片段。") from None


def _sessions(request: Request):
    return request.app.state.sessions


@router.get("/mcp-status")
async def mcp_status(request: Request):
    pool: MCPBridgePool | None = getattr(request.app.state, "mcp_pool", None)
    if pool is None:
        return {"enabled": True, "connected": False, "tools": []}
    return pool.status()


def _accounts_lock(request: Request) -> asyncio.Lock:
    lock = getattr(request.app.state, "mcp_accounts_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.mcp_accounts_lock = lock
    return lock


AccountKey = Annotated[str, Path(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$")]


class EmailPreviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    account_name: str = Field(min_length=1, max_length=64)
    email_id: str = Field(min_length=1, max_length=128)
    mailbox: str | None = Field(default=None, max_length=255)
    mailbox_role: str | None = Field(default=None, max_length=64)


@router.post("/mcp-email")
async def preview_mcp_email(request: Request):
    try:
        payload = EmailPreviewInput.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "无效的邮件定位参数。") from None
    pool: MCPBridgePool | None = getattr(request.app.state, "mcp_pool", None)
    if pool is None:
        raise HTTPException(503, "MCP 服务尚未初始化。")
    args: dict[str, object] = {
        "account_name": payload.account_name,
        "email_ids": [payload.email_id],
        "mark_as_read": False,
    }
    if payload.mailbox:
        args["mailbox"] = payload.mailbox
    elif payload.mailbox_role:
        args["mailbox_role"] = payload.mailbox_role
    try:
        bridge = await pool.get_bridge()
        result = await bridge.call_tool("get_emails_content", json.dumps(args, ensure_ascii=False))
    except ToolError as exc:
        raise HTTPException(502, str(exc)) from None
    except Exception:
        raise HTTPException(502, "无法连接外部邮箱服务读取正文，请确认 mcp-email-server 正常运行。") from None
    try:
        parsed = json.loads(result.content)
    except ValueError:
        raise HTTPException(502, "邮箱服务返回的正文格式无法解析。") from None
    emails = parsed.get("emails") if isinstance(parsed, dict) else None
    if not isinstance(emails, list) or not emails or not isinstance(emails[0], dict):
        raise HTTPException(404, "未找到该邮件，可能已被移动或删除。")
    item = emails[0]
    raw_atts = item.get("attachments")
    attachments = []
    if isinstance(raw_atts, list):
        for att in raw_atts:
            if isinstance(att, dict):
                attachments.append({
                    "name": str(att.get("filename") or att.get("name") or "未命名附件"),
                    "size": att.get("size"),
                })
            elif isinstance(att, str) and att.strip():
                attachments.append({"name": att.strip(), "size": None})
    return {
        "account_name": payload.account_name,
        "mailbox": str(parsed.get("mailbox") or payload.mailbox or payload.mailbox_role or "INBOX"),
        "email_id": str(item.get("email_id") or payload.email_id),
        "subject": str(item.get("subject") or "（无主题）"),
        "sender": str(item.get("sender") or ""),
        "to": item.get("to") if isinstance(item.get("to"), list) else [],
        "cc": item.get("cc") if isinstance(item.get("cc"), list) else [],
        "date": str(item.get("date") or ""),
        "body": str(item.get("body") or item.get("text") or ""),
        "attachments": attachments,
    }


def _action_lock(request: Request) -> asyncio.Lock:
    lock = getattr(request.app.state, "mcp_action_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.mcp_action_lock = lock
    return lock


class DraftPreviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    account_name: str = Field(min_length=1, max_length=64)
    email_id: str = Field(min_length=1, max_length=128)


class DraftSendInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    account_name: str = Field(min_length=1, max_length=64)
    email_id: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=1, max_length=256)


MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 256 * 1024
_OUTER_ATTACHMENT_ID_RE = re.compile(r"^outer:[1-9][0-9]{0,7}$")
_BAD_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


class DraftAttachmentRemoveInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    account_name: str = Field(min_length=1, max_length=64)
    email_id: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=1, max_length=256)
    attachment_id: str = Field(min_length=7, max_length=14, pattern=r"^outer:[1-9][0-9]{0,7}$")


class EmailDeleteInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    account_name: str = Field(min_length=1, max_length=64)
    email_id: str = Field(min_length=1, max_length=128)
    mailbox: str = Field(default="INBOX", min_length=1, max_length=255)


def _sanitize_upload_filename(raw_name: str | None) -> str:
    base = (raw_name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    cleaned = _BAD_FILENAME_CHARS_RE.sub("_", base).rstrip(" .")
    if not cleaned or cleaned in {".", ".."}:
        return "attachment"
    if len(cleaned) <= 180:
        return cleaned
    p = FilePath(cleaned)
    suffix = p.suffix[:32]
    stem = cleaned[: 180 - len(suffix)].rstrip(" .") or "attachment"
    return f"{stem}{suffix}"


def _draft_upload_root() -> FilePath:
    override = os.getenv("MAILAGENT_DRAFT_UPLOAD_DIR", "").strip()
    if override:
        root = FilePath(override).expanduser().resolve()
    elif os.getenv("MAILAGENT_DATA_DIR", "").strip():
        root = database_path().resolve().parent / "draft_uploads"
    elif os.name == "nt" and os.getenv("LOCALAPPDATA", "").strip():
        # mcp-email-server 在 Windows 上会逐级校验父目录 ACL；使用当前用户私有的 LOCALAPPDATA 目录。
        root = FilePath(os.environ["LOCALAPPDATA"]).resolve() / "MailAgent-MCP" / "draft_uploads"
    else:
        root = database_path().resolve().parent / "draft_uploads"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _parse_draft_attachments(item: dict) -> list[dict]:
    size_by_name: dict[str, int] = {}
    raw_atts = item.get("attachments")
    fallback_atts: list[dict] = []
    if isinstance(raw_atts, list):
        for att in raw_atts:
            if isinstance(att, dict):
                name = str(att.get("filename") or att.get("name") or "未命名附件")
                size = att.get("size")
                if isinstance(size, int) and size >= 0:
                    size_by_name.setdefault(name, size)
                fallback_atts.append({"id": None, "name": name, "size": size})
            elif isinstance(att, str) and att.strip():
                fallback_atts.append({"id": None, "name": att.strip(), "size": None})

    details = item.get("attachment_details")
    if isinstance(details, list) and details:
        out: list[dict] = []
        for entry in details:
            if not isinstance(entry, dict):
                continue
            att_id = entry.get("attachment_id")
            name = str(entry.get("filename") or entry.get("name") or "未命名附件")
            size = entry.get("size")
            if not isinstance(size, int):
                size = size_by_name.get(name)
            out.append({
                "id": att_id if isinstance(att_id, str) and _OUTER_ATTACHMENT_ID_RE.match(att_id) else None,
                "name": name,
                "size": size,
            })
        return out
    return fallback_atts


def _draft_tool_error(exc: ToolError) -> HTTPException:
    msg = str(exc)
    lower = msg.lower()
    if "conflict" in lower or "revision" in lower or "版本冲突" in msg:
        return HTTPException(409, "草稿已被修改，请点击「刷新草稿」核对最新内容后再操作。")
    if "could not be opened safely" in lower:
        return HTTPException(
            502,
            "附件暂存文件未通过外部邮箱服务安全校验（例如目录权限对其他账户可写），请确认附件暂存目录位于当前用户私有目录下。",
        )
    if any(tok in lower for tok in ("source director", "disabled by policy", "outside the allowed")):
        return HTTPException(
            502,
            "外部邮箱服务未放行本机附件目录，请检查 mcp-email-server 的 local_attachment_access 与 attachment_source_directories 设置。",
        )
    return HTTPException(502, msg)


async def _resolve_updated_draft_id(
    pool: MCPBridgePool,
    account_name: str,
    raw_content: str,
    *,
    fallback_mailbox: str = "Drafts",
) -> str:
    try:
        data = json.loads(raw_content)
    except ValueError:
        raise HTTPException(502, "更新草稿返回格式无法解析。") from None
    if not isinstance(data, dict) or data.get("status") != "succeeded":
        raise HTTPException(502, "更新草稿状态未确认，请点击「刷新草稿」核实邮箱最新状态。")
    new_id = data.get("email_id")
    if isinstance(new_id, str) and new_id.strip():
        return new_id.strip()

    # QQ 邮箱等不支持 IMAP APPENDUID 的服务器会在成功写入后返回 email_id=None，需按 message_id 回查新 UID。
    message_id = data.get("message_id")
    mailbox = str(data.get("mailbox") or fallback_mailbox).strip() or fallback_mailbox
    if isinstance(message_id, str) and message_id.strip():
        target_mid = message_id.strip()
        bridge = await pool.get_bridge()
        for attempt in range(2):
            try:
                listed = await bridge.call_tool("list_emails_metadata", json.dumps({
                    "account_name": account_name,
                    "mailbox": mailbox,
                    "page": 1,
                    "page_size": 50,
                }, ensure_ascii=False))
                parsed = json.loads(listed.content)
                emails = parsed.get("emails") if isinstance(parsed, dict) else None
                if isinstance(emails, list):
                    for entry in emails:
                        if (
                            isinstance(entry, dict)
                            and str(entry.get("message_id") or "").strip() == target_mid
                            and entry.get("email_id") is not None
                        ):
                            resolved = str(entry["email_id"]).strip()
                            if resolved:
                                return resolved
            except Exception:
                pass
            if attempt == 0:
                await asyncio.sleep(0.5)

    raise HTTPException(502, "草稿已写入邮箱，但未能按 message_id 定位新草稿，请稍后刷新核实。")


async def _load_draft_detail(pool: MCPBridgePool, account_name: str, email_id: str) -> dict:
    args = {
        "account_name": account_name,
        "email_ids": [email_id],
        "mailbox_role": "drafts",
        "mark_as_read": False,
        "include_attachment_details": True,
    }
    try:
        bridge = await pool.get_bridge()
        result = await bridge.call_tool("get_emails_content", json.dumps(args, ensure_ascii=False))
    except ToolError as exc:
        raise HTTPException(502, str(exc)) from None
    except Exception:
        raise HTTPException(502, "无法连接外部邮箱服务读取草稿，请确认 mcp-email-server 正常运行。") from None
    try:
        parsed = json.loads(result.content)
    except ValueError:
        raise HTTPException(502, "草稿返回格式无法解析。") from None
    emails = parsed.get("emails") if isinstance(parsed, dict) else None
    if not isinstance(emails, list) or not emails or not isinstance(emails[0], dict):
        raise HTTPException(404, "未找到该草稿，可能已发送或在邮箱中被删除。")
    item = emails[0]
    revision = item.get("revision")
    if not isinstance(revision, str) or not revision.strip():
        raise HTTPException(502, "草稿未返回版本标识 revision，无法安全发送。")
    return {
        "account_name": account_name,
        "mailbox": str(parsed.get("mailbox") or "Drafts"),
        "email_id": str(item.get("email_id") or email_id),
        "revision": revision.strip(),
        "subject": str(item.get("subject") or "（无主题）"),
        "to": item.get("to") if isinstance(item.get("to"), list) else [],
        "cc": item.get("cc") if isinstance(item.get("cc"), list) else [],
        "bcc": item.get("bcc") if isinstance(item.get("bcc"), list) else [],
        "body": str(item.get("body") or item.get("text") or ""),
        "attachments": _parse_draft_attachments(item),
    }


@router.post("/mcp-draft/preview")
async def preview_mcp_draft(request: Request):
    try:
        payload = DraftPreviewInput.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "无效的草稿定位参数。") from None
    pool: MCPBridgePool | None = getattr(request.app.state, "mcp_pool", None)
    if pool is None:
        raise HTTPException(503, "MCP 服务尚未初始化。")
    return await _load_draft_detail(pool, payload.account_name, payload.email_id)


@router.post("/mcp-draft/attachments")
async def upload_mcp_draft_attachment(request: Request):
    """网页上传单个附件到受控临时目录，通过 update_draft 附加到草稿后立即清理临时文件。"""
    pool: MCPBridgePool | None = getattr(request.app.state, "mcp_pool", None)
    if pool is None:
        raise HTTPException(503, "MCP 服务尚未初始化。")
    try:
        form = await request.form()
    except Exception:
        raise HTTPException(422, "附件表单解析失败。") from None
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise HTTPException(422, "请选择要上传的附件文件。")
    try:
        payload = DraftSendInput.model_validate({
            "account_name": str(form.get("account_name") or ""),
            "email_id": str(form.get("email_id") or ""),
            "expected_revision": str(form.get("expected_revision") or ""),
        })
    except ValueError:
        await upload.close()
        raise HTTPException(422, "无效的草稿定位或版本参数。") from None

    stage_root = _draft_upload_root()
    stage_dir = stage_root / uuid.uuid4().hex
    stage_dir.mkdir(parents=True, exist_ok=False)
    safe_name = _sanitize_upload_filename(upload.filename)
    staged_path = (stage_dir / safe_name).resolve()
    if staged_path.parent != stage_dir.resolve():
        await upload.close()
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise HTTPException(422, "非法的附件文件名。")

    new_email_id = ""
    try:
        total = 0
        with staged_path.open("wb") as out:
            while True:
                chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ATTACHMENT_BYTES:
                    raise HTTPException(413, "单个附件大小不能超过 25 MB。")
                out.write(chunk)
        async with _action_lock(request):
            try:
                bridge = await pool.get_bridge()
                result = await bridge.call_tool("update_draft", json.dumps({
                    "account_name": payload.account_name,
                    "email_id": payload.email_id,
                    "expected_revision": payload.expected_revision,
                    "add_attachments": [str(staged_path)],
                }, ensure_ascii=False))
            except ToolError as exc:
                raise _draft_tool_error(exc) from None
            except Exception:
                raise HTTPException(502, "添加附件失败，请检查网络或外部邮箱服务状态后重试。") from None
        new_email_id = await _resolve_updated_draft_id(pool, payload.account_name, result.content)
    finally:
        await upload.close()
        shutil.rmtree(stage_dir, ignore_errors=True)

    return await _load_draft_detail(pool, payload.account_name, new_email_id)


@router.post("/mcp-draft/attachments/remove")
async def remove_mcp_draft_attachment(request: Request):
    """按 outer:<n> ID 从当前草稿移除一个附件并返回刷新后的草稿详情。"""
    try:
        payload = DraftAttachmentRemoveInput.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "无效的附件移除参数。") from None
    pool: MCPBridgePool | None = getattr(request.app.state, "mcp_pool", None)
    if pool is None:
        raise HTTPException(503, "MCP 服务尚未初始化。")
    async with _action_lock(request):
        try:
            bridge = await pool.get_bridge()
            result = await bridge.call_tool("update_draft", json.dumps({
                "account_name": payload.account_name,
                "email_id": payload.email_id,
                "expected_revision": payload.expected_revision,
                "remove_attachment_ids": [payload.attachment_id],
            }, ensure_ascii=False))
        except ToolError as exc:
            raise _draft_tool_error(exc) from None
        except Exception:
            raise HTTPException(502, "移除附件失败，请检查网络或外部邮箱服务状态后重试。") from None
    new_email_id = await _resolve_updated_draft_id(pool, payload.account_name, result.content)
    return await _load_draft_detail(pool, payload.account_name, new_email_id)


@router.post("/mcp-draft/send")
async def send_mcp_draft(request: Request):
    """人工二次确认后的唯一发信通道（乐观锁 send_draft，大模型无法调用）。"""
    try:
        payload = DraftSendInput.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "无效的草稿发送参数。") from None
    pool: MCPBridgePool | None = getattr(request.app.state, "mcp_pool", None)
    if pool is None:
        raise HTTPException(503, "MCP 服务尚未初始化。")
    async with _action_lock(request):
        try:
            bridge = await pool.get_bridge()
            result = await bridge.call_privileged("send_draft", {
                "account_name": payload.account_name,
                "email_id": payload.email_id,
                "expected_revision": payload.expected_revision,
            })
        except ToolError as exc:
            msg = str(exc)
            lower = msg.lower()
            if "conflict" in lower or "revision" in lower or "版本冲突" in msg:
                raise HTTPException(409, "草稿已被修改，请点击「刷新草稿」核对最新内容后再发送。") from None
            raise HTTPException(502, msg) from None
        except Exception:
            raise HTTPException(502, "发送草稿失败，请检查网络及邮箱 SMTP 设置后重试。") from None
    try:
        data = json.loads(result.content)
        if not isinstance(data, dict):
            data = {"message": result.content}
    except ValueError:
        data = {"message": result.content}
    if data.get("status") == "failed":
        raise HTTPException(502, str(data.get("detail") or "邮箱服务拒绝发送该草稿。"))
    return {"sent": True, "account_name": payload.account_name, "email_id": payload.email_id, "result": data}


@router.post("/mcp-email/delete")
async def delete_mcp_email(request: Request):
    """人工二次确认后的单封邮件永久删除通道（UID EXPUNGE，大模型无法调用）。"""
    try:
        payload = EmailDeleteInput.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "无效的删除参数。") from None
    pool: MCPBridgePool | None = getattr(request.app.state, "mcp_pool", None)
    if pool is None:
        raise HTTPException(503, "MCP 服务尚未初始化。")
    async with _action_lock(request):
        try:
            bridge = await pool.get_bridge()
            result = await bridge.call_privileged("delete_emails", {
                "account_name": payload.account_name,
                "email_ids": [payload.email_id],
                "mailbox": payload.mailbox,
            })
        except ToolError as exc:
            raise HTTPException(502, str(exc)) from None
        except Exception:
            raise HTTPException(502, "删除邮件失败，请检查网络或邮箱权限后重试。") from None
    text = (result.content or "").strip()
    if "successfully deleted" not in text.lower():
        raise HTTPException(502, f"删除未完全确认，请先刷新邮箱核实：{text[:200]}")
    return {"deleted": True, "account_name": payload.account_name, "email_id": payload.email_id, "mailbox": payload.mailbox}


@router.get("/mcp-accounts")
async def get_mcp_accounts():
    try:
        return await mcp_accounts.list_accounts()
    except mcp_accounts.MCPAccountError as exc:
        raise HTTPException(exc.status_code, exc.message) from None


@router.post("/mcp-accounts")
async def add_mcp_account(request: Request):
    # 手动解析原始请求体，防止 FastAPI 默认 422 响应回显含授权码的输入。
    try:
        payload = mcp_accounts.AccountCreateInput.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "请检查邮箱地址、授权码、账号代号及 IMAP/SMTP 服务器设置。") from None
    if getattr(request.app.state, "running_agents", None):
        raise HTTPException(409, "当前有对话正在进行，请等回答完成后再添加邮箱。")
    async with _accounts_lock(request):
        try:
            created = await mcp_accounts.add_account(payload)
        except mcp_accounts.MCPAccountError as exc:
            raise HTTPException(exc.status_code, exc.message) from None
        pool: MCPBridgePool | None = getattr(request.app.state, "mcp_pool", None)
        if pool is not None:
            await pool.close()
        return created


@router.post("/mcp-accounts/{name}/test")
async def test_mcp_account(name: AccountKey, request: Request):
    try:
        raw = await request.body()
        body = mcp_accounts.AccountTestInput.model_validate_json(raw) if raw.strip() else mcp_accounts.AccountTestInput()
    except ValueError:
        raise HTTPException(422, "无效的测试类型。") from None
    try:
        return await mcp_accounts.test_account(name, role=body.role)
    except mcp_accounts.MCPAccountError as exc:
        raise HTTPException(exc.status_code, exc.message) from None


@router.delete("/mcp-accounts/{name}")
async def remove_mcp_account(
    name: AccountKey,
    request: Request,
    revision: Annotated[int, Query(ge=1)],
):
    if getattr(request.app.state, "running_agents", None):
        raise HTTPException(409, "当前有对话正在进行，请等回答完成后再解除绑定。")
    async with _accounts_lock(request):
        try:
            removed = await mcp_accounts.remove_account(name, expected_revision=revision)
        except mcp_accounts.MCPAccountError as exc:
            raise HTTPException(exc.status_code, exc.message) from None
        pool: MCPBridgePool | None = getattr(request.app.state, "mcp_pool", None)
        if pool is not None:
            await pool.close()
        return removed


@router.get("/settings")
async def get_settings(request: Request):
    sessions = _sessions(request)
    async with sessions() as db:
        return await settings.public_settings(db)


@router.put("/settings")
async def save(request: Request):
    try:
        return await settings.save_settings(_sessions(request), await _input(request))
    except CredentialError:
        raise HTTPException(500, "当前 Windows 用户无法保护密钥，配置未更改") from None


@router.delete("/settings")
async def clear(request: Request, revision: str):
    await settings.clear_settings(_sessions(request), revision)
    return {"cleared": True}


def _model_failure(exc: ModelError) -> HTTPException:
    detail = {
        "timeout": "连接超时", "network": "网络连接失败，请检查地址",
        "auth": "认证失败，请检查密钥和权限", "rate_limit": "服务限流或额度不足",
        "truncated": "输出被截断，请检查模型的思考模式",
        "invalid_response": "模型未返回有效回答，请重试",
    }.get(exc.code, "模型请求失败，请检查服务地址、模型名称和接口兼容性")
    return HTTPException(502, detail)


@router.post("/settings/test")
async def test_connection(request: Request):
    state = request.app.state
    sessions = _sessions(request)
    data = await _input(request)
    if state.testing_model:
        raise HTTPException(409, "正在测试连接，请稍后再试")
    state.testing_model = True
    try:
        client = await settings.test_client(sessions, data)
        try:
            result = await client.chat([{"role": "user", "content": "请只回答 OK"}], max_tokens=32)
            if (result.choices[0].message.content or "").strip() != "OK":
                raise HTTPException(502, "服务已响应，但没有返回预期的 OK")
            return {"ok": True}
        finally:
            await client.aclose()
    except CredentialError:
        raise HTTPException(422, "无法解密旧密钥，请重新输入 API Key") from None
    except ModelError as exc:
        raise _model_failure(exc) from None
    finally:
        state.testing_model = False


class Question(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=4000)
    follow: FollowUp | None = None


@router.post("/conversations")
async def new_conversation(request: Request):
    sessions = _sessions(request)
    try:
        async with sessions() as db:
            row = await db.get(ModelSettings, 1)
            if not row:
                raise PermissionError
            revision = row.revision
        key = await create_conversation(sessions, HistoryScope(revision))
        return {"conversation_id": key}
    except PermissionError:
        raise HTTPException(403, "请先配置 AI 模型设置") from None


ConversationKey = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]


@router.get("/conversations")
async def conversations(request: Request):
    return await history.list_conversations(_sessions(request))


@router.get("/conversations/{key}")
async def get_conversation(request: Request, key: ConversationKey,
                           before: Annotated[int | None, Query(gt=0, lt=2**63)] = None):
    try:
        page = await history.conversation_page(_sessions(request), key, before)
    except PermissionError:
        raise HTTPException(403, "模型配置或服务地址已变化，请检查 AI 模型设置。") from None
    if page is None:
        raise HTTPException(404, "会话已删除，请刷新历史列表。")
    return page


@router.delete("/conversations/{key}/summary")
async def clear_summary(request: Request, key: ConversationKey):
    state = request.app.state
    if key in state.busy_conversations or key in state.deleting_conversations:
        raise HTTPException(409, "会话正在使用，请稍后再试")
    state.deleting_conversations.add(key)
    try:
        await history.clear_summary(_sessions(request), key)
        return {"deleted": True}
    finally:
        state.deleting_conversations.discard(key)


@router.delete("/conversations/{key}")
async def remove_conversation(request: Request, key: ConversationKey):
    sessions = _sessions(request)
    state = request.app.state
    if key in state.deleting_conversations:
        raise HTTPException(409, "会话正在删除")
    state.deleting_conversations.add(key)
    try:
        run = state.busy_conversations.get(key)
        if run:
            run.cancel()
            if run.task:
                await asyncio.gather(run.task, return_exceptions=True)
            else:
                run.stopping = True
        await history.delete_conversation(sessions, key)
        return {"deleted": True}
    finally:
        state.deleting_conversations.discard(key)


async def _answer(sessions, data: Question, run: ChatRun, skills: SkillRegistry, mcp_pool=None):
    try:
        answer = await ask_mail_mcp(
            sessions, data.question, run=run,
            follow=data.follow, skills=skills, mcp_pool=mcp_pool,
        )
        if answer.status == "limit":
            run.emit("error", message=answer.text, code="limit")
            return
        run.emit("coverage", **run.coverage)
        extra = {}
        if data.follow:
            extra = dict(
                turn_id=run.turn_id,
                history_budget=history.HISTORY_BYTES,
                history_bytes=history.turn_bytes(data.question, answer.text),
            )
        run.emit(
            "done",
            text=answer.text,
            requests=answer.model_requests + run.compression_calls,
            tools=answer.tool_calls,
            draft_saved=run.draft_saved,
            sources=run.sources,
            drafts=run.drafts,
            **extra,
        )
    except HistoryConflict as exc:
        run.emit("error", message=str(exc), code="history")
    except MemoryChanged as exc:
        run.emit("error", message=str(exc), code="memory_changed")
    except PermissionError:
        run.emit("error", message="请先在 AI 模型设置中完成配置。", code="permission")
    except ModelError as exc:
        run.emit("error", message=_model_failure(exc).detail, code=exc.code)
    except CredentialError:
        run.emit("error", message="无法读取模型密钥，请重新配置。", code="auth")
    except Exception:
        run.emit("error", message="问答中断，请确认 mcp-email-server 已完成配置后重试。", code="internal")


def _frame(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class ChatStream(StreamingResponse):
    """不同 ASGI 版本都监听断开，即使模型尚未返回首个字节。"""

    conversation_id: str | None = None
    run: ChatRun

    async def __call__(self, scope, receive, send):
        key = self.conversation_id
        busy = scope["app"].state.busy_conversations
        if key and (key in busy or key in scope["app"].state.deleting_conversations):
            return await JSONResponse({"detail": "会话正在生成回答"}, status_code=409)(scope, receive, send)
        if key:
            busy[key] = self.run
        try:
            await self._respond(receive, send)
        finally:
            if key:
                busy.pop(key, None)

    async def _respond(self, receive, send):
        async with anyio.create_task_group() as group:
            async def watch():
                await self.listen_for_disconnect(receive)
                group.cancel_scope.cancel()

            group.start_soon(watch)
            try:
                await self.stream_response(send)
            except OSError:
                pass
            finally:
                group.cancel_scope.cancel()
                with anyio.CancelScope(shield=True):
                    await self.body_iterator.aclose()


async def _stream(request, sessions, data, run):
    if run.stopping:
        yield _frame("error", {"code": "cancelled", "message": "会话已停止。"})
        return
    registry = request.app.state.running_agents
    run.task = asyncio.create_task(_answer(
        sessions, data, run, request.app.state.skills, getattr(request.app.state, "mcp_pool", None),
    ))
    registry[run.id] = run
    run.task.add_done_callback(lambda _: run.emit("closed"))
    try:
        yield _frame("start", {"run_id": run.id})
        while True:
            event, payload = await run.queue.get()
            if event == "closed" or run.stopping:
                yield _frame("error", {"code": "cancelled", "message": "已停止生成。"})
                return
            yield _frame(event, payload)
            if event in ("done", "error"):
                return
    finally:
        registry.pop(run.id, None)
        run.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(run.task, return_exceptions=True)


@router.post("/chat")
async def chat(request: Request):
    sessions = _sessions(request)
    try:
        data = Question.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(422, "请输入 1～4000 字的问题。") from None
    run = ChatRun()
    stream = ChatStream(_stream(request, sessions, data, run), media_type="text/event-stream",
                        headers={"X-Accel-Buffering": "no"})
    stream.run = run
    if data.follow:
        stream.conversation_id = data.follow.conversation_id
    return stream


@router.post("/chat/cancel")
async def cancel_chat(request: Request):
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(422, "无效的任务编号") from None
    key = data.get("run_id") if isinstance(data, dict) else None
    if not isinstance(key, str) or len(key) != 32:
        raise HTTPException(422, "无效的任务编号")
    run = request.app.state.running_agents.get(key)
    if run:
        run.cancel()
    return {"stopping": bool(run and run.stopping)}


@router.get("/digest")
async def get_digest_settings(request: Request):
    scheduler = getattr(request.app.state, "digest_scheduler", None)
    return await digest.get_state(_sessions(request), running=bool(scheduler and scheduler.running))


@router.put("/digest")
async def save_digest_settings(request: Request):
    try:
        data = digest.DigestSettingsInput.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "请检查提醒时间（HH:MM）和简报指令（1～1000 字）。") from None
    scheduler = getattr(request.app.state, "digest_scheduler", None)
    return await digest.update_settings(_sessions(request), data, running=bool(scheduler and scheduler.running))


@router.post("/digest/run", status_code=202)
async def run_digest_now(request: Request):
    scheduler = getattr(request.app.state, "digest_scheduler", None)
    if scheduler is None:
        raise HTTPException(503, "定时简报调度器尚未初始化。")
    if not scheduler.trigger_manual():
        raise HTTPException(409, "今日简报正在生成中，请稍候。")
    return {"started": True}


@router.post("/digest/seen")
async def mark_digest_seen(request: Request):
    cid: str | None = None
    try:
        raw = await request.body()
        if raw.strip():
            body = json.loads(raw)
            if isinstance(body, dict) and isinstance(body.get("conversation_id"), str):
                cid = body["conversation_id"].strip() or None
    except ValueError:
        raise HTTPException(422, "无效的参数。") from None
    scheduler = getattr(request.app.state, "digest_scheduler", None)
    return await digest.mark_seen(_sessions(request), cid, running=bool(scheduler and scheduler.running))
