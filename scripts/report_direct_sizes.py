"""从保存的合成实验输出离线复核，不调用模型。"""
import json
from pathlib import Path
from statistics import mean

from scripts.check_direct_sizes import SIZES, evaluate, samples


def summarize(rows):
    cases = samples(200)
    for size in SIZES:
        group = sorted((r for r in rows if r["size"] == size), key=lambda r: r["repeat"])
        assert [r["repeat"] for r in group] == [1, 2, 3]
        assert len({r["digest"] for r in group}) == 1
        assert all(r["route"] == "direct" and r["verified_bodies"] == size for r in group)
        results = [evaluate(r["answer"], cases[:size]) for r in group]
        assert all(results) and all(r["score"] is None or r["score"] == s for r, s in zip(group, results))
        fp = [len(s["fp"]) for s in results]
        fn = [len(s["fn"]) for s in results]
        tp = 3 * size * 3 // 10 - sum(fn)
        common = [set(s["predicted"]) & set(range(1, 21)) for s in results]
        truth = {i for i, row in enumerate(cases[:20], 1) if row[3]}
        yield dict(size=size, tp=tp, fp=fp, fn=fn, accuracy=mean(s["accuracy"] for s in results),
                   precision=tp/(tp + sum(fp)), recall=mean(s["recall"] for s in results),
                   newsletters=[s["by_type"]["人才月报"] for s in results],
                   common_fp=sum(len(s - truth) for s in common), common_fn=sum(len(truth - s) for s in common),
                   seconds=mean(r["seconds"] for r in group), first_yuan=group[0]["estimated_yuan"],
                   mean_yuan=mean(r["estimated_yuan"] for r in group),
                   **{k: mean(r["tokens"][k] for r in group) for k in ("input", "output", "hit")})


if __name__ == "__main__":
    path = Path(__file__).resolve().parents[1] / "docs" / "direct-sizes.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    for row in summarize(rows):
        print(json.dumps(row, ensure_ascii=False))
    print(sum(r["estimated_yuan"] for r in rows), sum(r["seconds"] for r in rows))
