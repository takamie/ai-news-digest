from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Iterable, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .models import Article

_TRACKING_PARAMS = {"fbclid", "gclid", "ref", "ref_src", "mc_cid", "mc_eid", "source"}


def normalize_url(url: str) -> str:
    """トラッキングパラメータ・フラグメント・末尾スラッシュ等を除いた比較用URL。"""
    parts = urlsplit(url.strip())
    scheme = "https" if parts.scheme in ("http", "https") else parts.scheme
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_PARAMS)
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((scheme, host, path, urlencode(query), ""))


def normalize_title(title: str) -> str:
    return re.sub(r"[\W_]+", " ", title.lower()).strip()


def deduplicate(articles: Iterable[Article], title_threshold: float = 0.85) -> list[Article]:
    """URL一致、またはタイトルがほぼ同一の記事を除く。先に現れた記事を残す。"""
    kept: list[Article] = []
    seen_urls: set[str] = set()
    kept_titles: list[str] = []
    for article in articles:
        url_key = normalize_url(article.url)
        if url_key in seen_urls:
            continue
        title_key = normalize_title(article.title)
        if any(
            SequenceMatcher(None, title_key, other).ratio() >= title_threshold
            for other in kept_titles
        ):
            continue
        seen_urls.add(url_key)
        kept_titles.append(title_key)
        kept.append(article)
    return kept


def compile_keywords(keywords: Sequence[str]) -> re.Pattern[str] | None:
    """キーワード群を1つの正規表現にまとめる。空なら None（=全件通す）。

    英数字のみのキーワードは単語境界で判定し、複数形(s/es)を許容する。
    日本語など非ASCIIを含むキーワードは部分一致。
    """
    parts: list[str] = []
    for kw in keywords:
        kw = kw.strip()
        if not kw:
            continue
        if kw.isascii():
            parts.append(r"(?<![A-Za-z0-9])" + re.escape(kw) + r"(?:s|es)?(?![A-Za-z0-9])")
        else:
            parts.append(re.escape(kw))
    if not parts:
        return None
    return re.compile("|".join(parts), re.IGNORECASE)


def apply_keyword_filter(
    articles: Iterable[Article], pattern: re.Pattern[str] | None
) -> list[Article]:
    """requires_keyword_match が True の記事だけキーワード判定する。"""
    result: list[Article] = []
    for article in articles:
        if not article.requires_keyword_match or pattern is None:
            result.append(article)
        elif pattern.search(f"{article.title} {article.summary}"):
            result.append(article)
    return result


def select_candidates(articles: Iterable[Article], limit: int) -> list[Article]:
    """新しい順に並べ、LLMに渡す候補を limit 件に絞る。"""
    return sorted(articles, key=lambda a: a.published, reverse=True)[:limit]
