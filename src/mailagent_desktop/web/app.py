import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.batch import MAX_BATCH_CONCURRENCY
from mailagent_desktop.assistant.mcp_client import MCPBridgePool
from mailagent_desktop.assistant.router import router as assistant_router
from mailagent_desktop.config import database_path
from mailagent_desktop.email_accounts.router import router as accounts_router
from mailagent_desktop.emails.attachments import router as attachments_router
from mailagent_desktop.emails.draft_router import attempt_router, router as drafts_router
from mailagent_desktop.emails.sending import Reviews
from mailagent_desktop.emails.search_cache import SearchCache
from mailagent_desktop.emails.router import router as emails_router
from mailagent_desktop.memory.dreaming import Dreaming
from mailagent_desktop.memory.organizer import pipeline
from mailagent_desktop.memory.router import router as memory_router
from mailagent_desktop.skills import SkillRegistry, SkillRegistryError, load_builtin_skills
from mailagent_desktop.storage.database import create_engine, upgrade_database

from .access import install_access_checks

TITLE = "MailAgent Desktop"
HOME = Path(__file__).parent / "static" / "index.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    path = getattr(app.state, 'practice_file', None) or database_path()
    # 在接收请求前完成迁移。迁移失败时保留原库，让启动明确失败。
    await asyncio.to_thread(upgrade_database, path)
    engine = create_engine(path)
    # 同一个库可能从不同端口启动。独立锁只保护发信服务，不持有业务库的写锁。
    lease = sqlite3.connect(str(path) + ".sender-lock", timeout=0)
    try:
        info = {}
        if hasattr(app.state, "practice_config"):
            info["practice_config"] = app.state.practice_config
        app.state.sessions = async_sessionmaker(engine, expire_on_commit=False, info=info)
        try:
            app.state.skills = await asyncio.to_thread(load_builtin_skills)
        except SkillRegistryError as exc:
            logging.getLogger(__name__).warning("本次启动停用内置技能：%s", exc)
            app.state.skills = SkillRegistry()
        app.state.reviews = Reviews()
        try:
            lease.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            app.state.reviews.enabled = False
        else:
            await app.state.reviews.recover(app.state.sessions)
        app.state.dreaming = Dreaming(app.state.sessions, pipeline)
        app.state.syncing = {}
        app.state.testing_model = False
        app.state.summarizing = set()
        app.state.running_agents = {}
        app.state.busy_conversations = {}
        app.state.deleting_conversations = set()
        app.state.sync_slots = asyncio.Semaphore(3)
        app.state.batch_slots = asyncio.Semaphore(MAX_BATCH_CONCURRENCY)
        app.state.search_cache = SearchCache()
        app.state.data_dir = path.parent
        app.state.file_slots = asyncio.Semaphore(2)
        app.state.downloading = set()
        app.state.mcp_pool = MCPBridgePool()
        async with app.state.sessions() as session:
            await session.execute(text("SELECT 1 FROM email_accounts LIMIT 1"))
        try:
            yield
        finally:
            await asyncio.gather(*app.state.reviews.tasks, return_exceptions=True)
            await app.state.dreaming.cancel()
            runs = list(app.state.running_agents.values())
            for run in runs:
                run.cancel()
            await asyncio.gather(*(run.task for run in runs), return_exceptions=True)
            app.state.running_agents.clear()
            app.state.search_cache.clear()
            await app.state.mcp_pool.close()
    finally:
        lease.close()
        await engine.dispose()


def create_app(port: int = 8765) -> FastAPI:
    app = FastAPI(title=TITLE, openapi_url=None, lifespan=lifespan)
    install_access_checks(app, port)
    app.include_router(emails_router)
    app.include_router(drafts_router)
    app.include_router(attempt_router)
    app.include_router(attachments_router)
    app.include_router(accounts_router)
    app.include_router(assistant_router)
    app.include_router(memory_router)

    @app.get("/")
    async def home():
        return FileResponse(HOME)

    app.mount("/assets", StaticFiles(directory=HOME.parent / "assets"), name="assets")

    @app.get("/api/status")
    async def status():
        return {"status": "ok", "app": TITLE}

    return app
