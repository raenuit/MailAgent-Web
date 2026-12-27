"""QQ 个人邮箱专用的输入规则。"""
import re

from pydantic import SecretStr

from .base import AuthorizationRejected


def normalize_address(address: str) -> str:
    # 规范化邮箱地址，目前仅接受数字 QQ 号对应的邮箱。
    address = address.strip().lower()
    if not re.fullmatch(r"[1-9][0-9]{0,63}@qq\.com", address):
        raise ValueError("首版请使用数字 QQ 号对应的 @qq.com 地址。")
    return address


def validate_code(credential: SecretStr) -> None:
    # 只检查授权码格式，实际有效性由邮箱服务器验证。
    code = credential.get_secret_value()
    if not code or not code.isascii() or not code.isprintable() or any(c.isspace() for c in code):
        raise AuthorizationRejected
