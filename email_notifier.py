from __future__ import annotations

import logging
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from html import escape

from .config import SmtpSettings
from .models import Digest
from .recipients import parse_recipients  # noqa: F401  (従来の import 先を維持)

log = logging.getLogger(__name__)


def _is_http_url(url: str) -> bool:
    return url.lower().startswith(("http://", "https://"))


def build_email(
    digest: Digest,
    now_local: datetime,
    *,
    sender: str,
    recipients: list[str],
    subject_prefix: str = "",
) -> EmailMessage:
    """プレーンテキスト＋HTMLのマルチパートメールを組み立てる。"""
    date_str = now_local.strftime("%Y-%m-%d")
    title = f"AI・LLM・エージェント ニュース ({date_str})"

    msg = EmailMessage()
    msg["Subject"] = f"{subject_prefix}{title}"
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)

    # --- プレーンテキスト ---
    lines = [title, ""]
    if digest.overview:
        lines += [digest.overview, ""]
    for i, item in enumerate(digest.items, start=1):
        lines.append(f"{i}. {item.title_ja}")
        lines.append(f"   {item.article.url}")
        if item.summary_ja:
            lines.append(f"   {item.summary_ja}")
        if item.connection_ja:
            label = f"【講義との関連: {item.topic}】" if item.topic else "【講義との関連】"
            lines.append(f"   {label}{item.connection_ja}")
        lines.append(f"   ({item.article.source})")
        lines.append("")
    lines.append("※ 要約はAIが生成しています。詳細は各リンク先の元記事をご確認ください。")
    msg.set_content("\n".join(lines))

    # --- HTML（値はすべてエスケープ。リンクは http(s) のみ） ---
    parts = [
        '<div style="font-family:-apple-system,Segoe UI,Hiragino Sans,Meiryo,sans-serif;'
        'max-width:640px;line-height:1.6;color:#222">',
        f'<h2 style="margin:0 0 12px">🤖 {escape(title)}</h2>',
    ]
    if digest.overview:
        parts.append(f"<p>{escape(digest.overview)}</p>")
    parts.append('<hr style="border:none;border-top:1px solid #ddd">')
    for i, item in enumerate(digest.items, start=1):
        heading = escape(f"{i}. {item.title_ja}")
        if _is_http_url(item.article.url):
            heading = f'<a href="{escape(item.article.url, quote=True)}">{heading}</a>'
        parts.append(f'<h3 style="margin:16px 0 4px;font-size:16px">{heading}</h3>')
        if item.summary_ja:
            parts.append(f'<p style="margin:0 0 4px">{escape(item.summary_ja)}</p>')
        if item.connection_ja:
            label = f"講義との関連（{item.topic}）" if item.topic else "講義との関連"
            parts.append(
                '<p style="margin:0 0 4px;padding:6px 10px;background:#f3f7ff;'
                f'border-left:3px solid #4a7bd0">📚 <b>{escape(label)}</b>: '
                f"{escape(item.connection_ja)}</p>"
            )
        parts.append(
            f'<p style="margin:0;color:#777;font-size:12px">{escape(item.article.source)}</p>'
        )
    parts.append(
        '<hr style="border:none;border-top:1px solid #ddd">'
        '<p style="color:#777;font-size:12px">要約はAIが生成しています。'
        "詳細は各リンク先の元記事をご確認ください。</p></div>"
    )
    msg.add_alternative("".join(parts), subtype="html")
    return msg


def send_email(smtp: SmtpSettings, msg: EmailMessage, *, timeout: float = 30.0) -> None:
    """SMTPで送信する。security は starttls / ssl / none。"""
    if smtp.security == "ssl":
        client = smtplib.SMTP_SSL(
            smtp.host, smtp.port, timeout=timeout, context=ssl.create_default_context()
        )
    else:
        client = smtplib.SMTP(smtp.host, smtp.port, timeout=timeout)
    with client as server:
        if smtp.security == "starttls":
            server.starttls(context=ssl.create_default_context())
        if smtp.username:
            server.login(smtp.username, smtp.password or "")
        server.send_message(msg)
    log.info("メールを送信しました: %s", msg["To"])
