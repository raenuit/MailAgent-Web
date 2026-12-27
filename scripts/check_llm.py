"""手动检查模型连通性，只发送固定测试文本，不访问邮件。"""
import asyncio
import os

from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.llm.openai_client import OpenAIClient


async def main():
    key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not key:
        print("未提供 DEEPSEEK_API_KEY，跳过真实请求。")
        return
    client = OpenAIClient(api_key=key, base_url="https://api.deepseek.com",
                          model=os.getenv("DEEPSEEK_MODEL", "deepseek-flash"))
    try:
        result = await client.chat([{"role": "user", "content": "请只回答 OK"}], max_tokens=32)
        if (result.choices[0].message.content or "").strip() != "OK":
            raise SystemExit("已连接，返回内容与预期不一致。")
        if result.usage:
            print(f"连接成功，输入 {result.usage.prompt_tokens}，输出 {result.usage.completion_tokens} tokens。")
        else:
            print("连接成功，服务未提供用量。")
    except ModelError as exc:
        raise SystemExit(f"请求失败（{exc.code}）") from None
    finally:
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
