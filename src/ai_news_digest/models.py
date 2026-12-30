from __future__ import annotations

import re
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
    # 講義連動モードのみ: 関連する講義トピックと、「講義の技術・理論がこの出来事とどう関係するか」の解説
    topic: str = ""
    connection_ja: str = ""


@dataclass(frozen=True)
class Digest:
    overview: str
    items: list[DigestItem]


def digest_to_dict(digest: Digest) -> dict:
    """承認待ちの下書きとして保存するため、JSONにできる形へ変換する。"""
    return {
        "overview": digest.overview,
        "items": [
            {
                "title": i.article.title,
                "url": i.article.url,
                "source": i.article.source,
                "published": i.article.published.isoformat(),
                "summary": i.article.summary,
                "requires_keyword_match": i.article.requires_keyword_match,
                "title_ja": i.title_ja,
                "summary_ja": i.summary_ja,
                "topic": i.topic,
                "connection_ja": i.connection_ja,
            }
            for i in digest.items
        ],
    }


def digest_from_dict(data: dict) -> Digest:
    items = []
    for e in data.get("items", []):
        article = Article(
            title=e["title"],
            url=e["url"],
            source=e["source"],
            published=datetime.fromisoformat(e["published"]),
            summary=e.get("summary", ""),
            requires_keyword_match=bool(e.get("requires_keyword_match", False)),
        )
        items.append(
            DigestItem(
                article=article,
                title_ja=e["title_ja"],
                summary_ja=e.get("summary_ja", ""),
                topic=e.get("topic", ""),
                connection_ja=e.get("connection_ja", ""),
            )
        )
    return Digest(overview=data.get("overview", ""), items=items)


def split_topic(topic: str) -> tuple[str, str]:
    """「【第3回】サブエージェント」→ ("第3回", "サブエージェント")。講義回がなければ ("", topic)。"""
    m = re.match(r"^【(第\d+回)】\s*(.*)$", topic or "")
    return (m.group(1), m.group(2)) if m else ("", topic or "")


def relation_label(topic: str) -> str:
    """「講義との関連」の見出し。例: 「第3回関連記事｜講義との関連（サブエージェント）」"""
    session, title = split_topic(topic)
    head = f"{session}関連記事｜講義との関連" if session else "講義との関連"
    return f"{head}（{title}）" if title else head
