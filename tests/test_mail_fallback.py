"""Slack未設定のとき MAIL_TO へメールで本配信する仕様のテスト。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from ai_news_digest import main as main_mod
from ai_news_digest.config import SmtpSettings, load_settings
from conftest import NOW
from test_main import item_blocks, make_settings, sample_articles

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
SMTP = SmtpSettings("smtp.test", 587, "bot@example.com", "user", "pw", "starttls")
MAILING = ["team1@example.com", "team2@example.com"]


def mail_settings(tmp_path, **overrides):
    """Slack未設定・SMTPあり・MAIL_TOあり（1回の配信は最大2件）。"""
    base = replace(
        make_settings(tmp_path, max_items=2), slack_webhook_url=None, smtp=SMTP, mail_to=MAILING
    )
    return replace(base, **overrides)


@pytest.fixture
def env(monkeypatch):
    """収集を固定し、送信を記録する。Slack投稿・メール送信の呼び出しを捕捉する。"""
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: (sample_articles(), []))
    state = {"mails": [], "slack": []}
    monkeypatch.setattr(main_mod, "send_email", lambda smtp, msg: state["mails"].append(msg))
    monkeypatch.setattr(main_mod, "post_to_slack", lambda url, payload: state["slack"].append(payload))
    return state


def plain(msg) -> str:
    return msg.get_body(preferencelist=("plain",)).get_content()


# ---------- 配信先の切り替え ----------

def test_without_slack_sends_email_to_mail_to_and_records(tmp_path, env):
    settings = mail_settings(tmp_path)

    assert main_mod.run(settings, use_llm=False, now=NOW) == 0   # 3件中2件
    assert main_mod.run(settings, use_llm=False, now=NOW) == 0   # 残り1件
    assert main_mod.run(settings, use_llm=False, now=NOW) == 0   # 新着なし → 送らない

    assert env["slack"] == []
    assert len(env["mails"]) == 2
    first, second = env["mails"]
    assert first["To"] == "team1@example.com, team2@example.com"
    assert first["From"] == "bot@example.com"
    assert "[テスト配信]" not in first["Subject"]            # 本配信なのでテスト表示は付かない
    assert plain(first).count("https://example.com/") == 2
    assert plain(second).count("https://example.com/") == 1   # 配信済みは再送されない
    assert "Cooking" not in plain(first) + plain(second)      # キーワード絞り込みは同じ


def test_slack_takes_priority_over_mail_to(tmp_path, env):
    settings = mail_settings(tmp_path, slack_webhook_url="https://hooks.slack.test/x")

    assert main_mod.run(settings, use_llm=False, now=NOW) == 0

    assert env["mails"] == []
    assert len(env["slack"]) == 1 and len(item_blocks(env["slack"][0])) == 2


def test_to_option_overrides_mail_to_and_is_not_recorded(tmp_path, env):
    settings = mail_settings(tmp_path)

    for _ in range(2):
        assert main_mod.run(settings, recipients=["me@example.com"], use_llm=False, now=NOW) == 0

    assert [m["To"] for m in env["mails"]] == ["me@example.com", "me@example.com"]
    assert all(m["Subject"].startswith("[テスト配信] ") for m in env["mails"])
    assert plain(env["mails"][0]) == plain(env["mails"][1])   # 記録されないので同じ内容


def test_mail_delivery_without_smtp_returns_error(tmp_path, env):
    settings = mail_settings(tmp_path, smtp=None)
    assert main_mod.run(settings, use_llm=False, now=NOW) == 1
    assert env["mails"] == [] and env["slack"] == []


def test_no_destination_returns_error(tmp_path, env):
    settings = mail_settings(tmp_path, mail_to=[])   # Slackなし・宛先なし
    assert main_mod.run(settings, use_llm=False, now=NOW) == 1
    assert env["mails"] == [] and env["slack"] == []


def test_send_failure_is_not_recorded_so_next_run_retries(tmp_path, monkeypatch, env):
    settings = mail_settings(tmp_path)

    def failing_send(smtp, msg):
        raise RuntimeError("SMTP down")

    monkeypatch.setattr(main_mod, "send_email", failing_send)
    with pytest.raises(RuntimeError):
        main_mod.run(settings, use_llm=False, now=NOW)

    monkeypatch.setattr(main_mod, "send_email", lambda smtp, msg: env["mails"].append(msg))
    assert main_mod.run(settings, use_llm=False, now=NOW) == 0
    assert plain(env["mails"][0]).count("https://example.com/") == 2   # 失敗分は記録されず、再送される


def test_dry_run_prints_email_without_sending_or_recording(tmp_path, monkeypatch, capsys, env):
    settings = mail_settings(tmp_path)

    for _ in range(2):
        assert main_mod.run(settings, dry_run=True, use_llm=False, now=NOW) == 0
    out = capsys.readouterr().out

    assert env["mails"] == [] and env["slack"] == []
    assert out.count("To: team1@example.com, team2@example.com") == 2   # 記録されず、2回とも同じ内容
    assert "[テスト配信]" not in out


# ---------- 設定（MAIL_TO） ----------

def test_mail_to_is_parsed_from_env():
    env = {"MAIL_TO": "a@example.com, b@example.com;A@example.com"}
    assert load_settings(REPO_CONFIG, env=env).mail_to == ["a@example.com", "b@example.com"]


def test_mail_to_unset_or_empty_is_empty_list():
    assert load_settings(REPO_CONFIG, env={}).mail_to == []
    assert load_settings(REPO_CONFIG, env={"MAIL_TO": ""}).mail_to == []   # 未登録Secretは空文字で渡る


def test_invalid_mail_to_is_rejected():
    with pytest.raises(ValueError, match="形式が不正"):
        load_settings(REPO_CONFIG, env={"MAIL_TO": "good@example.com, not-an-email"})


# ---------- CLI ----------

@pytest.fixture
def cli(monkeypatch, tmp_path):
    monkeypatch.setattr(main_mod, "load_dotenv", lambda: None)
    for key in ("SLACK_WEBHOOK_URL", "MAIL_TO", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD",
                "MAIL_FROM", "SMTP_SECURITY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "LLM_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.db"))
    calls = {}
    monkeypatch.setattr(main_mod, "run", lambda settings, **kw: calls.update(settings=settings, **kw) or 0)
    return calls


def test_cli_nothing_configured_names_both_options(cli):
    with pytest.raises(SystemExit, match=r"SLACK_WEBHOOK_URL.*MAIL_TO"):
        main_mod.main(["--no-llm"])
    assert main_mod.main(["--no-llm", "--dry-run"]) == 0   # dry-run なら配信先不要


def test_cli_mail_to_without_smtp_explains_why(cli, monkeypatch):
    monkeypatch.setenv("MAIL_TO", "team@example.com")
    with pytest.raises(SystemExit, match=r"MAIL_TO.*SMTP_HOST"):
        main_mod.main(["--no-llm"])


def test_cli_mail_to_with_smtp_runs(cli, monkeypatch):
    monkeypatch.setenv("MAIL_TO", "team@example.com")
    monkeypatch.setenv("SMTP_HOST", "smtp.test")
    monkeypatch.setenv("MAIL_FROM", "bot@example.com")
    assert main_mod.main(["--no-llm"]) == 0
    assert cli["settings"].mail_to == ["team@example.com"]
    assert cli["recipients"] == []


def test_cli_slack_configured_does_not_need_smtp(cli, monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.test/x")
    monkeypatch.setenv("MAIL_TO", "team@example.com")   # SMTPなしでも、Slack優先なので問題ない
    assert main_mod.main(["--no-llm"]) == 0


def test_cli_invalid_settings_show_friendly_error(cli, monkeypatch):
    monkeypatch.setenv("MAIL_TO", "not-an-email")
    with pytest.raises(SystemExit, match="設定エラー"):
        main_mod.main(["--no-llm"])
    monkeypatch.setenv("MAIL_TO", "")
    monkeypatch.setenv("SMTP_HOST", "smtp.test")
    monkeypatch.setenv("MAIL_FROM", "bot@example.com")
    monkeypatch.setenv("SMTP_SECURITY", "`ssl`")   # 実際に起きた入力ミス（バッククォート付き）
    with pytest.raises(SystemExit, match="設定エラー.*SMTP_SECURITY"):
        main_mod.main(["--no-llm", "--dry-run"])
