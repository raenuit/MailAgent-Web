import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

import pytest

START = Path(__file__).resolve().parents[1] / "start.py"
HTTP = build_opener(ProxyHandler({}))
ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}


def test_port_in_use():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        result = subprocess.run(
            [sys.executable, str(START), "--port", str(port), "--no-browser"],
            capture_output=True, encoding="utf-8", env=ENV, timeout=15,
        )
        assert result.returncode == 2
        assert f"端口 {port} 已被占用" in result.stderr


@pytest.mark.parametrize("automatic", [True, False])
def test_launch(tmp_path, automatic):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}/"
    # 替换打开浏览器的动作，实际启动 Uvicorn，避免测试弹窗。
    script = """
import runpy, sys, webbrowser
def record_open(url):
    print('OPEN', url, flush=True)
    return True
webbrowser.open = record_open
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    cmd = [sys.executable, "-c", script, str(START), "--port", str(port)]
    if not automatic:
        cmd.append("--no-browser")
    env = {**ENV, "MAILAGENT_DATA_DIR": str(tmp_path)}
    with subprocess.Popen(cmd, cwd=tmp_path, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding="utf-8") as process:
        try:
            deadline = time.monotonic() + 15
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with HTTP.open(url + "api/status", timeout=2) as response:
                        assert response.status == 200
                        assert json.load(response) == {"status": "ok", "app": "MailAgent MCP", "mode": "mcp"}
                    break
                except URLError:
                    time.sleep(0.05)
            else:
                pytest.fail("服务未成功启动")
            with HTTP.open(url, timeout=2) as response:
                assert response.headers.get_content_type() == "text/html"
                assert "MailAgent" in response.read().decode()
        finally:
            process.terminate()
            output, _ = process.communicate(timeout=5)
        assert (tmp_path / "mailagent_mcp.sqlite3").is_file()
        assert [line for line in output.splitlines() if line.startswith("OPEN ")] == ["OPEN " + url] * int(automatic)
        assert "#ticket=" not in output
