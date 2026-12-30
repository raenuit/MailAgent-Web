import asyncio
from contextlib import asynccontextmanager
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.assistant.digest import DigestScheduler
from mailagent_desktop.assistant.mcp_client import MCPBridgePool
from mailagent_desktop.assistant.router import router as assistant_router
from mailagent_desktop.config import database_path
from mailagent_desktop.memory.dreaming import Dreaming
from mailagent_desktop.memory.organizer import pipeline
from mailagent_desktop.memory.router import router as memory_router
from mailagent_desktop.skills import SkillRegistry, SkillRegistryError, load_builtin_skills
from mailagent_desktop.storage.database import create_engine, init_database

from .access import install_access_checks

TITLE = "MailAgent MCP"
HOME = Path(__file__).parent / "static" / "index.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    path = database_path()
    await asyncio.to_thread(init_database, path)
    engine = create_engine(path)
    try:
        app.state.sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            app.state.skills = await asyncio.to_thread(load_builtin_skills)
        except SkillRegistryError as exc:
            logging.getLogger(__name__).warning("本次启动停用内置技能：%s", exc)
            app.state.skills = SkillRegistry()
        app.state.dreaming = Dreaming(app.state.sessions, pipeline)
        app.state.testing_model = False
        app.state.running_agents = {}
        app.state.busy_conversations = {}
        app.state.deleting_conversations = set()
        app.state.mcp_pool = MCPBridgePool()
        app.state.mcp_accounts_lock = asyncio.Lock()
        app.state.digest_scheduler = DigestScheduler(app)
        async with app.state.sessions() as session:
            await session.execute(text("SELECT 1 FROM model_settings LIMIT 1"))
        app.state.digest_scheduler.start()
        try:
            yield
        finally:
            await app.state.digest_scheduler.stop()
            await app.state.dreaming.cancel()
            runs = list(app.state.running_agents.values())
            for run in runs:
                run.cancel()
            await asyncio.gather(*(run.task for run in runs), return_exceptions=True)
            app.state.running_agents.clear()
            await app.state.mcp_pool.close()
    finally:
        await engine.dispose()


def create_app(port: int = 8765) -> FastAPI:
    app = FastAPI(title=TITLE, openapi_url=None, lifespan=lifespan)
    install_access_checks(app, port)
    app.include_router(assistant_router)
    app.include_router(memory_router)

    @app.get("/")
    async def home():
        return FileResponse(HOME)

    app.mount("/assets", StaticFiles(directory=HOME.parent / "assets"), name="assets")

    @app.get("/api/status")
    async def status():
        return {"status": "ok", "app": TITLE, "mode": "mcp"}

    return app
