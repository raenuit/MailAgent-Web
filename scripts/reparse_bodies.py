"""显式指定本地账户 ID，重新获取正文部分，失败时保留已有文本。"""
import argparse
import asyncio

from mailagent_desktop.web.app import create_app
from mailagent_desktop.emails.sync import SyncProgress, sync_inbox


async def run(account_id):
    app = create_app()
    async with app.router.lifespan_context(app):
        result = await sync_inbox(app.state.sessions, account_id, SyncProgress(), reparse=True)
        print(f"处理成功 {result['saved']} 封，失败 {result['failed']} 封。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-id", type=int, required=True)
    args = parser.parse_args()
    try:
        asyncio.run(run(args.account_id))
    except Exception as exc:
        raise SystemExit(f"重新解析中断，已提交的记录保留。错误类别 {type(exc).__name__}") from None
