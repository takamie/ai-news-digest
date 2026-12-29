from __future__ import annotations

import json

import pytest

from ai_news_digest import main as main_mod
from ai_news_digest.config import Settings
from ai_news_digest.models import Source
from conftest import NOW, make_article


def make_settings(tmp_path, max_items: int = 2) -> Settings:
    return Settings(
        sources=[Source("S1", "https://example.com/feed", keyword_filter=True)],
        keywords=["LLM", "agent"],
        max_items=max_items,
        lookback_hours=30,
        max_candidates=10,
        summary_max_chars=200,
        state_retention_days=30,
        timezone="Asia/Tokyo",
        model="claude-haiku-5-5",
        state_path=tmp_path / "state.db",
        slack_webhook_url="https://hooks.slack.test/x",
        materials_dir=str(tmp_path / "no-materials"),  # 実行場所に依存しないよう、存在しない場所を指す
    )


def sample_articles():
    return [
        make_article("New LLM agent framework released", "https://example.com/1", hours_ago=2, requires_keyword_match=True),
        make_article("Cooking tips for winter", "https://example.com/2", hours_ago=3, requires_keyword_match=True),
        make_article("Another LLM benchmark appears", "https://example.com/3", hours_ago=5, requires_keyword_match=True),
        make_article("Third agent story today", "https://example.com/4", hours_ago=6, requires_keyword_match=True),
    ]


def item_blocks(payload):
    return [b for b in payload["blocks"] if b["type"] == "section" and "<https://" in b["text"]["text"]]


def test_run_posts_then_remembers_what_was_sent(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, max_items=2)
    posted = []
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: (sample_articles(), []))
    monkeypatch.setattr(main_mod, "post_to_slack", lambda url, payload: posted.append(payload))

    # 1回目: キーワード不一致(Cooking)は除外され、新しい順に2件
    assert main_mod.run(settings, use_llm=False, now=NOW) == 0
    # 2回目: 未配信の残り1件のみ
    assert main_mod.run(settings, use_llm=False, now=NOW) == 0
    # 3回目: 新着なし → 投稿しない
    assert main_mod.run(settings, use_llm=False, now=NOW) == 0

    assert [len(item_blocks(p)) for p in posted] == [2, 1]
    assert "https://example.com/1" in item_blocks(posted[0])[0]["text"]["text"]
    assert "Cooking" not in json.dumps(posted, ensure_ascii=False)


def test_dry_run_prints_and_does_not_post_or_record(tmp_path, monkeypatch, capsys):
    settings = make_settings(tmp_path)
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: (sample_articles(), []))

    def must_not_post(url, payload):
        raise AssertionError("dry-run では投稿しない")

    monkeypatch.setattr(main_mod, "post_to_slack", must_not_post)

    assert main_mod.run(settings, dry_run=True, use_llm=False, now=NOW) == 0
    printed = json.loads(capsys.readouterr().out)
    assert len(item_blocks(printed)) == 2

    # 記録されていないので、再実行しても同じ内容が出る
    monkeypatch.setattr(main_mod, "post_to_slack", lambda url, payload: None)
    assert main_mod.run(settings, dry_run=True, use_llm=False, now=NOW) == 0
    assert len(item_blocks(json.loads(capsys.readouterr().out))) == 2


def test_llm_failure_falls_back_to_original_titles(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    posted = []
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: (sample_articles(), []))
    monkeypatch.setattr(main_mod, "post_to_slack", lambda url, payload: posted.append(payload))

    def broken_summarize(*a, **k):
        raise RuntimeError("API down")

    monkeypatch.setattr(main_mod, "summarize", broken_summarize)

    assert main_mod.run(settings, use_llm=True, now=NOW) == 0
    assert len(posted) == 1
    assert len(item_blocks(posted[0])) == 2
    assert "要約の生成に失敗" in json.dumps(posted[0], ensure_ascii=False)


def test_all_sources_failing_returns_error(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: ([], ["S1"]))
    assert main_mod.run(settings, use_llm=False, now=NOW) == 1


def test_main_requires_webhook_unless_dry_run(tmp_path, monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    monkeypatch.setattr(main_mod, "load_dotenv", lambda: None)
    with pytest.raises(SystemExit):
        main_mod.main(["--config", str(__import__("pathlib").Path(__file__).resolve().parents[1] / "config" / "config.yaml")])
