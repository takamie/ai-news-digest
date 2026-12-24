from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from ai_news_digest import email_notifier
from ai_news_digest.config import SmtpSettings, load_settings
from ai_news_digest.models import Digest, DigestItem
from conftest import make_article

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
NOW_LOCAL = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


# ---------- parse_recipients ----------

def test_parse_recipients_accepts_various_separators_and_dedups():
    raw = ["a@example.com, B@Example.com;c@example.com", "a@example.com", "  d@example.com "]
    assert email_notifier.parse_recipients(raw) == [
        "a@example.com",
        "B@Example.com",
        "c@example.com",
        "d@example.com",
    ]


def test_parse_recipients_empty_inputs():
    assert email_notifier.parse_recipients(None) == []
    assert email_notifier.parse_recipients("") == []
    assert email_notifier.parse_recipients(["  "]) == []


@pytest.mark.parametrize(
    "bad", ["not-an-email", "a@b", "a@@b.com", "x@y.com\nBcc: evil@z.com", '"a"@b.com', "a@b.com>"]
)
def test_parse_recipients_rejects_invalid(bad):
    # 改行入りは空白区切りとして分割され、片方が不正トークンとして残る
    with pytest.raises(ValueError):
        email_notifier.parse_recipients(bad)


# ---------- build_email ----------

def digest() -> Digest:
    return Digest(
        overview="概況 <b>です</b>",
        items=[
            DigestItem(
                article=make_article("T1", "https://example.com/1?a=1&b=2", source="Src & Co"),
                title_ja="タイトル <1>",
                summary_ja="要約 & more",
            ),
            DigestItem(
                article=make_article("T2", "javascript:alert(1)", source="Bad"),
                title_ja="危険なURL",
                summary_ja="",
            ),
        ],
    )


def test_build_email_headers_and_plain_text():
    msg = email_notifier.build_email(
        digest(),
        NOW_LOCAL,
        sender="bot@example.com",
        recipients=["a@example.com", "b@example.com"],
        subject_prefix="[テスト配信] ",
    )
    assert msg["Subject"] == "[テスト配信] AI・LLM・エージェント ニュース (2026-12-08)"
    assert msg["From"] == "bot@example.com"
    assert msg["To"] == "a@example.com, b@example.com"

    plain = msg.get_body(preferencelist=("plain",)).get_content()
    assert "1. タイトル <1>" in plain
    assert "https://example.com/1?a=1&b=2" in plain
    assert "要約 & more" in plain
    assert "AIが生成" in plain


def test_build_email_html_is_escaped_and_links_only_http():
    msg = email_notifier.build_email(
        digest(), NOW_LOCAL, sender="bot@example.com", recipients=["a@example.com"]
    )
    html = msg.get_body(preferencelist=("html",)).get_content()
    assert "&lt;b&gt;です&lt;/b&gt;" in html          # 概況のタグは無効化
    assert "タイトル &lt;1&gt;" in html
    assert "Src &amp; Co" in html
    assert 'href="https://example.com/1?a=1&amp;b=2"' in html
    assert "javascript:" not in html                    # http(s)以外はリンクにしない
    assert "危険なURL" in html


# ---------- send_email ----------

class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.context = host, port, context
        self.calls: list[tuple] = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.calls.append(("starttls",))

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, msg):
        self.calls.append(("send", msg["To"]))


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(email_notifier.smtplib, "SMTP", type("S", (FakeSMTP,), {"kind": "plain"}))
    monkeypatch.setattr(email_notifier.smtplib, "SMTP_SSL", type("S", (FakeSMTP,), {"kind": "ssl"}))
    return FakeSMTP


def _msg():
    return email_notifier.build_email(
        digest(), NOW_LOCAL, sender="bot@example.com", recipients=["a@example.com"]
    )


def test_send_email_starttls_login_send(fake_smtp):
    smtp = SmtpSettings("smtp.test", 587, "bot@example.com", "user", "pw", "starttls")
    email_notifier.send_email(smtp, _msg())
    inst = fake_smtp.instances[0]
    assert type(inst).kind == "plain"
    assert (inst.host, inst.port) == ("smtp.test", 587)
    assert inst.calls == [("starttls",), ("login", "user", "pw"), ("send", "a@example.com")]


def test_send_email_ssl_uses_smtp_ssl_without_starttls(fake_smtp):
    smtp = SmtpSettings("smtp.test", 465, "bot@example.com", "user", "pw", "ssl")
    email_notifier.send_email(smtp, _msg())
    inst = fake_smtp.instances[0]
    assert type(inst).kind == "ssl"
    assert ("starttls",) not in inst.calls


def test_send_email_none_security_and_no_login(fake_smtp):
    smtp = SmtpSettings("localhost", 1025, "bot@example.com", None, None, "none")
    email_notifier.send_email(smtp, _msg())
    assert fake_smtp.instances[0].calls == [("send", "a@example.com")]


# ---------- 設定（環境変数） ----------

def test_smtp_disabled_when_host_unset():
    assert load_settings(REPO_CONFIG, env={}).smtp is None
    assert load_settings(REPO_CONFIG, env={"SMTP_HOST": "  "}).smtp is None


def test_smtp_defaults_to_starttls_587_and_sender_falls_back_to_user():
    env = {"SMTP_HOST": "smtp.test", "SMTP_USER": "me@example.com", "SMTP_PASSWORD": "pw"}
    smtp = load_settings(REPO_CONFIG, env=env).smtp
    assert (smtp.host, smtp.port, smtp.security) == ("smtp.test", 587, "starttls")
    assert smtp.sender == "me@example.com"
    assert (smtp.username, smtp.password) == ("me@example.com", "pw")


def test_smtp_port_465_implies_ssl_and_security_sets_default_port():
    env = {"SMTP_HOST": "h", "MAIL_FROM": "f@example.com", "SMTP_PORT": "465"}
    assert load_settings(REPO_CONFIG, env=env).smtp.security == "ssl"
    env = {"SMTP_HOST": "h", "MAIL_FROM": "f@example.com", "SMTP_SECURITY": "ssl"}
    assert load_settings(REPO_CONFIG, env=env).smtp.port == 465
    env = {"SMTP_HOST": "h", "MAIL_FROM": "f@example.com", "SMTP_SECURITY": "none"}
    assert load_settings(REPO_CONFIG, env=env).smtp.port == 25


def test_smtp_empty_port_string_is_treated_as_unset():
    # GitHub Actions では未登録Secretが空文字で渡る
    env = {"SMTP_HOST": "h", "MAIL_FROM": "f@example.com", "SMTP_PORT": "", "SMTP_SECURITY": ""}
    smtp = load_settings(REPO_CONFIG, env=env).smtp
    assert (smtp.port, smtp.security) == (587, "starttls")


def test_smtp_requires_sender_and_valid_security():
    with pytest.raises(ValueError):
        load_settings(REPO_CONFIG, env={"SMTP_HOST": "h"})
    with pytest.raises(ValueError):
        load_settings(
            REPO_CONFIG, env={"SMTP_HOST": "h", "MAIL_FROM": "f@example.com", "SMTP_SECURITY": "tls13"}
        )
