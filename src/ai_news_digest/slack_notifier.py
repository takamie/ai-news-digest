from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

import requests

from .models import Digest, relation_label

log = logging.getLogger(__name__)


def _escape(text: str) -> str:
    """Slack mrkdwn の特殊文字をエスケープする。"""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _safe_url(url: str) -> str:
    """<url|text> 記法を壊す文字をパーセントエンコードする。"""
    return (
        url.replace("<", "%3C").replace(">", "%3E").replace("|", "%7C").replace(" ", "%20")
    )


def build_message(digest: Digest, now_local: datetime) -> dict[str, Any]:
    """Block Kit 形式のSlackメッセージ(payload)を組み立てる。"""
    date_str = now_local.strftime("%Y-%m-%d")
    title = f"AI・LLM・エージェント ニュース ({date_str})"

    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": f"🤖 {title}", "emoji": True}}
    ]
    if digest.overview:
        blocks.append(
            {"type": "section", "text": {"type": "mrkdwn", "text": _escape(digest.overview)}}
        )
    blocks.append({"type": "divider"})

    for i, item in enumerate(digest.items, start=1):
        link = f"<{_safe_url(item.article.url)}|{_escape(item.title_ja[:200])}>"
        lines = [f"*{i}. {link}*"]
        if item.summary_ja:
            lines.append(_escape(item.summary_ja[:600]))
        if item.connection_ja:
            lines.append(
                f"📚 *{_escape(relation_label(item.topic)[:100])}*: {_escape(item.connection_ja[:400])}"
            )
        lines.append(f"_{_escape(item.article.source)}_")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}})

    blocks.append(
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": "要約はAIが生成しています。詳細は各リンク先の元記事をご確認ください。"}
            ],
        }
    )
    return {
        "text": f"{title}（{len(digest.items)}件）",  # 通知・フォールバック用
        "blocks": blocks,
        "unfurl_links": False,
        "unfurl_media": False,
    }


def post_to_slack(
    webhook_url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 15.0,
    retries: int = 3,
) -> None:
    """Incoming Webhook に投稿する。429/5xx/接続エラーのみリトライ。"""
    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(webhook_url, json=payload, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == retries:
                raise
            log.warning("Slack投稿エラー(%s) リトライ %d/%d", exc, attempt, retries)
            time.sleep(2**attempt)
            continue

        if resp.status_code == 429 or resp.status_code >= 500:
            if attempt == retries:
                resp.raise_for_status()
            try:
                wait = min(float(resp.headers.get("Retry-After", 2**attempt)), 30.0)
            except ValueError:
                wait = float(2**attempt)
            log.warning("Slack応答 %d リトライ %d/%d", resp.status_code, attempt, retries)
            time.sleep(wait)
            continue

        resp.raise_for_status()  # 4xx（URL不正・payload不正など）は即失敗
        return
