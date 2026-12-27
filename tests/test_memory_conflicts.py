import asyncio

import pytest

from test_memory_retrieval import MEM
from test_summary import inbox

pytestmark = pytest.mark.anyio
OLD = dict(category="preference", title="工作地点", content="我偏好南京的岗位")
NEW = dict(category="preference", title="工作地点", content="我偏好苏州的岗位")


async def test_manual_duplicate_including_concurrent_requests(inbox):
    client, _, _ = inbox
    variants = ["我喜欢  Python", "我喜欢 Python。"]
    results = await asyncio.gather(*(client.post(MEM, json={**OLD, "content": v}) for v in variants))
    assert sorted(r.status_code for r in results) == [201, 409]
    assert next(r for r in results if r.status_code == 409).json()["duplicate"]
    first, = (await client.get(MEM)).json()["items"]
    second = (await client.post(MEM, json=NEW)).json()["items"][-1]
    path = f"{MEM}/{second['id']}?revision=1"
    conflict = await client.put(path, json={**OLD, "content": first["content"]})
    assert conflict.status_code == 409
    assert (await client.get(MEM)).json()["items"] == [first, second]
