from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ai_news_digest.models import Article

NOW = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def now() -> datetime:
    return NOW


def make_article(
    title: str = "Title",
    url: str = "https://example.com/a",
    source: str = "S1",
    hours_ago: float = 1,
    summary: str = "",
    requires_keyword_match: bool = False,
) -> Article:
    return Article(
        title=title,
        url=url,
        source=source,
        published=NOW - timedelta(hours=hours_ago),
        summary=summary,
        requires_keyword_match=requires_keyword_match,
    )
