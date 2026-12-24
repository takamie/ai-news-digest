from __future__ import annotations

from datetime import datetime, timezone

import pytest
import requests

from ai_news_digest import slack_notifier
from ai_news_digest.models import Digest, DigestItem
from conftest import make_article

JST_NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)


def digest(n: int = 2, overview: str = "概況です") -> Digest:
    items = [
        DigestItem(
            article=make_article(f"Title {i}", f"https://example.com/{i}", source="Src"),
            title_ja=f"タイトル{i}",
            summary_ja=f"要約{i}",
        )
        for i in range(1, n + 1)
    ]
    return Digest(overview=overview, items=items)


def test_build_message_structure():
    payload = slack_notifier.build_message(digest(2), JST_NOW)

    blocks = payload["blocks"]
    assert blocks[0]["type"] == "header"
    assert "2026-11-30" in blocks[0]["text"]["text"]
    assert blocks[1]["text"]["text"] == "概況です"
    assert blocks[2]["type"] == "divider"
    assert blocks[-1]["type"] == "context"
    items = [b for b in blocks if b["type"] == "section" and "<https://" in b["text"]["text"]]
    assert len(items) == 2
    assert "<https://example.com/1|タイトル1>" in items[0]["text"]["text"]
    assert "要約1" in items[0]["text"]["text"]
    assert "2件" in payload["text"]
    assert payload["unfurl_links"] is False


def test_build_message_without_overview_skips_that_block():
    payload = slack_notifier.build_message(digest(1, overview=""), JST_NOW)
    assert [b["type"] for b in payload["blocks"]] == ["header", "divider", "section", "context"]


def test_build_message_escapes_special_characters():
    d = Digest(
        overview="",
        items=[
            DigestItem(
                article=make_article("t", "https://example.com/a|b>c", source="A&B"),
                title_ja="<script> & more",
                summary_ja="1 < 2 > 0",
            )
        ],
    )
    text = slack_notifier.build_message(d, JST_NOW)["blocks"][2]["text"]["text"]
    assert "&lt;script&gt; &amp; more" in text
    assert "1 &lt; 2 &gt; 0" in text
    assert "https://example.com/a%7Cb%3Ec" in text
    assert "_A&amp;B_" in text


class FakeResp:
    def __init__(self, status: int, headers: dict | None = None):
        self.status_code = status
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(slack_notifier.time, "sleep", lambda s: None)


def test_post_retries_on_5xx_then_succeeds(monkeypatch):
    responses = iter([FakeResp(500), FakeResp(429, {"Retry-After": "1"}), FakeResp(200)])
    calls = []

    def fake_post(url, json, timeout):
        calls.append(url)
        return next(responses)

    monkeypatch.setattr(slack_notifier.requests, "post", fake_post)
    slack_notifier.post_to_slack("https://hooks.slack.test/x", {"text": "hi"})
    assert len(calls) == 3


def test_post_does_not_retry_on_4xx(monkeypatch):
    calls = []

    def fake_post(url, json, timeout):
        calls.append(1)
        return FakeResp(400)

    monkeypatch.setattr(slack_notifier.requests, "post", fake_post)
    with pytest.raises(requests.HTTPError):
        slack_notifier.post_to_slack("https://hooks.slack.test/x", {"text": "hi"})
    assert len(calls) == 1


def test_post_gives_up_after_retries_on_5xx(monkeypatch):
    monkeypatch.setattr(slack_notifier.requests, "post", lambda *a, **k: FakeResp(503))
    with pytest.raises(requests.HTTPError):
        slack_notifier.post_to_slack("https://hooks.slack.test/x", {"text": "hi"}, retries=2)
