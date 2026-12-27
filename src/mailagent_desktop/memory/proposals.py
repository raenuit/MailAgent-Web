"""审核只接受建议下标和编辑值。目标及原版本取自服务端快照。"""
from typing import Literal

from pydantic import Field
from sqlalchemy import delete, text, update

from mailagent_desktop.assistant.models import ChatTurn
from mailagent_desktop.storage.database import utc_now
from .matching import content_key
from .models import Memory, StyleSample
from .style_samples import MIN_STYLE_SAMPLES

from . import repository as repo
from .analyzer import Strict
from .organizer import safe
from .schemas import MemoryDraft


class Pick(Strict):
    index: int = Field(ge=0)
    draft: MemoryDraft | None


class Decision(Strict):
    action: Literal["confirm", "ignore"]
    selected: list[Pick] = Field(max_length=25)


def choices(run, decision):
    picks = {p.index: p.draft for p in decision.selected}
    if (bool(picks) != (decision.action == "confirm") or len(picks) != len(decision.selected)
            or any(i >= len(run.proposals) for i in picks)):
        raise repo.MemoryConflict("请检查勾选的建议。")
    for i, draft in picks.items():
        item = run.proposals[i]
        if (draft is None) != (item.op == "archive") or (draft and not safe(draft)):
            raise repo.MemoryConflict("请检查记忆内容，移除凭据或拒绝记录的信息。")
        yield item, draft


async def preview(db, run, selected):
    # SQLite AUTOINCREMENT 以历史最大值分配 ID。实际提交时仍按 flush 后的记录复核。
    seq = await db.scalar(text("SELECT seq FROM sqlite_sequence WHERE name='memories'")) or 0
    records = {r.id: r for r in await repo._records(db)}
    before = repo._used_bytes(list(records.values()))
    for item, draft in selected:
        for target in item.targets:
            records.pop(target, None)
        if draft:
            if item.op == "replace":
                key = item.targets[0]
            else:
                seq += 1
                key = seq
            records[key] = Projected(id=key, **draft.model_dump())
    return dict(before=before, after=repo._used_bytes(list(records.values())), limit=repo.MEMORY_BYTES)


class Projected(MemoryDraft):
    id: int


async def apply(db, inputs, selected):
    revisions = {r.id: r.revision for r in inputs.records}
    now = utc_now()
    for item, draft in selected:
        for key in item.targets:
            row = await repo._checked(db, key, revisions[key])
            if item.op == "replace":
                row.title, row.category, row.content = draft.title, draft.category, draft.content
            else:
                row.archived_at = now
            row.revision += 1
            row.updated_at = now
        if item.op in ("add", "merge"):
            db.add(Memory(**draft.model_dump(), source="ai"))
    await db.flush()
    records = await repo._records(db)
    if len({content_key(r.content) for r in records}) != len(records):
        raise repo.MemoryDuplicate("存在重复记忆，请取消勾选或编辑内容。")
    if repo._used_bytes(records) > repo.MEMORY_BYTES:
        raise repo.MemoryLimitExceeded("超过 16 KiB，请缩短内容或减少新增项。")


async def decide(jobs, run, decision):
    if jobs.run is not run or run.status != "review":
        raise repo.MemoryConflict("当前没有可审核的建议。")
    selected = list(choices(run, decision))
    run.status = "saving"
    try:
        async with jobs.sessions.begin() as db:
            await db.connection(execution_options={"immediate": True})
            await run.inputs.verify(db)
            if selected:
                await apply(db, run.inputs, selected)
            if run.inputs.turns:
                await db.execute(update(ChatTurn).where(ChatTurn.id.in_(run.inputs.ids)).values(dreamed_at=utc_now()))
            if len(run.inputs.style_ids) >= MIN_STYLE_SAMPLES:
                # 已完成归纳审核的对照样本立即从本地删除，避免长期囤积邮件正文密文。
                await db.execute(delete(StyleSample).where(StyleSample.id.in_(run.inputs.style_ids)))
    except BaseException:
        run.status = "review"
        raise
    run.status = "done"
    run.message = f"已应用 {len(selected)} 项建议，其余已忽略。" if selected else "已忽略本批建议。"
    run.inputs = None
    run.proposals.clear()
    run.evidence.clear()
    run.style_evidence.clear()


async def describe(jobs):
    run = jobs.run
    if not run:
        return {"status": "idle"}
    analyzed_styles = len(run.inputs.style_samples) if (run.inputs and len(run.inputs.style_samples) >= MIN_STYLE_SAMPLES) else 0
    result = dict(id=run.id, status=run.status, message=run.message, completed=run.completed,
                  total=run.total, calls=run.calls, tokens=run.tokens, missing_usage=run.missing_usage,
                  count=len(run.inputs.turns) if run.inputs else 0, style_count=analyzed_styles)
    if run.status == "review":
        inputs = run.inputs
        try:
            async with jobs.sessions() as db:
                await inputs.verify(db)
        except repo.MemoryConflict as exc:
            return dict(result, status="stale", message=str(exc))
        if run.status != "review":
            return await describe(jobs)
        memories = {r.id: r for r in inputs.records}
        dates = {t.id: t.created for t in inputs.turns}
        style_dates = {s.id: s.created for s in inputs.style_samples}
        result["items"] = [
            dict(
                op=p.op, draft=p.draft, reason=p.reason, originals=[memories[k] for k in p.targets],
                sources=[
                    *[dict(id=k, kind="turn", time=dates[k], quotes=run.evidence[k]) for k in p.evidence],
                    *[dict(id=k, kind="style", time=style_dates[k], quotes=run.style_evidence[k]) for k in p.style_evidence],
                ],
            )
            for p in run.proposals]
    return result
