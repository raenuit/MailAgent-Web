"""在本机启动 MailAgent MCP，服务就绪后打开默认浏览器。"""
import argparse
import asyncio
import errno
import os
from pathlib import Path
import socket
import subprocess
import sys
import webbrowser

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
HOST = "127.0.0.1"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="默认 8765")
    parser.add_argument("--no-browser", action="store_true", help="仅启动服务")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口应在 1 到 65535 之间")

    # 从系统 Python 启动时，也只用本项目安装的依赖。
    if Path(sys.prefix).resolve() != ENV.resolve():
        python = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not python.is_file():
            parser.error("请先在项目目录运行 uv sync --locked")
        return subprocess.call([str(python), str(ROOT / "start.py"), *sys.argv[1:]])

    import uvicorn
    from mailagent_desktop.web.app import create_app

    url = f"http://{HOST}:{args.port}/"

    class LocalServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if not self.started:
                return
            print(f"MailAgent MCP  {url}  (Ctrl+C 停止)", flush=True)
            if not args.no_browser:
                try:
                    if await asyncio.to_thread(webbrowser.open, url):
                        return
                except (OSError, webbrowser.Error):
                    pass
                print(f"请手动打开 {url}", flush=True)

    with socket.socket() as sock:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((HOST, args.port))
        except OSError as exc:
            if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise
            parser.error(f"端口 {args.port} 已被占用或不可用，请用 --port 指定其他端口")
        app = create_app(args.port)
        config = uvicorn.Config(app, host=HOST, port=args.port,
                                access_log=False, proxy_headers=False)
        LocalServer(config).run(sockets=[sock])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
