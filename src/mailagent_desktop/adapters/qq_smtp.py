"""QQ SMTP。只有所有信封地址都通过才交付正文，不重试。"""
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate
import smtplib
import ssl

TIMEOUT = 20
UNKNOWN = "发送状态未知，请先到 QQ 邮箱核对已发送记录。系统不会自动重发。"


def compose(review, message_id):
    msg = EmailMessage(policy=SMTP)
    msg["From"] = review.sender
    msg["To"] = ", ".join(review.content.to_addresses)
    if review.content.cc:
        msg["Cc"] = ", ".join(review.content.cc)
    msg["Subject"] = review.content.subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = message_id
    if review.in_reply_to:
        msg["In-Reply-To"] = review.in_reply_to
    if review.references:
        msg["References"] = " ".join(review.references)
    msg.set_content(review.content.body, charset="utf-8", cte="base64")
    return msg.as_bytes()


def deliver(review, message_id, credential):
    try:
        payload = compose(review, message_id)
    except Exception:
        return "failed", "邮件格式无效，请检查地址、主题和正文。"
    smtp = None
    try:
        smtp = smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=TIMEOUT, context=ssl.create_default_context())
        smtp.login(review.sender, credential.get_secret_value())
        if smtp.mail(review.sender)[0] != 250:
            return "failed", "服务器拒绝发件地址，请检查发件账户。"
        for address in dict.fromkeys((*review.content.to_addresses, *review.content.cc)):
            if smtp.rcpt(address)[0] not in (250, 251):
                return "failed", "有收件或抄送地址被拒绝，未提交正文。请检查全部地址。"
        code, _ = smtp.data(payload)
        if code == 250:
            return "accepted", None
        if 400 <= code < 600:
            return "failed", "服务器拒绝邮件，请检查内容或发送限制。"
        return "unknown", UNKNOWN
    except smtplib.SMTPAuthenticationError:
        return "failed", "QQ 邮箱认证失败，请检查授权码及 SMTP 服务设置。"
    except smtplib.SMTPDataError:
        return "failed", "服务器未接受邮件，请检查内容或发送限制。"
    except (TimeoutError, ConnectionError, smtplib.SMTPServerDisconnected):
        return "unknown", UNKNOWN
    except ssl.SSLCertVerificationError:
        return "failed", "无法验证 QQ 邮箱服务器证书。"
    except (smtplib.SMTPException, OSError):
        return "unknown", UNKNOWN
    finally:
        if smtp is not None:
            try:
                smtp.close()
            except OSError:
                pass
