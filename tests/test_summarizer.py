from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_news_digest.summarizer import build_digest, fallback_digest, format_candidates, summarize
from conftest import make_article


def candidates():
    return [
        make_article("Alpha", "https://a.com/1", summary="alpha summary"),
        make_article("Beta", "https://a.com/2"),
        make_article("Gamma", "https://a.com/3"),
    ]


def test_build_digest_maps_ids_to_original_articles():
    raw = {
        "overview": " 今日の概況 ",
        "items": [
            {"id": 2, "title_ja": "ベータ", "summary_ja": "要約B"},
            {"id": 1, "title_ja": "アルファ", "summary_ja": "要約A"},
        ],
    }
    digest = build_digest(raw, candidates(), max_items=10)

    assert digest.overview == "今日の概況"
    assert [i.article.url for i in digest.items] == ["https://a.com/2", "https://a.com/1"]
    assert digest.items[0].title_ja == "ベータ"


def test_build_digest_ignores_invalid_and_duplicate_ids():
    raw = {
        "overview": "",
        "items": [
            {"id": 0, "title_ja": "x", "summary_ja": "x"},
            {"id": 99, "title_ja": "x", "summary_ja": "x"},
            {"id": "1", "title_ja": "x", "summary_ja": "x"},
            {"id": True, "title_ja": "x", "summary_ja": "x"},
            {"id": 3, "title_ja": "ガンマ", "summary_ja": "要約"},
            {"id": 3, "title_ja": "ガンマ2", "summary_ja": "要約2"},
        ],
    }
    digest = build_digest(raw, candidates(), max_items=10)
    assert [i.article.title for i in digest.items] == ["Gamma"]
    assert digest.items[0].title_ja == "ガンマ"


def test_build_digest_caps_at_max_items_and_falls_back_to_original_title():
    raw = {"overview": "", "items": [{"id": i, "summary_ja": "s"} for i in (1, 2, 3)]}
    digest = build_digest(raw, candidates(), max_items=2)
    assert [i.title_ja for i in digest.items] == ["Alpha", "Beta"]


def test_fallback_digest_uses_original_titles():
    digest = fallback_digest(candidates(), max_items=2, overview="note")
    assert digest.overview == "note"
    assert [i.title_ja for i in digest.items] == ["Alpha", "Beta"]
    assert digest.items[0].summary_ja == "alpha summary"


def test_format_candidates_numbers_from_one():
    text = format_candidates(candidates())
    assert text.startswith("[1] Alpha")
    assert "[3] Gamma" in text
    assert "(概要なし)" in text


class FakeClient:
    def __init__(self, content):
        self.calls = []
        self._content = content
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content=self._content)


def test_summarize_forces_tool_use_and_parses_result():
    block = SimpleNamespace(
        type="tool_use",
        name="submit_digest",
        input={"overview": "概況", "items": [{"id": 1, "title_ja": "アルファ", "summary_ja": "要約"}]},
    )
    client = FakeClient([block])

    digest = summarize(candidates(), max_items=5, model="claude-haiku-5-5", client=client)

    assert [i.title_ja for i in digest.items] == ["アルファ"]
    call = client.calls[0]
    assert call["model"] == "claude-haiku-5-5"
    assert call["tool_choice"] == {"type": "tool", "name": "submit_digest"}
    assert "最大5件" in call["messages"][0]["content"]


def test_summarize_raises_when_no_tool_result():
    client = FakeClient([SimpleNamespace(type="text", text="sorry")])
    with pytest.raises(RuntimeError):
        summarize(candidates(), max_items=5, model="m", client=client)
