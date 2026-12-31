from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Blocklist:
    """配信しない記事の条件。キーワード（題名・概要）、ドメイン、情報源の名前。"""

    keywords: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.keywords or self.domains or self.sources)


def block_reason(article: Article, blocklist: Blocklist, pattern: re.Pattern[str] | None = None) -> str | None:
    """ブロック対象ならその理由（短い文字列）、対象でなければ None。"""
    if blocklist.sources and article.source in blocklist.sources:
        return f"情報源: {article.source}"
    host = (urlsplit(article.url).hostname or "").lower().removeprefix("www.")
    for d in blocklist.domains:
        d = d.lower().removeprefix("www.")
        if host == d or host.endswith("." + d):
            return f"ドメイン: {d}"
    if pattern is None:
        pattern = compile_keywords(blocklist.keywords)
    if pattern is not None:
        text = unicodedata.normalize("NFKC", f"{article.title}\n{article.summary}")
        m = pattern.search(text)
        if m:
            return f"キーワード: {m.group(0)}"
    return None


def apply_blocklist(
    articles: Iterable[Article], blocklist: Blocklist
) -> tuple[list[Article], list[tuple[Article, str]]]:
    """(残す記事, [(除いた記事, 理由)]) を返す。"""
    pattern = compile_keywords(blocklist.keywords)
    kept: list[Article] = []
    blocked: list[tuple[Article, str]] = []
    for a in articles:
        reason = block_reason(a, blocklist, pattern) if blocklist else None
        if reason:
            blocked.append((a, reason))
        else:
            kept.append(a)
    return kept, blocked
