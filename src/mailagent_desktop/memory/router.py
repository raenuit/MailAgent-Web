"""长期记忆管理和用户主动触发的后台整理。"""
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse

from . import repository as repo, proposals
from .dreaming import Options
from .schemas import MemoryChange, MemoryDraft, MemoryOverview


class MemoryRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def guarded(request: Request):
            try:
                return await handle(request)
            except RequestValidationError:
                # 不把用户输入的私人内容回显到错误详情。
                raise HTTPException(422, "请检查标题、分类、正文长度和版本号") from None
            except repo.MemoryLimitExceeded as exc:
                raise HTTPException(422, str(exc)) from None
            except repo.MemoryNotFound as exc:
                raise HTTPException(404, str(exc)) from None
            except repo.MemoryStale as exc:
                return JSONResponse(status_code=409, content={
                    "detail": str(exc), "current": exc.current.model_dump(mode="json"),
                })
            except repo.MemoryDuplicate as exc:
                return JSONResponse(status_code=409, content={"detail": str(exc), "duplicate": True})
            except repo.MemoryConflict as exc:
                raise HTTPException(409, str(exc)) from None

        return guarded


router = APIRouter(prefix="/api/memories", route_class=MemoryRoute)
MemoryId = Annotated[int, Path(ge=1, le=2**63 - 1)]
Version = Annotated[int, Query(ge=1, le=2**63 - 1)]


@router.get("")
async def overview(request: Request) -> MemoryOverview:
    return await repo.memory_overview(request.app.state.sessions)


@router.put("/settings")
async def toggle(request: Request, change: MemoryChange) -> MemoryOverview:
    await repo.set_memory_enabled(request.app.state.sessions, change)
    return await overview(request)


@router.post("", status_code=201)
async def create(request: Request, draft: MemoryDraft) -> MemoryOverview:
    await repo.create_memory(request.app.state.sessions, draft)
    return await overview(request)


@router.put("/{memory_id}")
async def edit(request: Request, memory_id: MemoryId, draft: MemoryDraft, revision: Version) -> MemoryOverview:
    await repo.update_memory(request.app.state.sessions, memory_id, draft, revision=revision)
    return await overview(request)


@router.delete("/{memory_id}")
async def remove(request: Request, memory_id: MemoryId, revision: Version) -> MemoryOverview:
    await repo.delete_memory(request.app.state.sessions, memory_id, revision=revision)
    return await overview(request)


@router.post("/{memory_id}/restore")
async def restore(request: Request, memory_id: MemoryId, revision: Version) -> MemoryOverview:
    await repo.restore(request.app.state.sessions, memory_id, revision)
    return await overview(request)


@router.get("/dreaming")
async def progress(request: Request):
    return await proposals.describe(request.app.state.dreaming)


@router.post("/dreaming/start")
async def start(request: Request, options: Options):
    request.app.state.dreaming.start(options)
    return await progress(request)


def current(request, run_id):
    jobs = request.app.state.dreaming
    if not jobs.run or jobs.run.id != run_id:
        raise repo.MemoryConflict("整理任务已变化，请刷新。")
    return jobs, jobs.run


@router.post("/dreaming/{run_id}/cancel")
async def cancel(request: Request, run_id: str):
    jobs, _ = current(request, run_id)
    await jobs.cancel()
    return await progress(request)


@router.post("/dreaming/{run_id}/preview")
async def preview(request: Request, run_id: str, decision: proposals.Decision):
    jobs, run = current(request, run_id)
    if run.status != "review":
        raise repo.MemoryConflict("当前没有可审核的建议。")
    selected = list(proposals.choices(run, decision))
    async with jobs.sessions() as db:
        await run.inputs.verify(db)
        return await proposals.preview(db, run, selected)


@router.post("/dreaming/{run_id}/decision")
async def decision(request: Request, run_id: str, decision: proposals.Decision):
    jobs, run = current(request, run_id)
    await proposals.decide(jobs, run, decision)
    return await progress(request)
