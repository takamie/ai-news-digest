from __future__ import annotations

from ai_news_digest.filtering import (
    apply_keyword_filter,
    compile_keywords,
    deduplicate,
    normalize_url,
    select_candidates,
)
from conftest import make_article


def test_normalize_url_strips_tracking_fragment_and_trailing_slash():
    assert (
        normalize_url("http://www.Example.com/post/?utm_source=x&id=3&fbclid=abc#top")
        == "https://example.com/post?id=3"
    )


def test_deduplicate_by_normalized_url():
    a = make_article("First", "https://example.com/post?utm_campaign=x")
    b = make_article("Totally different title", "https://www.example.com/post/")
    assert deduplicate([a, b]) == [a]


def test_deduplicate_near_identical_titles_keeps_first():
    a = make_article("OpenAI releases GPT-6 for developers", "https://a.com/1")
    b = make_article("OpenAI Releases GPT-6 for Developers!", "https://b.com/2")
    assert deduplicate([a, b]) == [a]


def test_deduplicate_keeps_different_articles():
    a = make_article("New LLM benchmark published", "https://a.com/1")
    b = make_article("Agent framework reaches 1.0", "https://b.com/2")
    assert deduplicate([a, b]) == [a, b]


def test_keywords_use_word_boundaries():
    pattern = compile_keywords(["AI", "LLM", "agent"])
    assert pattern.search("He said hello") is None  # "ai" が said の中に誤マッチしない
    assert pattern.search("New LLM released")
    assert pattern.search("Building AI agents in production")  # 複数形OK
    assert pattern.search("Ai2 releases a model") is None


def test_keywords_japanese_substring():
    pattern = compile_keywords(["AI", "エージェント"])
    assert pattern.search("生成AIの活用事例")
    assert pattern.search("業務エージェントの設計")


def test_empty_keywords_passes_everything():
    articles = [make_article("Cooking tips", requires_keyword_match=True)]
    assert apply_keyword_filter(articles, compile_keywords([])) == articles


def test_keyword_filter_only_applies_to_flagged_sources():
    ai_feed = make_article("Cooking tips", "https://a.com/1", requires_keyword_match=False)
    general_hit = make_article("LLM news", "https://a.com/2", requires_keyword_match=True)
    general_miss = make_article("Cooking tips", "https://a.com/3", requires_keyword_match=True)
    result = apply_keyword_filter([ai_feed, general_hit, general_miss], compile_keywords(["LLM"]))
    assert result == [ai_feed, general_hit]


def test_keyword_filter_checks_summary_too():
    article = make_article("Big announcement", summary="A new agentic framework", requires_keyword_match=True)
    assert apply_keyword_filter([article], compile_keywords(["agentic"])) == [article]


def test_select_candidates_newest_first_and_capped():
    old = make_article("old", "https://a.com/1", hours_ago=10)
    new = make_article("new", "https://a.com/2", hours_ago=1)
    mid = make_article("mid", "https://a.com/3", hours_ago=5)
    assert select_candidates([old, new, mid], 2) == [new, mid]
