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
from .summarizer import SYSTEM_PROMPT, build_digest, format_candidates

log = logging.getLogger(__name__)

GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# Anthropic版はツール呼び出しで出力を受け取るが、Gemini版はJSONで直接返させる
GEMINI_SYSTEM_PROMPT = SYSTEM_PROMPT.replace(
    "回答は必ず submit_digest ツールで提出する。",
    "回答は次の形式のJSONのみで返す（前後に説明文やコードブロックを付けない）: "
    '{"overview": "...", "items": [{"id": 1, "title_ja": "...", "summary_ja": "..."}]}',
)

# Gemini の responseSchema（OpenAPI形式。型名は大文字）
GEMINI_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "overview": {"type": "STRING"},
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "INTEGER"},
                    "title_ja": {"type": "STRING"},
                    "summary_ja": {"type": "STRING"},
                },
                "required": ["id", "title_ja", "summary_ja"],
            },
        },
    },
    "required": ["overview", "items"],
}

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
) -> Digest:
    """候補記事から重要なものを選び、日本語で要約する（Gemini 1回呼び出し）。"""
    url = GEMINI_ENDPOINT.format(model=model)
    user_prompt = (
        f"以下は候補記事です。重要度の高いものを最大{max_items}件選び、JSONで回答してください。\n\n"
        + format_candidates(candidates)
    )
    body: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": GEMINI_SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_RESPONSE_SCHEMA,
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
    return build_digest(_extract_json(resp.json()), candidates, max_items)
