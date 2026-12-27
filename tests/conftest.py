from unittest.mock import patch

import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def imap_client():
    """协议测试只使用模拟连接，禁止误连真实邮箱。"""
    with (
        patch("socket.create_connection", side_effect=AssertionError("禁止真实 IMAP 连接")),
        patch("mailagent_desktop.adapters.imap.imaplib.IMAP4_SSL") as client,
    ):
        yield client
