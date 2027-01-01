"""邮件发送抽象：找回密码 / 邮箱验证链接的投递出口。

backend:
- console：不真正发信，只把邮件内容写进结构化日志（仅 prototype/开发环境用；
  生产档启动自检会拒绝 console，否则重置链接等于只存在服务器日志里）；
- smtp：用标准库 smtplib 连接企业 SMTP 发送，零额外依赖。

测试里用 RecordingMailer 替换 get_mailer() 的返回，直接从 outbox 取验证链接。
"""
from __future__ import annotations

import smtplib
from email.message import EmailMessage
from typing import Optional, Protocol, runtime_checkable

from app.config import settings
from app.observability.tracing import log_event


@runtime_checkable
class Mailer(Protocol):
    def send(self, to: str, subject: str, text: str) -> None: ...


class ConsoleMailer:
    """原型档：只记录，不发送。"""

    def send(self, to: str, subject: str, text: str) -> None:
        log_event("email_sent", backend="console", to=to, subject=subject, body=text)


class SmtpMailer:
    """标准库 SMTP 发送：支持 STARTTLS 与用户名密码认证。"""

    def __init__(self, host: str, port: int = 587, username: str = "",
                 password: str = "", sender: str = "no-reply@enterprise-kb.local",
                 starttls: bool = True, timeout: float = 10.0):
        if not host:
            raise ValueError("EMAIL_BACKEND=smtp 但未配置 SMTP_HOST")
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.sender = sender
        self.starttls = starttls
        self.timeout = timeout

    def send(self, to: str, subject: str, text: str) -> None:
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(text)
        with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as server:
            if self.starttls:
                server.starttls()
            if self.username:
                server.login(self.username, self.password)
            server.send_message(msg)


class RecordingMailer:
    """测试用：把邮件留在内存 outbox，不发网络请求。"""

    def __init__(self):
        self.outbox: list[dict] = []

    def send(self, to: str, subject: str, text: str) -> None:
        self.outbox.append({"to": to, "subject": subject, "text": text})

    def last_to(self, to: str) -> Optional[dict]:
        for item in reversed(self.outbox):
            if item["to"] == to:
                return item
        return None


_mailer: Optional[Mailer] = None


def build_mailer() -> Mailer:
    backend = (settings.EMAIL_BACKEND or "console").lower()
    if backend == "console":
        return ConsoleMailer()
    if backend == "smtp":
        return SmtpMailer(
            host=settings.SMTP_HOST, port=settings.SMTP_PORT,
            username=settings.SMTP_USERNAME, password=settings.SMTP_PASSWORD,
            sender=settings.SMTP_FROM, starttls=settings.SMTP_STARTTLS,
            timeout=settings.SMTP_TIMEOUT_SECONDS,
        )
    raise ValueError(f"未知 EMAIL_BACKEND: {backend!r}（应为 console / smtp）")


def get_mailer() -> Mailer:
    global _mailer
    if _mailer is None:
        _mailer = build_mailer()
    return _mailer


def set_mailer(mailer: Mailer) -> None:
    """测试替换邮件出口用。"""
    global _mailer
    _mailer = mailer


def _reset_mailer() -> None:
    global _mailer
    _mailer = None
