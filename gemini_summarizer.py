"""Gemini API（Google）で記事の選定・日本語要約を行う。

Anthropic版（summarizer.summarize）と同じ入出力。追加ライブラリは不要で、
requests だけで Gemini の generateContent REST API を呼ぶ。
APIキーは HTTP ヘッダ(x-goog-api-key)で送る（URLには含めない）。
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Sequence

import requests

from .models import Article, Digest
from .summarizer import (
    LECTURE_PROMPT,
    SYSTEM_PROMPT,
    build_digest,
    format_candidates,
    format_topics,
)

log = logging.getLogger(__name__)

GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

_JSON_EXAMPLE = '{"overview": "...", "items": [{"id": 1, "title_ja": "...", "summary_ja": "..."}]}'
_JSON_EXAMPLE_LECTURE = (
    '{"overview": "...", "items": [{"id": 1, "topic_id": 3, "title_ja": "...", '
    '"summary_ja": "...", "connection_ja": "..."}]}'
)


def system_prompt(lecture: bool = False) -> str:
    """Anthropic版はツール呼び出しで出力を受け取るが、Gemini版はJSONで直接返させる。"""
    example = _JSON_EXAMPLE_LECTURE if lecture else _JSON_EXAMPLE
    base = SYSTEM_PROMPT.replace(
        "回答は必ず submit_digest ツールで提出する。",
        f"回答は次の形式のJSONのみで返す（前後に説明文やコードブロックを付けない）: {example}",
    )
    return base + (LECTURE_PROMPT if lecture else "")


# 互換用: 講義連動でない場合のプロンプト
GEMINI_SYSTEM_PROMPT = system_prompt(False)


def response_schema(lecture: bool = False) -> dict[str, Any]:
    """Gemini の responseSchema（OpenAPI形式。型名は大文字）。"""
    props: dict[str, Any] = {
        "id": {"type": "INTEGER"},
        "title_ja": {"type": "STRING"},
        "summary_ja": {"type": "STRING"},
    }
    required = ["id", "title_ja", "summary_ja"]
    if lecture:
        props["topic_id"] = {"type": "INTEGER"}
        props["connection_ja"] = {"type": "STRING"}
        required += ["topic_id", "connection_ja"]
    return {
        "type": "OBJECT",
        "properties": {
            "overview": {"type": "STRING"},
            "items": {
                "type": "ARRAY",
                "items": {"type": "OBJECT", "properties": props, "required": required},
            },
        },
        "required": ["overview", "items"],
    }


GEMINI_RESPONSE_SCHEMA: dict[str, Any] = response_schema(False)

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def _post(url: str, api_key: str, body: dict[str, Any], *, timeout: float, retries: int = 3):
    """POSTする。429/5xx/接続エラーのみリトライし、それ以外の応答はそのまま返す。"""
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == retries:
                raise
            log.warning("Gemini接続エラー(%s) リトライ %d/%d", exc, attempt, retries)
            time.sleep(2**attempt)
            continue
        if (resp.status_code == 429 or resp.status_code >= 500) and attempt < retries:
            log.warning("Gemini応答 %d リトライ %d/%d", resp.status_code, attempt, retries)
            time.sleep(2**attempt)
            continue
        return resp
    raise AssertionError("unreachable")  # pragma: no cover


def _extract_json(data: dict[str, Any]) -> dict[str, Any]:
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Geminiの応答に候補がありません（promptFeedback={data.get('promptFeedback')}）")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    # 思考(thought)パートは除き、本文のテキストだけをつなぐ
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    text = _FENCE_RE.sub("", text).strip()
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise RuntimeError("Geminiの応答がJSONオブジェクトではありません")
    return raw


def summarize_gemini(
    candidates: Sequence[Article],
    max_items: int,
    model: str,
    api_key: str,
    *,
    timeout: float = 90.0,
    max_output_tokens: int = 8192,
    topics: Sequence[str] | None = None,
) -> Digest:
    """候補記事から重要なものを選び、日本語で要約する（Gemini 1回呼び出し）。

    topics（講義トピック）を渡すと、講義連動モードになる。
    """
    lecture = bool(topics)
    url = GEMINI_ENDPOINT.format(model=model)
    if lecture:
        user_prompt = (
            f"以下は講義トピック一覧と候補記事です。講義トピックと関連する重要な記事を最大{max_items}件選び、"
            "JSONで回答してください。\n\n"
            f"## 講義トピック一覧\n{format_topics(topics or [])}\n\n"
            f"## 候補記事\n{format_candidates(candidates)}"
        )
    else:
        user_prompt = (
            f"以下は候補記事です。重要度の高いものを最大{max_items}件選び、JSONで回答してください。\n\n"
            + format_candidates(candidates)
        )
    body: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": system_prompt(lecture)}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": response_schema(lecture),
            "maxOutputTokens": max_output_tokens,
        },
    }

    resp = _post(url, api_key, body, timeout=timeout)
    if resp.status_code == 400:
        # スキーマ指定が受け付けられない場合に備え、JSON指定だけ（プロンプトで形式を指示済み）で1回やり直す
        log.warning("Geminiがスキーマ指定を拒否しました。スキーマなしで再試行します: %s", resp.text[:200])
        retry_config = {k: v for k, v in body["generationConfig"].items() if k != "responseSchema"}
        resp = _post(url, api_key, {**body, "generationConfig": retry_config}, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError(f"Gemini APIエラー {resp.status_code}: {resp.text[:300]}")
    return build_digest(_extract_json(resp.json()), candidates, max_items, topics)
