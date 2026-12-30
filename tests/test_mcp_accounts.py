import json
import os
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from mailagent_desktop.assistant import mcp_accounts
from mailagent_desktop.assistant.mcp_client import DEFAULT_LOCAL_SERVER_EXE, MCPServerConfig
from mailagent_desktop.web.app import create_app
from mcp_helpers import ORIGIN

pytestmark = pytest.mark.anyio


class _FakeProc:
    def __init__(self, stdout_obj: dict, returncode: int = 0):
        self._stdout = json.dumps(stdout_obj, ensure_ascii=False).encode("utf-8")
        self.returncode = returncode
        self.stdin_received: bytes | None = None

    async def communicate(self, input=None):
        self.stdin_received = input
        return self._stdout, b""

    def kill(self):
        pass

    async def wait(self):
        return self.returncode


def test_cli_prefix_and_derive_account_name():
    local_cfg = MCPServerConfig(command="mcp-email-server.exe", args=("stdio",))
    assert mcp_accounts.cli_prefix(local_cfg) == ["mcp-email-server.exe"]

    uvx_cfg = MCPServerConfig(command="uvx", args=("mcp-email-server@latest", "stdio"))
    assert mcp_accounts.cli_prefix(uvx_cfg) == ["uvx", "mcp-email-server@latest"]

    assert mcp_accounts.derive_account_name("Alice.Wang@qq.com", set()) == "alice-wang"
    assert mcp_accounts.derive_account_name("Alice.Wang@qq.com", {"alice-wang"}) == "alice-wang-2"
    assert mcp_accounts.derive_account_name("_bad@qq.com", set()) == "bad"
    assert mcp_accounts.derive_account_name("___@qq.com", set()) == "mail"


def test_account_input_rejects_bad_secret_and_host():
    with pytest.raises(ValidationError):
        mcp_accounts.AccountCreateInput(
            email="user@qq.com",
            password="abc\ndef",
            imap_host="imap.qq.com",
        )
    with pytest.raises(ValidationError):
        mcp_accounts.AccountCreateInput(
            email="user@qq.com",
            password="secret",
            imap_host="imap.qq.com;rm -rf /",
        )


async def test_add_account_inits_catalog_and_pipes_secret_via_stdin(monkeypatch, tmp_path: Path):
    calls: list[tuple[tuple[str, ...], str | None]] = []
    state = {"mode": "legacy", "catalog_status": "not_configured"}

    async def fake_exec(*cmd, **kw):
        args = tuple(str(x) for x in cmd)
        if ("config", "status") == args[1:3]:
            proc = _FakeProc({
                "ok": True,
                "data": {"mode": state["mode"], "catalog_status": state["catalog_status"]},
            })
        elif ("config", "init") == args[1:3]:
            state["mode"] = "managed"
            state["catalog_status"] = "available"
            proc = _FakeProc({"ok": True, "data": {"mode": "managed", "catalog_revision": 1}})
        elif ("account", "list") == args[1:3]:
            proc = _FakeProc({"ok": True, "data": {"accounts": []}})
        elif ("account", "add") == args[1:3]:
            proc = _FakeProc({"ok": True, "data": {"name": args[3], "revision": 1}})
        else:
            raise AssertionError(f"unexpected CLI call: {args}")

        orig_communicate = proc.communicate

        async def _capture(input=None):
            calls.append((args, input.decode("utf-8") if input is not None else None))
            return await orig_communicate(input=input)

        proc.communicate = _capture
        return proc

    monkeypatch.setattr(mcp_accounts.asyncio, "create_subprocess_exec", fake_exec)
    cfg = MCPServerConfig(
        command="fake-mcp-email-server",
        args=("stdio",),
        env={"MCP_EMAIL_SERVER_CONFIG_PATH": str(tmp_path / "config.toml")},
    )
    payload = mcp_accounts.AccountCreateInput(
        email="123456@qq.com",
        password="SUPER_SECRET_AUTH_CODE",
        imap_host="imap.qq.com",
        smtp_host="smtp.qq.com",
        drafts_mailbox="Drafts",
    )
    res = await mcp_accounts.add_account(payload, config=cfg)
    assert res["name"] == "123456"
    assert res["has_outgoing"] is True

    add_args, add_stdin = next((a, s) for a, s in calls if a[1:3] == ("account", "add"))
    assert "SUPER_SECRET_AUTH_CODE" not in " ".join(add_args)
    assert "--password-stdin" in add_args
    assert "--drafts-mailbox" in add_args and add_args[add_args.index("--drafts-mailbox") + 1] == "Drafts"
    assert add_stdin == "SUPER_SECRET_AUTH_CODE\nSUPER_SECRET_AUTH_CODE\n"

    # IMAP-only account sends only 1 secret line.
    calls.clear()
    imap_only = mcp_accounts.AccountCreateInput(
        email="reader@qq.com",
        password="READ_ONLY_CODE",
        imap_host="imap.qq.com",
    )
    await mcp_accounts.add_account(imap_only, config=cfg)
    add_args, add_stdin = next((a, s) for a, s in calls if a[1:3] == ("account", "add"))
    assert "--smtp-host" not in add_args
    assert add_stdin == "READ_ONLY_CODE\n"


async def test_legacy_config_requires_manual_import_instead_of_overwriting(monkeypatch, tmp_path: Path):
    async def fake_exec(*cmd, **kw):
        if tuple(cmd[1:3]) == ("config", "status"):
            return _FakeProc({"ok": True, "data": {"mode": "legacy", "catalog_status": "not_configured"}})
        if tuple(cmd[1:3]) == ("config", "init"):
            return _FakeProc({"ok": True, "data": {"mode": "legacy"}})
        raise AssertionError(f"unexpected CLI call: {cmd}")

    monkeypatch.setattr(mcp_accounts.asyncio, "create_subprocess_exec", fake_exec)
    cfg = MCPServerConfig(
        command="fake-mcp-email-server",
        args=("stdio",),
        env={"MCP_EMAIL_SERVER_CONFIG_PATH": str(tmp_path / "config.toml")},
    )
    payload = mcp_accounts.AccountCreateInput(
        email="old@qq.com",
        password="secret",
        imap_host="imap.qq.com",
    )
    with pytest.raises(mcp_accounts.MCPAccountError) as exc:
        await mcp_accounts.add_account(payload, config=cfg)
    assert exc.value.status_code == 409
    assert "import-legacy" in exc.value.message


@pytest.mark.skipif(not DEFAULT_LOCAL_SERVER_EXE.exists(), reason="本地未安装 mcp-email-server")
async def test_real_cli_list_accounts_read_only(tmp_path: Path):
    empty_cfg = tmp_path / "config.toml"
    empty_cfg.write_text("", encoding="utf-8")
    cfg = MCPServerConfig(
        command=str(DEFAULT_LOCAL_SERVER_EXE),
        args=("stdio",),
        env={**os.environ, "MCP_EMAIL_SERVER_CONFIG_PATH": str(empty_cfg), "PYTHONUTF8": "1"},
    )
    snap = await mcp_accounts.list_accounts(config=cfg)
    assert snap["mode"] == "legacy"
    assert snap["catalog_status"] == "not_configured"
    assert snap["accounts"] == []
    assert any(p["id"] == "qq" for p in snap["presets"])


async def test_fastapi_mcp_accounts_endpoints_reset_pool_and_hide_secrets(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MAILAGENT_DATA_DIR", str(tmp_path))
    closed = {"count": 0}
    app = create_app()

    async with app.router.lifespan_context(app):
        orig_close = app.state.mcp_pool.close

        async def _track_close():
            closed["count"] += 1
            await orig_close()

        app.state.mcp_pool.close = _track_close

        async def fake_list(config=None):
            return {
                "mode": "managed",
                "catalog_status": "available",
                "catalog_path": str(tmp_path / "catalog.sqlite3"),
                "accounts": [{"name": "qq", "email_address": "u@qq.com", "enabled": True, "revision": 2, "has_outgoing": True}],
                "presets": list(mcp_accounts.EMAIL_PRESETS),
                "storage_note": "ok",
            }

        async def fake_add(payload, config=None):
            return {"name": "qq2", "email_address": payload.email, "has_outgoing": bool(payload.smtp_host)}

        async def fake_test(name, role="incoming", config=None):
            return {"name": name, "role": role, "status": "ok", "message": "连接成功"}

        async def fake_remove(name, expected_revision, config=None):
            return {
                "name": name,
                "revision": expected_revision + 1,
                "credentials_examined": 2,
                "credentials_cleaned": 2,
                "cleanup_required": 0,
            }

        monkeypatch.setattr(mcp_accounts, "list_accounts", fake_list)
        monkeypatch.setattr(mcp_accounts, "add_account", fake_add)
        monkeypatch.setattr(mcp_accounts, "test_account", fake_test)
        monkeypatch.setattr(mcp_accounts, "remove_account", fake_remove)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-MailAgent": "desktop"},
        ) as client:
            # GET
            r = await client.get("/api/assistant/mcp-accounts")
            assert r.status_code == 200
            assert r.json()["accounts"][0]["name"] == "qq"

            # 422 must NOT echo secret password
            bad = await client.post("/api/assistant/mcp-accounts", json={
                "email": "not-an-email",
                "password": "LEAK_CHECK_SECRET_999",
                "imap_host": "imap.qq.com",
            })
            assert bad.status_code == 422
            assert "LEAK_CHECK_SECRET_999" not in bad.text

            # Active chat blocks mutation (409)
            app.state.running_agents["r" * 32] = object()
            busy = await client.post("/api/assistant/mcp-accounts", json={
                "email": "new@qq.com",
                "password": "pw",
                "imap_host": "imap.qq.com",
            })
            assert busy.status_code == 409
            app.state.running_agents.clear()

            # POST add resets pool
            added = await client.post("/api/assistant/mcp-accounts", json={
                "email": "new@qq.com",
                "password": "pw",
                "imap_host": "imap.qq.com",
                "smtp_host": "smtp.qq.com",
            })
            assert added.status_code == 200
            assert added.json()["name"] == "qq2"
            assert closed["count"] == 1

            # POST test
            tested = await client.post("/api/assistant/mcp-accounts/qq/test", json={"role": "incoming"})
            assert tested.status_code == 200
            assert tested.json()["status"] == "ok"

            # DELETE remove resets pool
            removed = await client.delete("/api/assistant/mcp-accounts/qq?revision=2")
            assert removed.status_code == 200
            assert removed.json()["credentials_cleaned"] == 2
            assert closed["count"] == 2

        # CSRF check: missing X-MailAgent header -> 403
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as bare:
            denied = await bare.delete("/api/assistant/mcp-accounts/qq?revision=2")
            assert denied.status_code == 403
