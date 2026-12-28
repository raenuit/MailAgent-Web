"""Dreaming 输入与候选共用的凭据和拒绝记录过滤。"""
import re

# 只筛明确拒绝记录的指令、带值的凭据及可辨认的密钥格式。主题词本身可以是普通偏好。
_OPT_OUT = re.compile(
    r"(?:不要|(?<!特)别|不用|不必|禁止|勿|不许|无需|不需要|不想让你|不希望你)\s*(?:再|帮我|给我|替我)?\s*"
    r"(?:(?:把|将)[^。！？\n]{1,60}?)?(?:记住|记下|记到|记入|记录|记忆|保存|存下|存入|存到|写入|加入长期记忆|存(?!在)|记(?!得))"
    r"|(?:do\s+not|don['’]t|never)\s+(?:remember|memorize|save|store|record)\b", re.I,
)
_CREDENTIAL = re.compile(
    r"(?:密码|口令|密钥|秘钥|验证码|授权码|私钥|令牌|银行卡(?:号)?|信用卡(?:号)?|身份证(?:号)?"
    r"|password|passcode|secret|token|api[_ -]?key|otp|cvv|card\s+number)"
    r"(?:[\"'”’]?\s*(?:是|为|[:：=]|is\b)\s*\S|[\s\"'“‘]*\d{3,}|\s+[a-z0-9_.+/-]*\d[a-z0-9_.+/-]{3,})"
    r"|(?:密码|口令|密钥|秘钥|授权码|私钥|令牌|验证码)\s*[a-z0-9_./+-]{4,}"
    r"|(?:api[_ -]?key|access[_ -]?token)\s+[a-z0-9_./+-]{8,}"
    r"|(?<![a-z0-9])(?:bearer\s+|sk-|gh[pousr]_)[a-z0-9_.+/-]{8,}|-----BEGIN [A-Z ]*PRIVATE KEY-----", re.I,
)
_CARD = re.compile(r"(?<!\d)(?:[3-6]\d{3})(?:[ -]?\d{4}){3}(?!\d)")


def _card_number(match: re.Match) -> bool:
    # 无标签的长编号只有符合常见卡号格式且通过 Luhn 校验才拦截。
    digits = [int(c) for c in match.group() if c.isdecimal()]
    total = sum(digits[1::2]) + sum(2 * d if d < 5 else 2 * d - 9 for d in digits[::2])
    return total % 10 == 0


def contains_credential(text: str) -> bool:
    """检测带值的凭据、私钥或通过 Luhn 校验的银行卡号（不含拒记指令）。"""
    return bool(_CREDENTIAL.search(text)
                or any(_card_number(m) for m in _CARD.finditer(text)))


def eligible(question: str) -> bool:
    return not (_OPT_OUT.search(question) or contains_credential(question))
