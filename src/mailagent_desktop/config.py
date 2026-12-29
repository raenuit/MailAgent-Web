"""默认使用项目下的 data 目录，独立于旧版 mailagent.sqlite3。"""
import os
from pathlib import Path


def database_path() -> Path:
    override = os.getenv("MAILAGENT_DATA_DIR")
    if override:
        directory = Path(override).expanduser()
    else:
        directory = Path(__file__).resolve().parents[2] / "data"
    return directory.resolve() / "mailagent_mcp.sqlite3"
