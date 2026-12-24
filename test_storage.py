from __future__ import annotations

from datetime import timedelta

from ai_news_digest.storage import SeenStore
from conftest import NOW, make_article


def test_sent_articles_are_filtered_out_next_time(tmp_path):
    a = make_article("A", "https://example.com/a")
    b = make_article("B", "https://example.com/b")
    with SeenStore(tmp_path / "state.db") as store:
        store.mark_sent([a], NOW)
        assert store.filter_unseen([a, b]) == [b]


def test_url_variants_are_treated_as_same_article(tmp_path):
    original = make_article("A", "https://example.com/a")
    variant = make_article("A", "http://www.example.com/a/?utm_source=x")
    with SeenStore(tmp_path / "state.db") as store:
        store.mark_sent([original], NOW)
        assert store.filter_unseen([variant]) == []


def test_state_persists_across_instances(tmp_path):
    a = make_article("A", "https://example.com/a")
    path = tmp_path / "nested" / "state.db"
    with SeenStore(path) as store:
        store.mark_sent([a], NOW)
    with SeenStore(path) as store:
        assert store.filter_unseen([a]) == []


def test_purge_removes_only_old_records(tmp_path):
    old = make_article("Old", "https://example.com/old")
    recent = make_article("Recent", "https://example.com/recent")
    with SeenStore(tmp_path / "state.db") as store:
        store.mark_sent([old], NOW - timedelta(days=40))
        store.mark_sent([recent], NOW - timedelta(days=1))
        assert store.purge(30, NOW) == 1
        assert store.filter_unseen([old, recent]) == [old]
