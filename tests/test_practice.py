import json
import os
from uuid import uuid4

import httpx
import pytest

from scripts import practice
from mailagent_desktop.assistant import settings
from mailagent_desktop.storage.database import upgrade_database
from test_chat import URL, frames
from test_conversation import ask, HISTORY
from test_summary import ORIGIN


@pytest.mark.anyio
async def test_practice_offline_and_persistent(tmp_path, monkeypatch):
    def fail(**kwargs):
        pytest.fail("不能创建联网模型客户端")

    monkeypatch.setattr(settings, "OpenAIClient", fail)
    monkeypatch.setattr(practice, "DIRECTORY", tmp_path / "practice")
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path / "normal"))
    for i in range(2):
        app = await practice.practice_app(8765)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-MailAgent": "desktop"}
        ) as client:
            assert not (tmp_path / "normal").exists()
            boxes = await client.get("/api/email-accounts")
            assert boxes.headers["X-MailAgent-Mode"] == "practice" and len(boxes.json()) == 3
            assert (await client.post("/api/email-accounts/1/sync")).status_code == 403
            assert (await client.post("/api/email-accounts/qq")).status_code == 403
            assert (await client.put("/api/assistant/settings")).status_code == 403
            rows = (await client.get(HISTORY)).json()
            assert len(rows) == 3
            if i:
                assert rows[0]["last_turn_id"] == last
                continue
            key = rows[0]["conversation_id"]
            tid = rows[0]["last_turn_id"]
            data = ask(key, "第二封面试几点", tid, 2)
            data["account_ids"] = [1, 2, 3]
            done = dict(frames(await client.post(URL, json=data)))["done"]
            assert "14:00" in done["text"] and done["cards"][0]["id"] == 4
            data = ask(key, "面试邀请，排除广告", done["turn_id"], 3)
            data["account_ids"] = [1, 2, 3]
            events = frames(await client.post(URL, json=data))
            steps = [d["step"] for e, d in events if e == "progress"]
            assert steps.count("load_skill") == 1 and steps.index("load_skill") < steps.index("search_mail")
            done = dict(events)["done"]
            assert [c["id"] for c in done["cards"]] == [1, 4, 12]
            last = done["turn_id"]
            summary = await client.post("/api/assistant/summary", json={"email_id": 1})
            assert "离线摘录" in summary.json()["summary"]


@pytest.mark.anyio
async def test_practice_refuses_unrelated_db(tmp_path):
    path = tmp_path / "mailagent.sqlite3"
    upgrade_database(path)
    with pytest.raises(RuntimeError, match="其他数据库"):
        await practice.seed(path)


@pytest.mark.anyio
async def test_cloud_practice_isolation_and_config_change(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from test_summary import MockModelClient, reply

    normal = tmp_path / "normal.sqlite3"
    with closing(sqlite3.connect(normal)) as db:
        db.execute("CREATE TABLE model_settings(id, base_url, model, revision, key_ciphertext)")
        db.execute("INSERT INTO model_settings VALUES(1, 'https://api.deepseek.com', 'deepseek-flash', 'r1', ?)",
                   (b"test-blob",))
        db.commit()
    monkeypatch.setattr(practice, "DIRECTORY", tmp_path / "practice")
    monkeypatch.setattr(practice, "MODEL_DB", normal)
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path / "unrelated"))
    used = []

    async def fake(url, model, key, blob):
        assert url == "https://api.deepseek.com" and model == "deepseek-flash"
        assert key is None and blob == b"test-blob"
        client = MockModelClient(reply())
        used.append(client)
        return client

    monkeypatch.setattr(settings, "_client", fake)
    app = await practice.practice_app(8765, deepseek=True)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        headers={"Origin": ORIGIN, "X-MailAgent": "desktop"}
    ) as client:
        assert app.state.data_dir == tmp_path / "practice-deepseek"
        assert not (tmp_path / "practice").exists() and not (tmp_path / "unrelated").exists()
        accounts = await client.get("/api/email-accounts")
        assert accounts.headers["X-MailAgent-Mode"] == "practice-deepseek"
        assert (await client.post("/api/email-accounts/1/sync")).status_code == 403
        assert (await client.put("/api/assistant/settings")).status_code == 403
        assert (await client.post("/api/assistant/summary", json={"email_id": 1})).status_code == 200
        assert "青山大厦" in str(used[0].requests)
        with closing(sqlite3.connect(app.state.data_dir / "mailagent.sqlite3")) as db:
            assert db.execute("SELECT key_ciphertext FROM model_settings").fetchone() == (b"",)
        async with settings.authorized_client(app.state.sessions, [1]) as model:
            with closing(sqlite3.connect(normal)) as db:
                db.execute("UPDATE model_settings SET revision='r2'")
                db.commit()
            with pytest.raises(PermissionError):
                await model.chat([])
            assert not used[-1].requests
        with closing(sqlite3.connect(normal)) as db:
            db.execute("UPDATE model_settings SET base_url='https://invalid.example.test'")
            db.commit()
        assert (await client.post("/api/assistant/summary", json={"email_id": 1})).status_code == 403


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
async def test_editor_offline_reply_and_new(tmp_path, monkeypatch):
    monkeypatch.setattr(practice, "DIRECTORY", tmp_path / "practice")
    app = await practice.practice_app(8765)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
    ) as client:
        context = "/api/drafts/reply-context"
        original = dict(email_id=1, account_id=1)
        assert (await client.post(context, json=dict(original, account_id=2))).status_code == 409
        result = (await client.post(context, json=original)).json()
        assert result["recipient"] == "contact1@example.test"
        assert not result.get("draft")
        assert (await client.get("/api/drafts/latest-new")).json() is None

        async def write(mode, **extra):
            data = dict(question="谢谢邀请，我会参加。", account_ids=[1],
                        writing=dict(mode=mode, account_id=1, request_id=str(uuid4()), **extra))
            events = dict(frames(await client.post(URL, json=data)))
            assert "done" in events, events
            return events["draft_saved"]["draft_id"]

        reply_id = await write("reply", original_email_id=1)
        reopened = (await client.post(context, json=original)).json()["draft"]
        assert reopened["id"] == reply_id
        assert reopened["content"]["to_addresses"] == [result["recipient"]]
        assert reopened["content"]["subject"].startswith("Re: ")
        assert (await client.get("/api/drafts/latest-new")).json() is None
        new_id = await write("new")
        assert (await client.get("/api/drafts/latest-new?account_id=1")).json() == new_id
        assert (await client.get("/api/drafts/latest-new?account_id=2")).json() is None
        assert await write("edit", draft_id=new_id, expected_version=1) == new_id
        assert (await client.get("/api/drafts/" + new_id)).json()["version"] == 2
        page = (await client.get("/api/drafts?account_id=1")).json()
        assert page["total"] == 2
        assert [d["id"] for d in page["items"]] == [new_id, reply_id]
        assert "body" not in page["items"][0] and "ciphertext" not in page["items"][0]
        key = (await client.get(HISTORY)).json()[0]["conversation_id"]
        assert (await client.delete(HISTORY + "/" + key)).is_success
        assert (await client.get("/api/drafts")).json()["total"] == 2
        assert (await client.delete("/api/drafts/" + reply_id + "?expected_version=1")).is_success
        assert (await client.get("/api/emails/1")).is_success
        assert (await client.get("/api/drafts")).json()["total"] == 1


@pytest.mark.anyio
async def test_chat_reply_link_and_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(practice, "DIRECTORY", tmp_path / "practice")
    app = await practice.practice_app(8765)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
    ) as client:
        key = (await client.get(HISTORY)).json()[0]["conversation_id"]
        path = HISTORY + "/" + key
        turn = (await client.get(path)).json()["turns"][-1]
        card = turn["cards"][1]
        original = dict(email_id=card["id"], account_id=card["email_account_id"])
        data = ask(key, "帮我回复第二封", turn["id"], 2, dict(turn_id=turn["id"], ordinal=2))
        data["account_ids"] = [1, 2, 3]
        data["writing"] = dict(mode="reply", request_id=str(uuid4()), account_id=original["account_id"],
                               original_email_id=original["email_id"])
        version = "/api/drafts/reply-version"
        assert (await client.post(version, json=original)).json() is None
        wrong = dict(data, writing=dict(data["writing"], original_email_id=turn["cards"][0]["id"]))
        assert "error" in dict(frames(await client.post(URL, json=wrong)))
        assert (await client.get("/api/drafts")).json()["total"] == 0
        events = dict(frames(await client.post(URL, json=data)))
        assert "done" in events, events
        link = events["done"]["draft_id"]
        assert dict(frames(await client.post(URL, json=data)))["done"]["draft_id"] == link
        assert (await client.post(version, json=original)).json() == dict(
            id=link, version=1, email_account_id=original["account_id"])
        draft = (await client.post("/api/drafts/reply-context", json=original)).json()["draft"]
        assert draft["id"] == link
        saved = (await client.get(path)).json()["turns"][-1]
        assert saved["draft_id"] == link and draft["content"]["body"] not in saved["answer"]
        assert (await client.delete("/api/drafts/" + link + "?expected_version=1")).is_success
        after = (await client.get(path)).json()["turns"][-1]
        assert after["id"] == saved["id"] and "draft_id" not in after


@pytest.mark.anyio
async def test_batch_main_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(practice, "DIRECTORY", tmp_path / "practice")
    app = await practice.practice_app(8765)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
    ) as client:
        key = (await client.get(HISTORY)).json()[0]["conversation_id"]
        path = HISTORY + "/" + key
        tid = (await client.get(path)).json()["turns"][-1]["id"]
        query = ask(key, "面试邀请，排除广告", tid, 11)
        query["account_ids"] = [1, 2, 3]
        turn = dict(frames(await client.post(URL, json=query)))["done"]
        targets = [dict(ordinal=i, email_id=c["id"]) for i, c in enumerate(turn["cards"], 1)]
        assert len(targets) == 3
        data = ask(key, "给这三封邮件起草回复", turn["turn_id"], 12)
        data["account_ids"] = [1, 2, 3]
        data["writing"] = dict(mode="batch", request_id=str(uuid4()), targets=targets)
        targets[0]["email_id"] += 1000
        assert "error" in dict(frames(await client.post(URL, json=data)))
        targets[0]["email_id"] -= 1000
        events = frames(await client.post(URL, json=data))
        done = dict(events).get("done")
        assert done and len(done.get("drafts", [])) == 3, events[-3:]
        assert (done["requests"], done["tools"]) == (5, 10)
        assert "draft_id" not in done
        assert len([e for e, _ in events if e == "draft_saved"]) == 3
        assert dict(frames(await client.post(URL, json=data)))["done"]["requests"] == 0
        draft = "/api/drafts/"
        for i, link in enumerate(done["drafts"]):
            item = (await client.get(draft + link["draft_id"])).json()
            assert item["original_email_id"] == targets[i]["email_id"] and item["version"] == 1
            assert item["content"]["body"] not in done["text"]
            assert link["ordinal"] == i + 1
        assert (await client.get(path)).json()["turns"][-1]["drafts"] == done["drafts"]
        assert (await client.delete(draft + done["drafts"][1]["draft_id"] + "?expected_version=1")).is_success
        assert (await client.get(path)).json()["turns"][-1]["drafts"] == done["drafts"][::2]

        # 再查同一组，第一份编辑，第二份在提交前已删除，第三份改写。
        query = ask(key, "面试邀请，排除广告", done["turn_id"], 13)
        query["account_ids"] = [1, 2, 3]
        found = dict(frames(await client.post(URL, json=query)))["done"]
        assert [c["id"] for c in found["cards"]] == [t["email_id"] for t in targets]
        retry = ask(key, "给这三封分别改写回复", found["turn_id"], 14)
        retry["account_ids"] = [1, 2, 3]
        retry["writing"] = dict(mode="batch", request_id=str(uuid4()), targets=[
            dict(t, draft_id=link["draft_id"], expected_version=1)
            for t, link in zip(targets, done["drafts"], strict=True)
        ])
        result = dict(frames(await client.post(URL, json=retry)))["done"]
        assert result["drafts"] == done["drafts"][::2] and "2/3" in result["text"]
        assert "已保存" not in result["text"].splitlines()[2]
        for link in result["drafts"]:
            assert (await client.get(draft + link["draft_id"])).json()["version"] == 2


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["conflict", "omitted", "wrong_ref"])
async def test_partial_batch_receipt(tmp_path, monkeypatch, failure):
    from mailagent_desktop.llm import practice as offline
    from mailagent_desktop.assistant.tools import writing
    from mailagent_desktop.emails.drafts import DraftConflict

    monkeypatch.setattr(practice, "DIRECTORY", tmp_path / "practice")
    app = await practice.practice_app(8765)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
    ) as client:
        key = (await client.get(HISTORY)).json()[0]["conversation_id"]
        path = HISTORY + "/" + key
        tid = (await client.get(path)).json()["turns"][-1]["id"]
        query = ask(key, "面试邀请，排除广告", tid, 21)
        query["account_ids"] = [1, 2, 3]
        turn = dict(frames(await client.post(URL, json=query)))["done"]
        targets = [dict(ordinal=i, email_id=c["id"]) for i, c in enumerate(turn["cards"], 1)]
        data = ask(key, "给这三封邮件起草回复", turn["turn_id"], 22)
        data["account_ids"] = [1, 2, 3]
        data["writing"] = dict(mode="batch", request_id=str(uuid4()), targets=targets)
        create = writing.create_draft
        example = offline._batch_example

        async def race(*args, **kwargs):
            if kwargs["original_email_id"] == targets[1]["email_id"]:
                raise DraftConflict("草稿版本冲突")
            return await create(*args, **kwargs)

        def simulate(messages, question):
            response = example(messages, question)
            calls = response.choices[0].message.tool_calls
            if calls and calls[0].function.name == "save_draft":
                if failure == "omitted":
                    calls.pop(1)
                elif failure == "wrong_ref":
                    fn = calls[1].function
                    fn.arguments = json.dumps(dict(json.loads(fn.arguments), ref="M0000000000000000"))
            return response

        if failure == "conflict":
            monkeypatch.setattr(writing, "create_draft", race)
        monkeypatch.setattr(offline, "_batch_example", simulate)
        result = dict(frames(await client.post(URL, json=data)))["done"]
        assert [link["ordinal"] for link in result["drafts"]] == [1, 3]
        assert "2/3" in result["text"] and "原信 2 · 已保存" not in result["text"]
        assert (await client.get("/api/drafts")).json()["total"] == 2


@pytest.mark.anyio
async def test_unified_chat_to_draft_cards_and_undo(tmp_path, monkeypatch):
    monkeypatch.setattr(practice, "DIRECTORY", tmp_path / "practice")
    app = await practice.practice_app(8765)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
    ) as client:
        key = (await client.post(HISTORY, json={"account_ids": [1, 2, 3]})).json()["conversation_id"]
        first = ask(key, "查最近三封面试邮件，并分别起草回复")
        first["account_ids"] = [1, 2, 3]
        events = frames(await client.post(URL, json=first))
        assert [d["ordinal"] for e, d in events if e == "draft_saved"] == [1, 2, 3]
        done = dict(events)["done"]
        target = done["drafts"][1]["draft_id"]
        path = "/api/drafts/" + target
        old = (await client.get(path)).json()
        second = ask(key, "把第二封改短一点", done["turn_id"], 2)
        second["account_ids"] = first["account_ids"]
        result = dict(frames(await client.post(URL, json=second)))["done"]
        assert result["draft_id"] == target
        assert (await client.get(path)).json()["can_undo"]
        restored = (await client.post(path + "/undo?expected_version=2")).json()
        assert restored["content"] == old["content"] and restored["version"] == 3
        assert (await client.post(path + "/undo?expected_version=3")).status_code == 409
        single = dict(account_ids=[1, 2, 3], question="把这封改短", selected_draft=target)
        single_done = dict(frames(await client.post(URL, json=single)))["done"]
        assert single_done["draft_id"] == target and "turn_id" not in single_done
        assert (await client.delete(path + "?expected_version=4")).status_code == 204
        assert (await client.get(path)).status_code == 404
