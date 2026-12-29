from __future__ import annotations

import smtplib
import ssl
from ipaddress import ip_address
from email.message import EmailMessage
from email.utils import formataddr
from html import escape
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

from backend.config import settings


class EmailSender(Protocol):
    def send(self, to_email: str, subject: str, text_body: str, html_body: str) -> None:
        ...


class EmailDeliveryError(RuntimeError):
    code = "registration_email_delivery_failed"


def _frontend_origin(origin: str | None = None) -> str:
    parts = urlsplit((settings.public_frontend_url if origin is None else origin).strip())
    try:
        port = parts.port
    except ValueError as exc:
        raise EmailDeliveryError() from exc
    if (
        parts.scheme not in {"http", "https"}
        or not parts.netloc
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
        or port == 0
    ):
        raise EmailDeliveryError()
    if settings.runtime_environment == "production" and parts.scheme != "https":
        raise EmailDeliveryError()
    if parts.scheme == "http" and not _is_loopback_host(parts.hostname):
        raise EmailDeliveryError()
    return urlunsplit((parts.scheme, parts.netloc, "", "", "")).rstrip("/")


def _is_loopback_host(hostname: str) -> bool:
    if hostname.casefold() == "localhost":
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


def _account_link(path: str, token: str, account_type: str, origin: str | None = None) -> str:
    # Only a navigation hint for expired links. The token identifies the account.
    query = "?as=student" if account_type == "student" else ""
    return f"{_frontend_origin(origin)}{path}{query}#token={token}"


def verification_message(username: str, token: str, account_type: str = "teacher") -> tuple[str, str, str]:
    role = "学生" if account_type == "student" else "教师"
    link = _account_link("/register/verify", token, account_type)
    html_username = escape(username)
    subject = f"确认 SmarTAI {role}账号"
    text = (
        f"你好，{username}\n\n请尽快点击下面的链接确认 SmarTAI {role}账号，"
        "打开页面后仍需再次点击确认：\n"
        f"{link}\n\n如果不是你本人操作，可以忽略此邮件。"
    )
    html = (
        f"<p>你好，{html_username}</p><p>请尽快点击下面的按钮确认 SmarTAI {role}账号，"
        "打开页面后仍需再次点击确认。</p>"
        f'<p><a href="{escape(link, quote=True)}">确认{role}账号</a></p>'
        f"<p>纯文本链接：{escape(link)}</p><p>如果不是你本人操作，可以忽略此邮件。</p>"
    )
    return subject, text, html


def password_reset_message(
    username: str, token: str, *, origin: str | None = None, account_type: str = "teacher",
) -> tuple[str, str, str]:
    link = _account_link("/reset-password", token, account_type, origin)
    html_username = escape(username)
    subject = "SmarTAI 密码重置"
    text = (
        f"你好，{username}\n\n你请求了 SmarTAI 密码重置。请尽快打开链接并设置新密码：\n"
        f"{link}\n\n如果不是你本人操作，可以忽略此邮件，原密码不会改变。"
    )
    html = (
        f"<p>你好，{html_username}</p><p>你请求了 SmarTAI 密码重置。"
        "请尽快点击下面的按钮设置新密码。</p>"
        f'<p><a href="{escape(link, quote=True)}">重置密码</a></p>'
        f"<p>纯文本链接：{escape(link)}</p>"
        "<p>如果不是你本人操作，可以忽略此邮件，原密码不会改变。</p>"
    )
    return subject, text, html


class SMTPEmailSender:
    def send(self, to_email: str, subject: str, text_body: str, html_body: str) -> None:
        if not settings.smtp_host or not settings.smtp_username or not settings.smtp_password:
            raise EmailDeliveryError()
        from_address = settings.mail_from_address.strip() or settings.smtp_username.strip()
        if not from_address:
            raise EmailDeliveryError()
        message = EmailMessage()
        message["From"] = formataddr((settings.mail_from_name.strip() or "SmarTAI", from_address))
        message["To"] = to_email
        message["Subject"] = subject
        message.set_content(text_body)
        message.add_alternative(html_body, subtype="html")
        try:
            if settings.smtp_security == "ssl":
                with smtplib.SMTP_SSL(
                    settings.smtp_host,
                    settings.smtp_port,
                    timeout=settings.smtp_timeout_seconds,
                    context=ssl.create_default_context(),
                ) as client:
                    client.login(settings.smtp_username, settings.smtp_password)
                    client.send_message(message)
            else:
                with smtplib.SMTP(
                    settings.smtp_host,
                    settings.smtp_port,
                    timeout=settings.smtp_timeout_seconds,
                ) as client:
                    client.ehlo()
                    client.starttls(context=ssl.create_default_context())
                    client.ehlo()
                    client.login(settings.smtp_username, settings.smtp_password)
                    client.send_message(message)
        except Exception as exc:
            raise EmailDeliveryError() from exc


def get_email_sender() -> EmailSender:
    return SMTPEmailSender()
