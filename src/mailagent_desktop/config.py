"""默认使用项目下的 data 目录，测试可指定独立目录。"""
import os
from pathlib import Path


def database_path() -> Path:
    override = os.getenv("MAILAGENT_DATA_DIR")
    if override:
        directory = Path(override).expanduser()
    else:
        directory = Path(__file__).resolve().parents[2] / "data"
    return directory.resolve() / "mailagent.sqlite3"
