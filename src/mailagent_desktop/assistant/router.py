import asyncio
import json
from typing import Annotated

import anyio
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from fastapi import APIRouter, HTTPException, Path, Query, Request

from mailagent_desktop.email_accounts.repository import is_demo
from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.memory.retrieval import MemoryChanged
from mailagent_desktop.skills import SkillRegistry
from mailagent_desktop.storage.secrets import CredentialError

from . import history, settings
from .chat import ChatRun
from .conversation import FollowUp
from .history import HistoryConflict, HistoryScope, create_conversation
from .tools import mail_tools
from .tools.writing import WritingRequest, WritingError
from .batch_writing import BatchRequest
from .mcp_client import mcp_mode_enabled
from .mcp_service import ask_mail_mcp
from .service import Summary, SummaryRequest, ask_mail, summarize

router = APIRouter(prefix="/api/assistant")


async def _input(request: Request):
    # 不让 FastAPI 的默认 422 响应回显含密钥的输入。
    try:
        return settings.SettingsInput.model_validate_json(await request.body())
    except ValueError:
        raise HTTPException(422, "检查模型名、密钥与服务地址。远程地址需 HTTPS，不能含账号、查询参数或片段。") from None


async def _sessions(request):
    sessions = request.app.state.sessions
    async with sessions() as db:
        if await is_demo(db):
            raise HTTPException(403, "演示模式不支持模型配置")
    return sessions


@router.get("/settings")
async def get_settings(request: Request):
    sessions = await _sessions(request)
    async with sessions() as db:
        return await settings.public_settings(db)


@router.put("/settings")
async def save(request: Request):
    try:
        return await settings.save_settings(await _sessions(request), await _input(request))
    except CredentialError:
        raise HTTPException(500, "当前 Windows 用户无法保护密钥，配置未更改") from None


@router.delete("/settings")
async def clear(request: Request, revision: str):
    await settings.clear_settings(await _sessions(request), revision)
    return {"cleared": True}


def _model_failure(exc: ModelError) -> HTTPException:
    detail = {
        "timeout": "连接超时", "network": "网络连接失败，请检查地址",
        "auth": "认证失败，请检查密钥和权限", "rate_limit": "服务限流或额度不足",
        "truncated": "输出被截断，请检查模型的思考模式",
        "invalid_response": "模型未返回有效回答，请重试",
    }.get(exc.code, "模型请求失败，请检查服务地址、模型名称和接口兼容性")
    return HTTPException(502, detail)


@router.post("/summary", response_model_exclude_none=True)
async def summary(request: Request, data: SummaryRequest) -> Summary:
    running = request.app.state.summarizing
    if data.email_id in running:
        raise HTTPException(409, "这封邮件正在生成摘要，请稍后再试")
    running.add(data.email_id)
    try:
        return await summarize(await _sessions(request), data.email_id)
    except PermissionError:
        raise HTTPException(403, "请在 AI 模型设置中确认此邮箱已授权，再重新生成") from None
    except CredentialError:
        raise HTTPException(422, "无法读取密钥，请在 AI 模型设置中重新填写") from None
    except ModelError as exc:
        raise _model_failure(exc) from None
    finally:
        running.discard(data.email_id)


@router.post("/settings/test")
async def test_connection(request: Request):
    state = request.app.state
    sessions = await _sessions(request)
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


class Accounts(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    account_ids: list[Annotated[int, Field(gt=0, lt=2**63)]] = Field(min_length=1, max_length=100)


class Question(Accounts):
    question: str = Field(min_length=1, max_length=4000)
    follow: FollowUp | None = None
    selected_draft: str | None = Field(None, pattern=r"^[a-f0-9]{32}$")
    selected_mail: int | None = Field(None, gt=0, lt=2**63)
    writing: WritingRequest | BatchRequest | None = None


@router.post("/conversations")
async def new_conversation(request: Request):
    sessions = await _sessions(request)
    try:
        data = Accounts.model_validate_json(await request.body())
        async with mail_tools(sessions, data.account_ids) as scope:
            key = await create_conversation(sessions, HistoryScope(scope.account_ids, scope.revision))
            return {"conversation_id": key, "account_ids": sorted(scope.account_ids)}
    except ValidationError:
        raise HTTPException(422, "请选择邮箱") from None
    except PermissionError:
        raise HTTPException(403, "请先在模型设置中授权邮箱") from None


ConversationKey = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]


@router.get("/conversations")
async def conversations(request: Request):
    return await history.list_conversations(await _sessions(request))


@router.get("/conversations/{key}")
async def get_conversation(request: Request, key: ConversationKey,
                           before: Annotated[int | None, Query(gt=0, lt=2**63)] = None):
    try:
        page = await history.conversation_page(await _sessions(request), key, before)
    except PermissionError:
        raise HTTPException(403, "邮箱授权或模型服务地址已变化，请检查 AI 模型设置。") from None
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
        await history.clear_summary(await _sessions(request), key)
        return {"deleted": True}
    finally:
        state.deleting_conversations.discard(key)


@router.delete("/conversations/{key}")
async def remove_conversation(request: Request, key: ConversationKey):
    sessions = await _sessions(request)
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
                run.stopping = True  # 已占用会话，流还未启动
        await history.delete_conversation(sessions, key)
        return {"deleted": True}
    finally:
        state.deleting_conversations.discard(key)


async def _answer(sessions, data: Question, run: ChatRun, skills: SkillRegistry, mcp_pool=None):
    try:
        if mcp_mode_enabled() and not data.writing:
            answer = await ask_mail_mcp(
                sessions, data.account_ids, data.question, run=run,
                follow=data.follow, skills=skills, mcp_pool=mcp_pool,
            )
        else:
            answer = await ask_mail(sessions, data.account_ids, data.question, run=run, follow=data.follow,
                                    skills=skills, writing=data.writing, selected_draft=data.selected_draft,
                                    selected_mail=data.selected_mail)
        if answer.status == "limit":
            run.emit("error", message=answer.text, code="limit")
            return
        if run.failed_tools:
            message = "草稿未保存，请核对写作目标和内容。" if data.writing else "邮件检索未成功，请缩小范围或调整问题。"
            run.emit("error", message=message, code="tool")
            return
        run.emit("coverage", **run.coverage)
        run.emit("sources", items=run.sources)
        extra = {}
        if data.follow:
            extra = dict(turn_id=run.turn_id, cards=run.cards, history_budget=history.HISTORY_BYTES,
                         history_bytes=history.turn_bytes(data.question, answer.text, run.cards, run.answer_parts, run.drafts.items()))
        extra.update(history.draft_fields(sorted(run.drafts.items())))
        if run.draft_proposal:
            extra["draft_proposal"] = run.draft_proposal
        if run.answer_parts is not None and (data.follow or any(type(p) is int for p in run.answer_parts)):
            extra.update(parts=run.answer_parts, cards=run.cards)
        run.emit("done", text=answer.text, requests=answer.model_requests + run.compression_calls
                 + (run.batch_budget.used if run.batch_budget else 0),
                 tools=answer.tool_calls, **extra)
    except WritingError as exc:
        run.emit("error", message=str(exc), code="draft")
    except HistoryConflict as exc:
        run.emit("error", message=str(exc), code="history")
    except MemoryChanged as exc:
        run.emit("error", message=str(exc), code="memory_changed")
    except PermissionError:
        run.emit("error", message="请检查邮箱的 AI 授权与模型设置。", code="permission")
    except ModelError as exc:
        run.emit("error", message=_model_failure(exc).detail, code=exc.code)
    except CredentialError:
        run.emit("error", message="无法读取模型密钥，请重新配置。", code="auth")
    except Exception:
        run.emit("error", message="问答中断，请稍后重试。", code="internal")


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
                # 客户端已断开，不能继续发送错误事件。
                pass
            finally:
                group.cancel_scope.cancel()
                # 断开可能发生在生成器 yield 后写 socket 的阶段。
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
    # 处理任务尚未进入协程就被取消的情况。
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
    sessions = await _sessions(request)
    try:
        data = Question.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(422, "请选择邮箱并输入 1～4000 字的问题。") from None
    if isinstance(data.writing, WritingRequest) and data.writing.editor_preview and data.follow:
        raise HTTPException(422, "编辑器建议不写入聊天历史")
    run = ChatRun(batch_slots=request.app.state.batch_slots)
    stream = ChatStream(_stream(request, sessions, data, run), media_type="text/event-stream",
                        headers={"X-Accel-Buffering": "no"})
    stream.run = run
    if data.follow:
        stream.conversation_id = data.follow.conversation_id
    return stream


@router.post("/chat/cancel")
async def cancel_chat(request: Request):
    # 服务端签发的随机运行编号只通过同源流返回，不放进访问日志中的 URL。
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
