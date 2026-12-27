import asyncio
import os
from unittest.mock import AsyncMock, Mock

import httpx
from openai.types.chat import ChatCompletion
import pytest
from sqlalchemy import delete, select, update

from mailagent_desktop.assistant import settings
from mailagent_desktop.assistant.models import AIGrant, ModelSettings
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.web.app import create_app

pytestmark = pytest.mark.anyio
windows = pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
URL = "/api/assistant/settings"
ORIGIN = "http://127.0.0.1:8765"
KEY = "sk-test-only-not-a-real-secret"
CONFIG = dict(base_url="https://example.test/v1", model="mock", account_ids=[1], api_key=KEY)


@pytest.fixture
async def local(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    model = AsyncMock()
    model.chat.return_value = ChatCompletion.model_validate({
        "id": "test", "object": "chat.completion", "created": 1, "model": "demo",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "OK"}}],
    })
    factory = Mock(return_value=model)
    monkeypatch.setattr(settings, "OpenAIClient", factory)
    app = create_app()
    async with app.router.lifespan_context(app):
        sessions = app.state.sessions
        async with sessions.begin() as db:
            for name in ["one", "two"]:
                db.add(EmailAccount(provider="qq", email=name+"@example.test", account_key=name,
                                    auth_type="app_password", credential_ciphertext=b"fake"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
                                     headers={"Origin": ORIGIN, "X-MailAgent": "desktop"}) as client:
            yield client, sessions, factory


@windows
async def test_private_settings(local, caplog):
    client, sessions, factory = local
    assert (await client.get(URL)).json() is None
    with pytest.raises(PermissionError):
        async with settings.authorized_client(sessions, [1]):
            pytest.fail('未授权邮箱不应进入任务')
    saved = await client.put(URL, json=CONFIG)
    assert saved.status_code == 200 and KEY not in saved.text
    assert saved.json() == (await client.get(URL)).json()
    assert set(saved.json()) == {"revision", "base_url", "model", "account_ids"}
    async with sessions() as db:
        blob = await db.scalar(select(ModelSettings.key_ciphertext))
        assert blob and KEY.encode() not in blob
    with pytest.raises(PermissionError):
        async with settings.authorized_client(sessions, [2]):
            pytest.fail('未授权邮箱不应进入任务')
    factory.assert_not_called()
    async with settings.authorized_client(sessions, [1]):
        pass
    factory.return_value.aclose.assert_awaited_once()
    factory.return_value.aclose.reset_mock()
    assert factory.call_args.kwargs["api_key"] == KEY
    factory.return_value.chat.assert_not_called()
    assert (await client.post(URL + "/test", json=saved.json())).json() == {"ok": True}
    factory.return_value.chat.assert_awaited_once_with(
        [{"role": "user", "content": "请只回答 OK"}], max_tokens=32)
    factory.return_value.aclose.assert_awaited_once()
    assert (await client.put(URL, json={**saved.json(), "account_ids": []})).is_success
    with pytest.raises(PermissionError):
        async with settings.authorized_client(sessions, [1]):
            pytest.fail('未授权邮箱不应进入任务')
    assert (await client.put(URL, json=saved.json())).status_code == 409
    assert KEY not in caplog.text


LOCAL_CONFIG = dict(CONFIG, base_url="http://127.0.0.1:11434/v1", api_key=None)
QUESTION = [{"role": "user", "content": "测试"}]


async def test_one_client_per_task(local):
    client, sessions, factory = local
    await client.put(URL, json=LOCAL_CONFIG)
    for scope in ([], [1, 2]):
        with pytest.raises(PermissionError):
            async with settings.authorized_client(sessions, scope):
                pytest.fail("不能使用空范围或未授权的邮箱")
    factory.assert_not_called()
    first, second = AsyncMock(), AsyncMock()
    factory.side_effect = [first, second]
    async with settings.authorized_client(sessions, [1]) as task:
        await task.chat(QUESTION)
        async with settings.authorized_client(sessions, [1]) as other:
            await other.chat(QUESTION)
        second.aclose.assert_awaited_once()
        first.aclose.assert_not_awaited()
        await task.chat(QUESTION)
    assert factory.call_count == 2 and first.chat.await_count == 2
    first.aclose.assert_awaited_once()
    with pytest.raises(RuntimeError):
        await task.chat(QUESTION)


@pytest.mark.parametrize("change", ["remove", "revoke", "replace", "clear"])
async def test_stop_before_next_call(local, change):
    client, sessions, factory = local
    saved = (await client.put(URL, json=dict(LOCAL_CONFIG, account_ids=[1, 2]))).json()
    async with settings.authorized_client(sessions, [1, 2]) as task:
        await task.chat(QUESTION)
        if change == "remove":
            async with sessions.begin() as db:
                await db.execute(delete(EmailAccount).where(EmailAccount.id == 2))
        elif change == "clear":
            assert (await client.delete(URL, params={"revision": saved["revision"]})).is_success
        else:
            patch = {"account_ids": [1]} if change == "revoke" else {"model": "other"}
            assert (await client.put(URL, json={**saved, **patch})).is_success
        with pytest.raises(PermissionError):
            await task.chat(QUESTION)
    factory.return_value.chat.assert_awaited_once()
    factory.return_value.aclose.assert_awaited_once()


async def test_task_cleanup(local):
    client, sessions, factory = local
    await client.put(URL, json=LOCAL_CONFIG)
    factory.return_value.chat.side_effect = ModelError("timeout")
    with pytest.raises(ModelError):
        async with settings.authorized_client(sessions, [1]) as task:
            await task.chat(QUESTION)
    factory.return_value.aclose.assert_awaited_once()


async def test_cancel_running_task(local):
    client, sessions, factory = local
    await client.put(URL, json=LOCAL_CONFIG)
    started = asyncio.Event()

    async def wait(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    async def run():
        async with settings.authorized_client(sessions, [1]) as task:
            await task.chat(QUESTION)

    factory.return_value.chat.side_effect = wait
    running = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 3)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    factory.return_value.aclose.assert_awaited_once()


@windows
async def test_change_endpoint_and_clear(local):
    client, sessions, factory = local
    saved = (await client.put(URL, json=CONFIG)).json()
    changed = dict(saved, base_url="https://new.example.test/v1")
    assert (await client.post(URL + "/test", json=changed)).status_code == 422
    assert (await client.put(URL, json=changed)).status_code == 422
    changed["api_key"] = "new-secret"
    assert (await client.put(URL, json=changed)).status_code == 422
    factory.assert_not_called()
    new = (await client.put(URL, json=dict(changed, account_ids=[]))).json()
    assert (await client.post(URL + "/test", json=new)).is_success
    assert factory.call_args.kwargs["api_key"] == "new-secret"
    assert (await client.delete(URL, params={"revision": saved["revision"]})).status_code == 409
    new = (await client.put(URL, json=dict(new, account_ids=[1]))).json()
    assert (await client.delete(URL, params={"revision": new["revision"]})).is_success
    assert (await client.get(URL)).json() is None
    async with sessions() as db:
        assert await db.get(AIGrant, 1) is None


@windows
async def test_key_bound_to_address(local):
    client, sessions, factory = local
    saved = (await client.put(URL, json=CONFIG)).json()
    async with sessions.begin() as db:
        await db.execute(update(ModelSettings).values(base_url="https://changed.test"))
    response = await client.post(URL + "/test", json=dict(saved, base_url="https://changed.test"))
    assert response.status_code == 422
    factory.assert_not_called()


async def test_local_no_key_and_account_removal(local):
    client, sessions, factory = local
    config = dict(CONFIG, base_url="http://127.0.0.1:11434/v1/", api_key=None)
    saved = (await client.put(URL, json=config)).json()
    assert saved["account_ids"] == [1]
    assert (await client.put(URL, json=dict(saved, account_ids=[99]))).status_code == 409
    async with sessions.begin() as db:
        await db.execute(delete(EmailAccount).where(EmailAccount.id == 1))
    assert (await client.get(URL)).json()["account_ids"] == []
    with pytest.raises(PermissionError):
        async with settings.authorized_client(sessions, [1]):
            pytest.fail('未授权邮箱不应进入任务')
    factory.assert_not_called()
    factory.return_value.chat.side_effect = ModelError("auth")
    assert (await client.post(URL + "/test", json=saved)).status_code == 502
    factory.return_value.aclose.assert_awaited_once()


@pytest.mark.parametrize("bad", [
    {"model": ""}, {"unknown": KEY}, {"account_ids": [True]}, {"base_url": "http://other.test"},
    {"base_url": "https://user:pass@other.test"}, {"base_url": "https://other.test/?key=" + KEY},
])
async def test_no_error_echo(local, bad):
    client, _, factory = local
    for method, url in [("PUT", URL), ("POST", URL + "/test")]:
        response = await client.request(method, url, json={**CONFIG, **bad})
        assert response.status_code == 422 and KEY not in response.text
    factory.assert_not_called()
