from collections.abc import Callable
from dataclasses import dataclass

from pydantic import SecretStr

from . import qq


@dataclass(frozen=True)
class IMAPSettings:
    host: str
    port: int = 993


@dataclass(frozen=True)
class ProviderConfig:
    settings: IMAPSettings
    normalize_address: Callable[[str], str]
    validate_code: Callable[[SecretStr], None]


# 只允许由服务端配置连接目标和校验规则。
PROVIDERS: dict[str, ProviderConfig] = {
    "qq": ProviderConfig(
        settings=IMAPSettings(host="imap.qq.com"),
        normalize_address=qq.normalize_address,
        validate_code=qq.validate_code,
    ),
}
