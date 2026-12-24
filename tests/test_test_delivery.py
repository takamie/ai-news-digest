"""--to（テスト配信）・--ignore-seen・CLI引数まわりのテスト。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from ai_news_digest import main as main_mod
from ai_news_digest.config import SmtpSettings
from ai_news_digest.storage import SeenStore
from conftest import NOW
from test_main import item_blocks, make_settings, sample_articles

SMTP = SmtpSettings("smtp.test", 587, "bot@example.com", "user", "pw", "starttls")


@pytest.fixture
def articles(monkeypatch):
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: (sample_articles(), []))


@pytest.fixture
def no_slack(monkeypatch):
    def boom(url, payload):
        raise AssertionError("テスト配信ではSlackに投稿しない")

    monkeypatch.setattr(main_mod, "post_to_slack", boom)


def test_test_delivery_sends_email_only_and_does_not_record(tmp_path, monkeypatch, articles, no_slack):
    settings = replace(make_settings(tmp_path, max_items=2), smtp=SMTP)
    sent = []
    monkeypatch.setattr(main_mod, "send_email", lambda smtp, msg: sent.append(msg))

    for _ in range(2):  # 2回送っても同じ内容（配信済みに記録されない）
        assert main_mod.run(settings, recipients=["a@example.com", "b@example.com"], use_llm=False, now=NOW) == 0

    assert len(sent) == 2
    msg = sent[0]
    assert msg["To"] == "a@example.com, b@example.com"
    assert msg["From"] == "bot@example.com"
    assert msg["Subject"].startswith("[テスト配信] ")
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    assert "https://example.com/1" in plain
    assert "Cooking" not in plain  # キーワード絞り込みは本番と同じ
    assert plain == sent[1].get_body(preferencelist=("plain",)).get_content()

    with SeenStore(settings.state_path) as store:
        assert len(store.filter_unseen(sample_articles())) == 4  # 何も記録されていない


def test_test_delivery_without_smtp_fails(tmp_path, articles, no_slack):
    settings = make_settings(tmp_path)  # smtp=None
    assert main_mod.run(settings, recipients=["a@example.com"], use_llm=False, now=NOW) == 1


def test_test_delivery_dry_run_prints_email_and_sends_nothing(tmp_path, monkeypatch, capsys, articles, no_slack):
    settings = replace(make_settings(tmp_path), smtp=SMTP)

    def must_not_send(smtp, msg):
        raise AssertionError("dry-run では送信しない")

    monkeypatch.setattr(main_mod, "send_email", must_not_send)
    assert main_mod.run(settings, recipients=["a@example.com"], dry_run=True, use_llm=False, now=NOW) == 0
    out = capsys.readouterr().out
    assert "To: a@example.com" in out
    assert "[テスト配信]" in out
    assert "https://example.com/1" in out


def test_ignore_seen_includes_previously_sent_articles(tmp_path, monkeypatch, articles):
    settings = make_settings(tmp_path, max_items=4)
    posted = []
    monkeypatch.setattr(main_mod, "post_to_slack", lambda url, payload: posted.append(payload))

    assert main_mod.run(settings, use_llm=False, now=NOW) == 0          # 本番配信（記録される）
    assert main_mod.run(settings, use_llm=False, now=NOW) == 0          # 新着なし → 投稿されない
    assert len(posted) == 1
    assert main_mod.run(settings, use_llm=False, ignore_seen=True, now=NOW) == 0  # 配信済みも対象
    assert len(posted) == 2
    assert len(item_blocks(posted[1])) == len(item_blocks(posted[0]))


# ---------- CLI ----------

@pytest.fixture
def cli(monkeypatch, tmp_path):
    """main() を、収集・送信を差し替えた状態で呼べるようにする。"""
    monkeypatch.setattr(main_mod, "load_dotenv", lambda: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.db"))
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "MAIL_FROM", "SMTP_SECURITY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: (sample_articles(), []))
    calls = {}
    monkeypatch.setattr(
        main_mod, "run", lambda settings, **kw: calls.update(settings=settings, **kw) or 0
    )
    return calls


def test_cli_to_parses_multiple_and_requires_smtp(cli, monkeypatch):
    with pytest.raises(SystemExit, match="SMTP_HOST"):
        main_mod.main(["--to", "a@example.com"])

    monkeypatch.setenv("SMTP_HOST", "smtp.test")
    monkeypatch.setenv("MAIL_FROM", "bot@example.com")
    assert main_mod.main(["--to", "a@example.com,b@example.com", "--to", "c@example.com", "--no-llm"]) == 0
    assert cli["recipients"] == ["a@example.com", "b@example.com", "c@example.com"]
    assert cli["use_llm"] is False


def test_cli_to_does_not_require_slack_webhook(cli, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.test")
    monkeypatch.setenv("MAIL_FROM", "bot@example.com")
    assert main_mod.main(["--to", "a@example.com"]) == 0  # SLACK_WEBHOOK_URL なしでも通る


def test_cli_rejects_invalid_address(cli):
    with pytest.raises(SystemExit, match="形式が不正"):
        main_mod.main(["--to", "not-an-email", "--dry-run"])


def test_cli_without_to_still_requires_slack_webhook(cli, monkeypatch):
    with pytest.raises(SystemExit, match="SLACK_WEBHOOK_URL"):
        main_mod.main([])
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.test/x")
    assert main_mod.main([]) == 0
    assert cli["recipients"] == []


def test_cli_lookback_hours_overrides_and_validates(cli):
    assert main_mod.main(["--dry-run", "--lookback-hours", "72", "--ignore-seen"]) == 0
    assert cli["settings"].lookback_hours == 72
    assert cli["ignore_seen"] is True
    with pytest.raises(SystemExit):
        main_mod.main(["--dry-run", "--lookback-hours", "0"])
