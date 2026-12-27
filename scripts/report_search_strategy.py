"""离线复核普通查询实验。按请求汇总输入命中率，不把翻页算作新搜索。"""
from collections import Counter
import json
from pathlib import Path


def load(path):
    rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    cases = {"orders": 3, "reports": 3, "mention": 1, "count": 1, "empty": 1, "pages": 1}
    expected = {(case, i, variant) for case, n in cases.items()
                for i in range(1, n+1) for variant in ("old", "new")}
    actual = {(r["case"], r["repeat"], r["variant"]) for r in rows}
    if actual != expected or len(rows) != len(expected):
        raise ValueError(f"缺少 {expected - actual} 或存在多余记录")
    for r in rows:
        assert r["status"] == "done"
        assert sum(len(t["executed"]) for t in r["rounds"]) == r["tools"]
        assert r["tokens"]["input"] == r["tokens"]["hit"] + r["tokens"]["miss"]
        if "token_calls" in r:
            assert Counter(x["phase"] for x in r["token_calls"]) == r["phases"]
            for key, total in r["tokens"].items():
                assert sum(x["tokens"][key] for x in r["token_calls"]) == total
        assert r["cards_match"] == ([c["id"] if c else None for c in r["cards"]] == r["expected"])
    return rows


def usage(tokens):
    counts = sum((Counter(t) for t in tokens), Counter())
    fee = (.02 * counts["hit"] + counts["miss"] + 4 * counts["output"]) / 1e6
    return dict(**counts, hit_rate=round(100 * counts["hit"] / counts["input"], 2), yuan=round(fee, 8))


def summary(rows):
    calls = [q for r in rows for q in r["searches"]]
    return dict(n=len(rows), searches=len(calls), pages=sum("cursor" in q for q in calls),
                reads=sum(t["executed"].count("read_mail") for r in rows for t in r["rounds"]),
                requests=sum(sum(r["phases"].values()) for r in rows),
                cards=sum(r["cards_match"] for r in rows), seconds=round(sum(r["seconds"] for r in rows), 2),
                **usage(r["tokens"] for r in rows))


if __name__ == "__main__":
    rows = load(Path(__file__).resolve().parents[1] / "docs" / "search-comparison.jsonl")
    for variant in ("old", "new"):
        group = [r for r in rows if r["variant"] == variant]
        detail = [r["token_calls"] for r in group if r.get("token_calls")]
        print(variant, "全部", summary(group))
        print(variant, "订单", summary([r for r in group if r["case"] == "orders"]))
        print(variant, "最近 N 封", summary([r for r in group if r["case"] in {"orders", "reports"}]))
        print(variant, "续跑首请求", usage(x[0]["tokens"] for x in detail))
        print(variant, "续跑后续请求", usage(t["tokens"] for x in detail for t in x[1:]))
        print(variant, "续跑合计", summary([r for r in group if "token_calls" in r]))

    path = Path(__file__).resolve().parents[1] / "docs" / "search-pages-retest.jsonl"
    fixed = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    assert len(fixed) == 3
    for row in fixed:
        assert row["variant"] == "fixed" and row["status"] == "done" and row["cards_match"]
        assert row["coverage"]["errors"] == 0
        assert [s["returned"] for s in row["activity"] if s["kind"] == "search"] == [5, 5, 2]
        assert [set(q) for q in row["searches"]] == [{"limit", "sender"}, {"cursor"}, {"cursor"}]
    print("分页复测", summary(fixed))
