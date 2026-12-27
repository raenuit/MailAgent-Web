from contextlib import asynccontextmanager

import httpx
import pytest

from mailagent_desktop.web.app import create_app

pytestmark = pytest.mark.anyio
URL = "/api/memories"
ORIGIN = "http://127.0.0.1:8765"
DRAFT = {"title": "地点", "category": "preference", "content": "优先南京"}


@asynccontextmanager
async def local(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    app = create_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                     headers={"Origin": ORIGIN, "X-MailAgent": "desktop"}) as client:
            yield client


async def test_memory_settings_persist_and_keep_data(tmp_path, monkeypatch):
    async with local(tmp_path, monkeypatch) as client:
        state = (await client.get(URL)).json()
        assert state == dict(base_url=None, items=[], archived=[], settings=dict(enabled=False, revision=1),
                             used_bytes=0, limit_bytes=16384)
        created = await client.post(URL, json=DRAFT)
        assert created.status_code == 201 and created.json()["used_bytes"] > 0
        assert (await client.put(URL + "/settings", json=dict(enabled=True, revision=1))).status_code == 409
        endpoint = "http://localhost:11434/v1"
        config = await client.put("/api/assistant/settings", json={"model": "mock", "base_url": endpoint})
        assert config.status_code == 200
        active = await client.put(URL + "/settings", json=dict(enabled=True, revision=1, confirmed_base_url=endpoint))
        assert active.json()["settings"] == dict(enabled=True, revision=2)
    async with local(tmp_path, monkeypatch) as client:
        assert (await client.get(URL)).json() == active.json()
        assert (await client.put(URL + "/settings", json=dict(enabled=False, revision=1))).status_code == 409
        off = (await client.put(URL + "/settings", json=dict(enabled=False, revision=2))).json()
        assert not off["settings"]["enabled"] and off["items"] == created.json()["items"]


async def test_memory_edit_delete_conflict_and_limit(tmp_path, monkeypatch):
    async with local(tmp_path, monkeypatch) as client:
        item, = (await client.post(URL, json=DRAFT)).json()["items"]
        assert item["source"] == "manual"
        path = f"{URL}/{item['id']}?revision="
        edited = (await client.put(path + "1", json={**DRAFT, "content": "杭州"})).json()
        assert edited["items"][0]["revision"] == 2
        assert (await client.put(path + "1", json=DRAFT)).status_code == 409
        assert (await client.delete(path + "1")).status_code == 409
        large = await client.put(path + "2", json={**DRAFT, "content": "大" * 6000})
        assert large.status_code == 422 and "16 KiB" in large.json()["detail"]
        assert (await client.get(URL)).json() == edited
        assert (await client.delete(path + "2")).json()["used_bytes"] == 0
        assert (await client.delete(path + "2")).status_code == 404


async def test_memory_input_and_local_access(tmp_path, monkeypatch):
    async with local(tmp_path, monkeypatch) as client:
        assert (await client.get(URL, headers={"Origin": "https://example.org"})).status_code == 403
        assert (await client.post(URL, headers={"X-MailAgent": ""}, json=DRAFT)).status_code == 403
        invalid = await client.post(URL, json={**DRAFT, "source": "ai"})
        assert invalid.status_code == 422 and DRAFT["content"] not in invalid.text
        assert (await client.put(URL + "/settings", json=dict(enabled="yes", revision=1))).status_code == 422
        assert (await client.get(URL)).json()["items"] == []
