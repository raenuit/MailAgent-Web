"""Python 3.12 离线基准。只创建临时合成数据，输出 Markdown 表格。"""
from contextlib import closing
from pathlib import Path
from random import Random
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

QUERIES = ("报销", "报销额度", "项目进度", "验证码", "Python", "未命中短语")
WORDS = "今天 明天 团队 计划 工作 更新 进展 请确认 审核 文件 安排 会议 讨论 邮件 时间 课程 合同 附件 完成 记录 内容 材料".split()


def letter(i, rng):
    text = "。".join("".join(rng.choices(WORDS, k=12)) for _ in range(12))
    for step, word in [(10, "报销额度"), (3, "项目进度"), (100, "验证码"), (20, "pYthon")]:
        if i % step == 0:
            text += "。" + word
    return i, f"来信编号{i}。{text}。"


def build(db, n, indexed):
    db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE bodies(id INTEGER PRIMARY KEY, body TEXT NOT NULL);
    """)
    if indexed:
        db.executescript("""
            CREATE VIRTUAL TABLE idx USING fts5(body, content='bodies',
                                                content_rowid='id', tokenize='trigram');
            CREATE TRIGGER add_body AFTER INSERT ON bodies BEGIN
                INSERT INTO idx(rowid,body) VALUES(new.id,new.body);
            END;
        """)
    rng = Random(42)
    seconds = 0
    for begin in range(1, n + 1, 500):
        batch = [letter(i, rng) for i in range(begin, begin + 500)]
        t = perf_counter()
        with db:
            db.executemany("INSERT INTO bodies VALUES(?,?)", batch)
        seconds += perf_counter() - t
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    return seconds


def measure(db, sql, arg):
    def run():
        return [r[0] for r in db.execute(sql, (arg,))]
    expected = run()
    times = []
    for _ in range(5):
        start = perf_counter()
        found = run()
        times.append((perf_counter() - start) * 1000)
        assert expected == found
    return expected, median(times)


def benchmark(n, folder):
    reference = {}
    print(f"\n### {n:,} 封\n")
    print("| 方案 | 批量写入秒 | 数据库 MiB |")
    print("|---|---:|---:|")
    for indexed in (False, True):
        path = folder / f"{n}-{indexed}.db"
        with closing(sqlite3.connect(path)) as db:
            duration = build(db, n, indexed)
            label = "外部内容 FTS5" if indexed else "无全文索引"
            print(f"| {label} | {duration:.3f} | {path.stat().st_size/2**20:.2f} |", flush=True)
            if indexed:
                print("\n| 关键词 | instr 命中 | FTS5 命中 | instr 毫秒 | MATCH 毫秒 | 加速比 |")
                print("|---|---:|---:|---:|---:|---:|")
            for q in QUERIES:
                if not indexed:
                    reference[q] = measure(db,
                        "SELECT id FROM bodies WHERE instr(lower(body),lower(?))>0 ORDER BY id DESC", q)
                    continue
                ids, ms = reference[q]
                hits, elapsed = measure(db,
                    "SELECT rowid FROM idx WHERE idx MATCH ? ORDER BY rowid DESC", f'"{q}"')
                if len(q) >= 3:
                    assert hits == ids, q
                else:
                    assert not hits and ids
                ratio = f"{ms/elapsed:.1f}×" if ids == hits else "漏检"
                print(f"| {q} | {len(ids)} | {len(hits)} | {ms:.3f} | {elapsed:.3f} | {ratio} |", flush=True)


if __name__ == "__main__":
    print(f"SQLite {sqlite3.sqlite_version}")
    with TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as tmp:
        for count in (10_000, 100_000):
            benchmark(count, Path(tmp))
