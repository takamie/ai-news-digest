from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ai_news_digest import collector
from ai_news_digest.models import Source

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>t</title>
<item>
  <title>New LLM agent framework</title>
  <link>https://example.com/1</link>
  <pubDate>Mon, 30 Nov 2026 00:00:00 GMT</pubDate>
  <description>&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;</description>
</item>
<item>
  <title>Old post</title>
  <link>https://example.com/2</link>
  <pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate>
</item>
<item>
  <title>No date</title>
  <link>https://example.com/3</link>
</item>
</channel></rss>"""

CUTOFF = datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)


class FakeResponse:
    def __init__(self, content: bytes):
        self.content = content

    def raise_for_status(self) -> None:
        pass


def test_clean_text_strips_tags_and_truncates():
    assert collector.clean_text("<p>Hello  <b>world</b> &amp; all</p>", 100) == "Hello world & all"
    assert collector.clean_text("abcdef", 3) == "abc"
    assert collector.clean_text(None, 10) == ""


def test_fetch_source_filters_old_and_undated(monkeypatch):
    monkeypatch.setattr(collector.requests, "get", lambda *a, **k: FakeResponse(RSS))
    source = Source("Feed", "https://example.com/feed", keyword_filter=True)

    articles = collector.fetch_source(source, CUTOFF, summary_chars=200)

    assert len(articles) == 1
    a = articles[0]
    assert a.title == "New LLM agent framework"
    assert a.url == "https://example.com/1"
    assert a.source == "Feed"
    assert a.summary == "Hello & welcome"
    assert a.requires_keyword_match is True
    assert a.published == datetime(2026, 11, 30, tzinfo=timezone.utc)


def test_collect_all_isolates_failures_and_keeps_order(monkeypatch):
    def fake_get(url, **kwargs):
        if "bad" in url:
            raise RuntimeError("boom")
        return FakeResponse(RSS)

    monkeypatch.setattr(collector.requests, "get", fake_get)
    sources = [
        Source("Good1", "https://example.com/good1"),
        Source("Bad", "https://example.com/bad"),
        Source("Good2", "https://example.com/good2"),
    ]

    articles, failed = collector.collect_all(sources, CUTOFF, summary_chars=200)

    assert failed == ["Bad"]
    assert [a.source for a in articles] == ["Good1", "Good2"]  # ソース定義順を保つ
