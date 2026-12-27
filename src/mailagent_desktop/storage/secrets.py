"""当前 Windows 用户的本机凭证保护。"""
import os


class CredentialError(Exception):
    """凭证不可用或无法验证。"""


def dpapi(data: bytes, context: bytes, *, protect: bool) -> bytes:
    """额外熵绑定用途和身份。只使用当前 Windows 用户范围，禁止弹窗。"""
    if os.name != "nt":
        raise CredentialError("当前仅支持 Windows 用户凭证保护")
    import pywintypes
    import win32crypt
    from win32cryptcon import CRYPTPROTECT_UI_FORBIDDEN

    try:
        if protect:
            return win32crypt.CryptProtectData(
                data, "MailAgent Desktop credential", context, None, None, CRYPTPROTECT_UI_FORBIDDEN,
            )
        _, plain = win32crypt.CryptUnprotectData(
            data, context, None, None, CRYPTPROTECT_UI_FORBIDDEN,
        )
        return plain
    except pywintypes.error:
        raise CredentialError("当前 Windows 用户无法保护或读取该凭证") from None
