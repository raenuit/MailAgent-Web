import re

import httpx
import pytest

from mailagent_desktop.web.app import create_app

pytestmark = pytest.mark.anyio
ORIGIN = "http://127.0.0.1:8912"


@pytest.fixture
async def client():
    app = create_app(8912)

    @app.post("/api/example")
    async def example():
        return {"ok": True}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as browser:
        yield browser


async def test_direct_access(client):
    html = (await client.get("/")).text
    assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', html)
    assert any(url.endswith(".js") for url in assets)
    assert any(url.endswith(".css") for url in assets)
    for path in ("/", *assets, "/api/status", "/"):
        response = await client.get(path)
        assert response.status_code == 200
        assert "set-cookie" not in response.headers
        assert response.headers["cache-control"] == "no-store"
        assert "style-src 'self'" in response.headers["content-security-policy"]
        if path.endswith(".css"):
            assert response.headers["content-type"].startswith("text/css")
        assert "/api/session" not in response.text
    assert (await client.get("/api/session")).status_code == 404
    assert (await client.get("/assets/../data/mailagent.sqlite3")).status_code == 404


async def test_host_and_origin(client):
    for host in ("example.org", "127.0.0.1:9999"):
        assert (await client.get("/", headers={"Host": host})).status_code == 400
    for headers in ({"Origin": "http://127.0.0.1:9000"}, {"Sec-Fetch-Site": "cross-site"}):
        assert (await client.get("/api/status", headers=headers)).status_code == 403


async def test_local_write(client):
    valid = {"Origin": ORIGIN, "X-MailAgent": "desktop"}
    assert (await client.post("/api/example", headers=valid)).status_code == 200
    for headers in ({"Origin": ORIGIN}, {"X-MailAgent": "desktop"}, {**valid, "Origin": "null"}):
        assert (await client.post("/api/example", headers=headers)).status_code == 403
