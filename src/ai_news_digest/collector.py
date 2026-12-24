from __future__ import annotations

import calendar
import html
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Sequence

import feedparser
import requests

from .models import Article, Source

log = logging.getLogger(__name__)

USER_AGENT = "ai-news-digest/0.1 (RSS reader)"
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_text(raw: str | None, limit: int) -> str:
    """HTMLタグを除去し、空白を詰めて、limit文字に切り詰める。"""
    text = html.unescape(_TAG_RE.sub(" ", raw or ""))
    return _WS_RE.sub(" ", text).strip()[:limit]


def _entry_datetime(entry) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)


def fetch_source(
    source: Source,
    cutoff: datetime,
    summary_chars: int,
    timeout: float = 15.0,
) -> list[Article]:
    """1つのフィードを取得し、cutoff 以降に公開された記事を返す。"""
    resp = requests.get(source.url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    resp.raise_for_status()
    feed = feedparser.parse(resp.content)

    articles: list[Article] = []
    for entry in feed.entries:
        title = clean_text(entry.get("title"), 300)
        url = (entry.get("link") or "").strip()
        published = _entry_datetime(entry)
        if not title or not url or published is None:
            continue  # 日付不明の記事は古い記事の再配信を避けるためスキップ
        if published < cutoff:
            continue
        summary = clean_text(entry.get("summary") or entry.get("description"), summary_chars)
        articles.append(
            Article(
                title=title,
                url=url,
                source=source.name,
                published=published,
                summary=summary,
                requires_keyword_match=source.keyword_filter,
            )
        )
    return articles


def collect_all(
    sources: Sequence[Source],
    cutoff: datetime,
    summary_chars: int,
    max_workers: int = 8,
) -> tuple[list[Article], list[str]]:
    """全ソースを並列取得する。1ソースの失敗は他に影響させない。

    戻り値: (記事リスト [ソース定義順], 取得に失敗したソース名のリスト)
    """

    def _one(source: Source):
        try:
            return source, fetch_source(source, cutoff, summary_chars), None
        except Exception as exc:  # noqa: BLE001 - ソース単位で握って続行する
            return source, [], exc

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = list(pool.map(_one, sources))  # 入力順を保つ

    articles: list[Article] = []
    failed: list[str] = []
    for source, items, exc in results:
        if exc is not None:
            log.warning("取得失敗: %s (%s)", source.name, exc)
            failed.append(source.name)
        else:
            log.info("取得: %s -> %d件", source.name, len(items))
            articles.extend(items)
    return articles, failed
