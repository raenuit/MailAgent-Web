import anyio
from fastapi import APIRouter, HTTPException, Path, Request, Response
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from mailagent_desktop.adapters.base import (
    AuthorizationRejected, MailboxChanged, ProviderUnavailable, TemporaryProviderError,
)

from mailagent_desktop.emails.attachments import remove_cached_files
from mailagent_desktop.emails.sync import SyncConflict, SyncProgress, SyncResult, sync_inbox

from .credentials import CredentialError
from .models import EmailAccount
from .repository import is_demo, list_accounts
from .schemas import AccountSummary, BindRequest
from .service import BindingConflict, DemoBindingDisabled, InvalidBinding, bind_qq, remove_qq

router = APIRouter(prefix="/api/email-accounts")


@router.get("")
async def accounts(request: Request, response: Response) -> list[AccountSummary]:
    async with request.app.state.sessions() as session:
        response.headers["X-MailAgent-Mode"] = "demo" if await is_demo(session) else "local"
        return await list_accounts(session)


@router.delete("/{account_id}")
async def remove_account(request: Request, delete_files: bool = False,
                         account_id: int = Path(ge=1, le=2**63 - 1)):
    state = request.app.state
    try:
        async with state.sessions() as session:
            files = await remove_qq(session, account_id, delete_files)
    except BindingConflict:
        raise HTTPException(409, "邮箱正在发信，请在发送结束后移除。") from None
    except SQLAlchemyError:
        raise HTTPException(500, "本地移除失败，请稍后重试") from None
    if files is None:
        raise HTTPException(404, "邮箱不存在或不可移除，请刷新列表")
    state.search_cache.remove_account(account_id)
    # 提交成功后才动磁盘。文件被占用时明确提示，避免误报整个移除失败。
    failed = 0
    if files:
        failed = await anyio.to_thread.run_sync(remove_cached_files, state.data_dir, account_id, files)
    return {"cleanup_failed": failed}


@router.get("/{account_id}/sync-progress")
async def progress(request: Request, account_id: int = Path(ge=1, le=2**63 - 1)) -> SyncProgress | None:
    return request.app.state.syncing.get(account_id)


@router.post("/{account_id}/sync")
async def sync(request: Request, full: bool = False,
               account_id: int = Path(ge=1, le=2**63 - 1)) -> SyncResult:
    running = request.app.state.syncing
    if account_id in running:
        raise HTTPException(409, "此邮箱正在同步", headers={"X-Sync-Busy": "1"})
    # 先登记再排队，跨标签页也不会为同一邮箱重复占用名额。
    running[account_id] = SyncProgress()
    try:
        async with request.app.state.sync_slots:
            return await _sync_one(request, account_id, full)
    finally:
        running.pop(account_id, None)


async def _sync_one(request: Request, account_id: int, full: bool) -> SyncResult:
    running = request.app.state.syncing
    sessions = request.app.state.sessions
    try:
        async with sessions() as db:
            account = await db.execute(select(EmailAccount.status, EmailAccount.binding_version).where(
                EmailAccount.id == account_id, EmailAccount.provider == "qq"))
            row = account.one_or_none()
            if row and row.status == "auth_required":
                raise HTTPException(400, "请通过添加 QQ 邮箱重新授权")
            if not row or row.status != "active":
                raise SyncConflict
        return await sync_inbox(sessions, account_id, running[account_id], full=full)
    except (SyncConflict, MailboxChanged):
        raise HTTPException(409, "邮箱不可用或同步进度已变化，请刷新后重试") from None
    except (AuthorizationRejected, CredentialError):
        # 过期请求不能覆盖更新后的授权。
        async with sessions.begin() as db:
            await db.execute(update(EmailAccount).where(
                EmailAccount.id == account_id, EmailAccount.binding_version == row.binding_version,
                EmailAccount.status == "active",
            ).values(status="auth_required", binding_version=row.binding_version + 1))
        raise HTTPException(400, "无法访问邮箱，请检查授权和 IMAP 设置") from None
    except ProviderUnavailable as exc:
        progress = running[account_id]
        if progress.body_total is None:
            stage = "检查邮件头"
        else:
            done = progress.saved + progress.failed
            stage = f"检查正文和附件（已处理 {done}/{progress.body_total} 封）"
        # 只返回本地定义的错误类别，避免显示原始 IMAP 响应。
        reason = "邮箱响应异常"
        if str(exc) in {f"{step}失败（{cause}）"
                        for step in ("读取邮件结构", "读取邮件分段")
                        for cause in ("请求超时", "连接中断", "网络异常", "IMAP 命令被拒绝或响应异常")}:
            reason = str(exc)
        elif isinstance(exc, TemporaryProviderError):
            reason = "网络连接中断或超时，请稍后重试"
        elif str(exc) in {"邮件部分与请求不匹配", "邮件结构编号不匹配",
                          "邮件部分读取失败", "邮件部分响应异常"}:
            reason = str(exc)
        raise HTTPException(502, f"{stage}时中断，{reason}") from None
    except SQLAlchemyError:
        raise HTTPException(500, "本地写入失败，请检查磁盘空间后重试") from None


@router.post("/qq", status_code=201)
async def add_qq(request: Request) -> AccountSummary:
    # FastAPI 默认校验错误会包含原始输入。此处只返回固定提示，绝不回显请求体。
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "请使用 JSON 提交邮箱和授权码")
    try:
        payload = BindRequest.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(422, "请检查邮箱地址和授权码") from None

    try:
        async with request.app.state.sessions() as session:
            return await bind_qq(session, payload)
    except InvalidBinding as exc:
        raise HTTPException(422, str(exc)) from None
    except DemoBindingDisabled:
        raise HTTPException(403, "演示库不支持绑定真实邮箱") from None
    except BindingConflict:
        raise HTTPException(409, "邮箱已绑定或状态已变化，请刷新账户列表") from None
    except AuthorizationRejected:
        raise HTTPException(400, "无法访问收件箱，请检查邮箱地址、授权码和 IMAP 服务设置") from None
    except TemporaryProviderError:
        raise HTTPException(503, "连接邮箱超时或中断，请稍后重试") from None
    except ProviderUnavailable:
        raise HTTPException(502, "邮箱服务响应异常，请稍后重试") from None
    except CredentialError:
        raise HTTPException(500, "无法保存授权码，请检查当前 Windows 用户环境") from None
    except SQLAlchemyError:
        raise HTTPException(500, "无法保存邮箱账户，请检查本地数据库") from None
