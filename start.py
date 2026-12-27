"""在本机启动 MailAgent，服务就绪后打开默认浏览器。"""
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
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--practice-deepseek", action="store_true", help="独立虚构邮箱，调用已配置的真实 DeepSeek，会产生费用")
    modes.add_argument("--practice", action="store_true", help="离线体验，使用独立的虚构邮箱和本地模拟问答")
    modes.add_argument("--eval-deepseek", action="store_true", help="独立 86 封测评库，调用已配置的真实 DeepSeek，会产生费用")
    modes.add_argument("--eval", action="store_true", help="离线查看 86 封测评库（data/eval）")
    parser.add_argument("--port", type=int, help="默认 8765，离线体验 8767，DeepSeek 体验 8768，离线测评 8769，DeepSeek 测评 8770")
    parser.add_argument("--no-browser", action="store_true", help="仅启动服务")
    args = parser.parse_args()
    if args.port is None:
        args.port = (8770 if args.eval_deepseek else 8769 if args.eval
                     else 8768 if args.practice_deepseek else 8767 if args.practice else 8765)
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
            print(f"MailAgent Desktop  {url}  (Ctrl+C 停止)", flush=True)
            if not args.no_browser:
                try:
                    if await asyncio.to_thread(webbrowser.open, url):
                        return
                except (OSError, webbrowser.Error):
                    pass
                print(f"请手动打开 {url}", flush=True)

    # 将绑定成功的同一个套接字交给服务，避免检查后端口又被占用。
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
        if args.eval or args.eval_deepseek:
            from scripts.seed_eval import eval_app
            app = asyncio.run(eval_app(args.port, deepseek=args.eval_deepseek))
        elif args.practice or args.practice_deepseek:
            from scripts.practice import practice_app
            app = asyncio.run(practice_app(args.port, deepseek=args.practice_deepseek))
        else:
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
