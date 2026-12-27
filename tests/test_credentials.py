import os
import subprocess
import sys

from pydantic import SecretStr
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from mailagent_desktop.email_accounts.credentials import (
    CredentialError, read_credential, set_credential,
)
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.storage.database import create_engine, upgrade_database

pytestmark = [pytest.mark.anyio, pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")]
CODE = SecretStr("example-only-credential-371")


def account(number="12345"):
    address = f"{number}@qq.com"
    return EmailAccount(provider="qq", email=address, account_key=address, auth_type="app_password")


@pytest.fixture
async def sessions(tmp_path):
    path = tmp_path / "mailagent.sqlite3"
    upgrade_database(path)
    engine = create_engine(path)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def test_restart_and_plaintext_absent(sessions, tmp_path, caplog):
    async with sessions.begin() as db:
        row = account()
        await set_credential(db, row, CODE)
        original = row.credential_ciphertext
        await set_credential(db, row, CODE)
        assert original != row.credential_ciphertext
    async with sessions.begin() as db:
        value = await read_credential(db, row.id)
        assert value == CODE
        assert CODE.get_secret_value() not in repr(value)
    assert CODE.get_secret_value() not in caplog.text
    assert not (tmp_path / "master.key.dpapi").exists()
    for file in tmp_path.iterdir():
        assert CODE.get_secret_value().encode() not in file.read_bytes()
    # 新进程读取同一个文件，避免依赖进程内缓存。
    program = """
import asyncio, sys
from pathlib import Path
from sqlalchemy.ext.asyncio import async_sessionmaker
from mailagent_desktop.email_accounts.credentials import read_credential
from mailagent_desktop.storage.database import create_engine
async def check():
    engine = create_engine(Path(sys.argv[1]))
    async with async_sessionmaker(engine)() as session:
        assert (await read_credential(session, 1)).get_secret_value() == sys.stdin.read()
    await engine.dispose()
asyncio.run(check())
"""
    subprocess.run([sys.executable, "-I", "-c", program, str(tmp_path / "mailagent.sqlite3")],
                   input=CODE.get_secret_value(), text=True, check=True, timeout=20)


async def test_wrong_account_tampering_and_status(sessions):
    async with sessions.begin() as db:
        a, b = account(), account("54321")
        await set_credential(db, a, CODE)
        await set_credential(db, b, CODE)
        blob = a.credential_ciphertext
        for bad in (b.credential_ciphertext, blob[:-1] + bytes([blob[-1] ^ 1]), blob[:15]):
            a.credential_ciphertext = bad
            with pytest.raises(CredentialError):
                await read_credential(db, a.id)
        a.credential_ciphertext = blob
        for field in ("email", "account_key", "provider", "auth_type"):
            old = getattr(a, field)
            setattr(a, field, "changed")
            with pytest.raises(CredentialError):
                await read_credential(db, a.id)
            setattr(a, field, old)
        for status in ("paused", "auth_required"):
            a.status = status
            with pytest.raises(CredentialError):
                await read_credential(db, a.id)
        a.status = "active"
        assert await read_credential(db, a.id) == CODE


async def test_old_format_requires_reauthorization(sessions):
    async with sessions.begin() as db:
        row = account()
        row.credential_ciphertext = b"MA\x01" + b"x" * 60
        db.add(row)
        await db.flush()
        with pytest.raises(CredentialError, match="重新授权"):
            await read_credential(db, row.id)
        assert row.credential_ciphertext.startswith(b"MA\x01")
        await set_credential(db, row, CODE)
        assert await read_credential(db, row.id) == CODE


async def test_failed_binding_leaves_no_placeholder(sessions, tmp_path):
    async with sessions.begin() as db:
        with pytest.raises(CredentialError):
            await set_credential(db, account(), SecretStr(" "))
        assert not (tmp_path / "master.key.dpapi").exists()
        incomplete = account()
        incomplete.auth_type = ""
        with pytest.raises(CredentialError):
            await set_credential(db, incomplete, CODE)
    async with sessions.begin() as db:
        assert await db.scalar(select(EmailAccount.id)) is None
        await set_credential(db, account(), CODE)
        await db.rollback()
    async with sessions.begin() as db:
        assert await db.scalar(select(EmailAccount.id)) is None


async def test_dpapi_failure_preserves_existing_credential(sessions, monkeypatch):
    import pywintypes
    import win32crypt

    def fail(*args):
        raise pywintypes.error(5, "CryptProtectData", "private detail")

    async with sessions.begin() as db:
        row = account()
        await set_credential(db, row, CODE)
        original = row.credential_ciphertext
        monkeypatch.setattr(win32crypt, "CryptProtectData", fail)
        with pytest.raises(CredentialError) as exc:
            await set_credential(db, row, SecretStr("replacement"))
        assert "private detail" not in str(exc.value)
        assert row.credential_ciphertext == original
        with pytest.raises(CredentialError):
            await set_credential(db, account("54321"), CODE)
    async with sessions.begin() as db:
        assert (await db.scalars(select(EmailAccount.id))).all() == [1]
        assert await read_credential(db, 1) == CODE
