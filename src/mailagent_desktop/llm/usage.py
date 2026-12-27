"""只保留模型接口报告的计数，缺失数据不按零计入。"""
from pydantic import BaseModel, ConfigDict


def _count(value):
    return value if type(value) is int and value >= 0 else None


class Tokens(BaseModel):
    model_config = ConfigDict(frozen=True)
    input: int
    output: int
    hit: int | None
    miss: int | None


def read_usage(usage) -> Tokens | None:
    prompt = _count(getattr(usage, "prompt_tokens", None))
    completion = _count(getattr(usage, "completion_tokens", None))
    if prompt is None or completion is None:
        return None
    hit = _count(getattr(usage, "prompt_cache_hit_tokens", None))
    miss = _count(getattr(usage, "prompt_cache_miss_tokens", None))
    if hit is None:
        details = getattr(usage, "prompt_tokens_details", None)
        hit = _count(getattr(details, "cached_tokens", None))
    if hit is None and miss is not None:
        hit = prompt - miss
    if hit is None or not 0 <= hit <= prompt or (miss is not None and hit + miss != prompt):
        hit = miss = None
    else:
        miss = prompt - hit
    return Tokens(input=prompt, output=completion, hit=hit, miss=miss)


class UsageReport(BaseModel):
    calls: list[Tokens | None]
    totals: Tokens | None


def report(calls: list[Tokens | None]) -> UsageReport:
    known = [c for c in calls if c is not None]
    totals = None
    if known:
        cached = all(c.hit is not None for c in known)
        totals = Tokens(input=sum(c.input for c in known), output=sum(c.output for c in known),
                        hit=sum(c.hit for c in known) if cached else None,
                        miss=sum(c.miss for c in known) if cached else None)
    return UsageReport(calls=calls, totals=totals)
