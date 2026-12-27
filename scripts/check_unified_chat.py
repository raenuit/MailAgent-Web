"""统一聊天验收。临时 SQLite 仅使用虚构邮件，真实模型需显式传 --live-deepseek。"""
import argparse
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.chat import ChatRun
from mailagent_desktop.assistant.conversation import FollowUp
from mailagent_desktop.assistant.history import HistoryScope, create_conversation
from mailagent_desktop.assistant.service import ask_mail
from mailagent_desktop.emails.drafts import get_draft, list_drafts, undo_ai_edit
from mailagent_desktop.emails.models import Email
from mailagent_desktop.skills import load_builtin_skills
from mailagent_desktop.storage.database import create_engine, upgrade_database
from scripts.check_interview import populate
from scripts.practice import BOXES, deepseek_config

CASES = [(company, "面试邀请", f"你好，{company}邀请你参加{job}面试，时间是下周{day}上午十点。请回复能否参加。", True)
         for company, job, day in [("海湾", "运营", "一"), ("晴空", "开发", "二"),
                                   ("青山", "产品", "三"), ("松林", "设计", "四")]]


async def verify(sessions):
    async with sessions.begin() as db:
        for mail in await db.scalars(select(Email)):
            mail.reply_headers_checked = True
            mail.reply_from = f"hr{mail.id}@example.org"
    key = await create_conversation(sessions, HistoryScope(frozenset(BOXES), "practice"))

    async def ask(question, previous=None):
        run = ChatRun(batch_slots=asyncio.Semaphore(3))
        follow = FollowUp(conversation_id=key, request_id=uuid4().hex, expected_last_turn_id=previous)
        answer = await ask_mail(sessions, BOXES, question, run=run, follow=follow, skills=load_builtin_skills())
        print(question, answer.status, [r["executed"] for r in run.rounds], run.errors, answer.text, flush=True)
        assert answer.status == "done" and run.turn_id
        return run

    first = await ask("查最近三封面试邮件，并分别起草回复。都确认可以准时参加，感谢邀请，写得正式一点。")
    drafts = [await get_draft(sessions, key) for key in first.drafts.values()]
    assert len(drafts) == 3 and {d.original_email_id for d in drafts} == {2, 3, 4}
    for d in drafts:
        assert d.content.to_addresses == (f"hr{d.original_email_id}@example.org",)
        print(d.original_email_id, d.content.subject, d.content.body, flush=True)
    second = await ask("把第二封草稿改短一点，正文只保留一句话。", first.turn_id)
    target = drafts[1]
    assert list(second.drafts.values()) == [target.id]
    changed = await get_draft(sessions, target.id)
    print("改稿后", changed.content.body, flush=True)
    assert changed.version == 2 and changed.can_undo and len(changed.content.body) < len(target.content.body)
    assert len(await list_drafts(sessions)) == 3
    for d in drafts[::2]:
        assert d == await get_draft(sessions, d.id)
    restored = await undo_ai_edit(sessions, target.id, expected_version=2)
    assert restored.content == target.content and not restored.can_undo
    third = await ask(f"另写一封独立新信，使用 {BOXES[2]}，主题为读书会，邀请同学周六上午十点在图书馆讨论。", second.turn_id)
    assert len(third.drafts) == 1
    fresh = await get_draft(sessions, third.drafts[1])
    assert fresh.email_account_id == 2 and not fresh.is_reply and fresh.version == 1
    assert not fresh.content.to_addresses and "读书会" in fresh.content.subject
    print("PASS", flush=True)


async def main():
    url, model, _, _ = deepseek_config()
    print(model, flush=True)
    with TemporaryDirectory() as folder:
        path = Path(folder) / "chat.sqlite3"
        upgrade_database(path)
        engine = create_engine(path)
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False, info={"practice_config": deepseek_config})
            await populate(sessions, url, model, datetime.now(timezone.utc), CASES)
            await verify(sessions)
        finally:
            await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-deepseek", action="store_true", required=True)
    parser.parse_args()
    asyncio.run(main())
