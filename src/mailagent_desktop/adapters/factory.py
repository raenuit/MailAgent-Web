from .base import BaseEmailAdapter
from .imap import IMAPAdapter
from .providers import PROVIDERS, IMAPSettings


class UnsupportedProvider(ValueError):
    """已绑定的服务商未配置可用适配器。"""


def get_adapter(provider: str) -> BaseEmailAdapter:
    # 根据服务端配置创建适配器，实际连接在调用邮箱操作时建立。
    config = PROVIDERS.get(provider)
    if config and isinstance(config.settings, IMAPSettings):
        return IMAPAdapter(config.settings)
    raise UnsupportedProvider("暂不支持该邮箱服务商或接入方式")
