import asyncio
import smtplib
import ssl
from email.message import EmailMessage

from .config import Settings


class MailDeliveryError(Exception):
    pass


def send_verification_email_sync(settings: Settings, recipient: str, code: str, purpose: str) -> None:
    title = {'register': '注册验证码', 'login': '登录验证码'}[purpose]
    minutes, seconds = divmod(settings.email_code_ttl_seconds, 60)
    duration = f'{minutes} 分钟' if minutes else ''
    if seconds:
        duration += f'{seconds} 秒'
    username = settings.smtp_username.strip()
    host, port = settings.smtp_host.strip(), settings.smtp_port
    try:
        msg = EmailMessage()
        msg['From'] = settings.smtp_from.strip() or username
        msg['To'] = recipient
        msg['Subject'] = f'【行迹】{title}'
        msg.set_content(f'您的行迹{title}是 {code}，有效期为 {duration}。\n'
                        '切勿向任何人泄露验证码。如非本人操作，请忽略此邮件。', charset='utf-8')
        context = ssl.create_default_context()
        if settings.smtp_use_ssl:
            client = smtplib.SMTP_SSL(host, port, timeout=10, context=context)
        else:
            client = smtplib.SMTP(host, port, timeout=10)
        with client as smtp:
            if not settings.smtp_use_ssl:
                smtp.starttls(context=context)
            smtp.login(username, settings.smtp_password)
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException, ValueError):
        raise MailDeliveryError('验证码邮件发送失败，请稍后重试') from None


async def send_verification_email(settings: Settings, recipient: str, code: str, purpose: str) -> None:
    await asyncio.to_thread(send_verification_email_sync, settings, recipient, code, purpose)
