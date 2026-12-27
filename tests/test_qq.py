import imaplib
import ssl
import threading

import pytest
from pydantic import SecretStr

from mailagent_desktop.adapters.base import AuthorizationRejected, BaseEmailAdapter, ProviderUnavailable
from mailagent_desktop.adapters.factory import get_adapter
from mailagent_desktop.adapters.imap import IMAPAdapter
from mailagent_desktop.adapters.providers import IMAPSettings, PROVIDERS, ProviderConfig
from mailagent_desktop.adapters.qq import normalize_address, validate_code

CODE = SecretStr("fakecode")


@pytest.mark.anyio
async def test_readonly_qq(imap_client):
    adapter = get_adapter("qq")
    assert isinstance(adapter, BaseEmailAdapter)
    mailbox = imap_client.return_value.__enter__.return_value
    mailbox.select.return_value = ("OK", [b"0"])
    thread = threading.get_ident()
    calls = []
    mailbox.login.side_effect = lambda *_: calls.append(threading.get_ident())
    assert await adapter.inbox_count(normalize_address(" 12345@QQ.com "), CODE) == 0
    assert calls[0] != thread
    assert imap_client.call_args.args == ("imap.qq.com", 993)
    context = imap_client.call_args.kwargs["ssl_context"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    mailbox.login.assert_called_once_with("12345@qq.com", "fakecode")
    mailbox.select.assert_called_once_with("INBOX", readonly=True)
    mailbox.fetch.assert_not_called()
    imap_client.return_value.__exit__.assert_called_once()


@pytest.mark.anyio
async def test_other_imap_configuration(imap_client, monkeypatch):
    monkeypatch.setitem(PROVIDERS, "example", ProviderConfig(
        IMAPSettings("imap.example.com", 1993), str.lower, validate_code,
    ))
    adapter = get_adapter("example")
    assert isinstance(adapter, IMAPAdapter)
    mailbox = imap_client.return_value.__enter__.return_value
    mailbox.select.return_value = ("OK", [b"28"])
    assert await adapter.inbox_count("user@example.com", CODE) == 28
    assert imap_client.call_args.args == ("imap.example.com", 1993)


def test_unknown_provider(imap_client):
    with pytest.raises(ValueError):
        get_adapter("unknown")
    imap_client.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("error,expected", [
    (imaplib.IMAP4.error, AuthorizationRejected),
    (imaplib.IMAP4.abort, ProviderUnavailable),
    (TimeoutError, ProviderUnavailable),
    (ssl.SSLError, ProviderUnavailable),
])
async def test_adapter_errors(imap_client, error, expected):
    mailbox = imap_client.return_value.__enter__.return_value
    mailbox.login.side_effect = error("fakecode")
    with pytest.raises(expected) as exc:
        await get_adapter("qq").inbox_count("12345@qq.com", CODE)
    assert "fakecode" not in str(exc.value)
    mailbox.select.assert_not_called()
    imap_client.return_value.__exit__.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize("reply,expected", [
    (("NO", [None]), AuthorizationRejected),
    (("OK", [b"invalid"]), ProviderUnavailable),
])
async def test_select_errors(imap_client, reply, expected):
    imap_client.return_value.__enter__.return_value.select.return_value = reply
    with pytest.raises(expected):
        await get_adapter("qq").inbox_count("12345@qq.com", CODE)


@pytest.mark.parametrize("code", ["", "a\nb", "a b"])
def test_invalid_code(code):
    with pytest.raises(AuthorizationRejected):
        validate_code(SecretStr(code))


def test_invalid_qq_address():
    with pytest.raises(ValueError):
        normalize_address("123@example.com")
