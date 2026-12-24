from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Source:
    """収集元フィード。"""

    name: str
    url: str
    # True の場合、キーワードに一致した記事だけを対象にする（一般向けフィード用）
    keyword_filter: bool = True


@dataclass(frozen=True)
class Article:
    """収集した1記事。published はタイムゾーン付き(UTC)。"""

    title: str
    url: str
    source: str
    published: datetime
    summary: str = ""
    requires_keyword_match: bool = False


@dataclass(frozen=True)
class DigestItem:
    """配信する1項目。URLは必ず元記事のものを使う（LLMには生成させない）。"""

    article: Article
    title_ja: str
    summary_ja: str


@dataclass(frozen=True)
class Digest:
    overview: str
    items: list[DigestItem]
