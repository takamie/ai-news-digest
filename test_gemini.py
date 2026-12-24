from __future__ import annotations

from pathlib import Path

import pytest

from ai_news_digest import gemini_summarizer as gs
from ai_news_digest import main as main_mod
from ai_news_digest.config import load_settings
from conftest import make_article

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config" / "config.yaml"


def candidates():
    return [
        make_article("Alpha", "https://a.com/1", summary="alpha summary"),
        make_article("Beta", "https://a.com/2"),
    ]


def gemini_reply(text: str, *, thought: str | None = None) -> dict:
    parts = []
    if thought:
        parts.append({"text": thought, "thought": True})
    parts.append({"text": text})
    return {"candidates": [{"content": {"role": "model", "parts": parts}}]}


GOOD_JSON = '{"overview": "概況", "items": [{"id": 2, "title_ja": "ベータ", "summary_ja": "要約B"}]}'


class FakeResp:
    def __init__(self, status: int = 200, payload: dict | None = None, text: str = ""):
        self.status_code = status
        self._payload = payload
        self.text = text or str(payload)

    def json(self):
        return self._payload


@pytest.fixture
def posts(monkeypatch):
    """requests.post を差し替え、呼び出しを記録する。replies に応答を順に積む。"""
    calls: list[dict] = []
    replies: list[FakeResp] = []

    def fake_post(url, headers, json, timeout):
        calls.append({"url": url, "headers": headers, "body": json})
        return replies.pop(0)

    monkeypatch.setattr(gs.requests, "post", fake_post)
    monkeypatch.setattr(gs.time, "sleep", lambda s: None)
    return SimpleCalls(calls, replies)


class SimpleCalls:
    def __init__(self, calls, replies):
        self.calls, self.replies = calls, replies


# ---------- summarize_gemini ----------

def test_request_shape_and_result_mapping(posts):
    posts.replies.append(FakeResp(200, gemini_reply(GOOD_JSON)))

    digest = gs.summarize_gemini(candidates(), 5, "gemini-3.5-flash-lite", "KEY123")

    call = posts.calls[0]
    assert call["url"].endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert "KEY123" not in call["url"]                      # キーはURLに載せない
    assert call["headers"]["x-goog-api-key"] == "KEY123"
    body = call["body"]
    assert "submit_digest" not in body["systemInstruction"]["parts"][0]["text"]
    user_text = body["contents"][0]["parts"][0]["text"]
    assert "最大5件" in user_text and "[1] Alpha" in user_text
    cfg = body["generationConfig"]
    assert cfg["responseMimeType"] == "application/json"
    assert cfg["responseSchema"]["type"] == "OBJECT"

    # URLは元記事のものが使われる（idで紐づけ）
    assert [i.article.url for i in digest.items] == ["https://a.com/2"]
    assert digest.items[0].title_ja == "ベータ"
    assert digest.overview == "概況"


def test_code_fence_and_thought_parts_are_handled(posts):
    posts.replies.append(FakeResp(200, gemini_reply(f"```json\n{GOOD_JSON}\n```", thought="考え中…")))
    digest = gs.summarize_gemini(candidates(), 5, "m", "k")
    assert [i.title_ja for i in digest.items] == ["ベータ"]


def test_400_retries_once_without_schema(posts):
    posts.replies += [FakeResp(400, text="schema not supported"), FakeResp(200, gemini_reply(GOOD_JSON))]
    digest = gs.summarize_gemini(candidates(), 5, "m", "k")
    assert len(posts.calls) == 2
    assert "responseSchema" in posts.calls[0]["body"]["generationConfig"]
    assert "responseSchema" not in posts.calls[1]["body"]["generationConfig"]
    assert len(digest.items) == 1


def test_429_is_retried_then_succeeds(posts):
    posts.replies += [FakeResp(429, text="slow down"), FakeResp(200, gemini_reply(GOOD_JSON))]
    assert len(gs.summarize_gemini(candidates(), 5, "m", "k").items) == 1
    assert len(posts.calls) == 2


def test_error_status_raises_with_body_but_never_the_key(posts):
    posts.replies.append(FakeResp(403, text="API key not valid"))
    with pytest.raises(RuntimeError) as exc:
        gs.summarize_gemini(candidates(), 5, "m", "SECRETKEY")
    assert "403" in str(exc.value) and "API key not valid" in str(exc.value)
    assert "SECRETKEY" not in str(exc.value)
    assert len(posts.calls) == 1  # 403 はリトライしない


def test_no_candidates_raises(posts):
    posts.replies.append(FakeResp(200, {"promptFeedback": {"blockReason": "SAFETY"}}))
    with pytest.raises(RuntimeError, match="候補がありません"):
        gs.summarize_gemini(candidates(), 5, "m", "k")


def test_non_object_json_raises(posts):
    posts.replies.append(FakeResp(200, gemini_reply("[1, 2, 3]")))
    with pytest.raises(RuntimeError):
        gs.summarize_gemini(candidates(), 5, "m", "k")


# ---------- 設定: プロバイダの判定 ----------

def test_provider_auto_resolution():
    assert load_settings(REPO_CONFIG, env={}).llm_provider == "anthropic"
    assert load_settings(REPO_CONFIG, env={"GEMINI_API_KEY": "AIza-x"}).llm_provider == "gemini"
    both = {"ANTHROPIC_API_KEY": "sk-ant-x", "GEMINI_API_KEY": "AIza-x"}
    assert load_settings(REPO_CONFIG, env=both).llm_provider == "anthropic"   # 両方あれば Claude
    assert load_settings(REPO_CONFIG, env={**both, "LLM_PROVIDER": "gemini"}).llm_provider == "gemini"


def test_gemini_settings_and_validation():
    s = load_settings(REPO_CONFIG, env={"GEMINI_API_KEY": "AIza-x", "GEMINI_MODEL": "gemini-3.6-flash"})
    assert (s.gemini_api_key, s.gemini_model) == ("AIza-x", "gemini-3.6-flash")
    assert load_settings(REPO_CONFIG, env={}).gemini_model == "gemini-3.5-flash-lite"
    with pytest.raises(ValueError):
        load_settings(REPO_CONFIG, env={"LLM_PROVIDER": "gpt"})


def test_unset_secret_as_empty_string_counts_as_unset():
    # GitHub Actions では未登録Secretが空文字で渡る
    env = {"ANTHROPIC_API_KEY": "", "GEMINI_API_KEY": "AIza-x", "LLM_PROVIDER": ""}
    assert load_settings(REPO_CONFIG, env=env).llm_provider == "gemini"


# ---------- CLI ----------

@pytest.fixture
def cli(monkeypatch, tmp_path):
    monkeypatch.setattr(main_mod, "load_dotenv", lambda: None)
    for key in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "LLM_PROVIDER", "GEMINI_MODEL", "SLACK_WEBHOOK_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.db"))
    calls = {}
    monkeypatch.setattr(main_mod, "run", lambda settings, **kw: calls.update(settings=settings, **kw) or 0)
    return calls


def test_cli_detects_gemini_key_registered_under_anthropic_name(cli, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "AIzaSyDummyKey")
    with pytest.raises(SystemExit, match="GEMINI_API_KEY"):
        main_mod.main(["--dry-run"])


def test_cli_without_any_key_mentions_both(cli):
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY.*GEMINI_API_KEY"):
        main_mod.main(["--dry-run"])
    assert main_mod.main(["--dry-run", "--no-llm"]) == 0  # --no-llm ならキー不要


def test_cli_uses_gemini_when_only_gemini_key_is_set(cli, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyDummyKey")
    assert main_mod.main(["--dry-run"]) == 0
    assert cli["settings"].llm_provider == "gemini"


def test_cli_forced_gemini_requires_gemini_key(cli, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-dummy")
    with pytest.raises(SystemExit, match="GEMINI_API_KEY"):
        main_mod.main(["--dry-run"])


# ---------- パイプライン（main.run）での切り替え ----------

def test_run_dispatches_to_gemini(tmp_path, monkeypatch):
    from dataclasses import replace

    from conftest import NOW
    from test_main import make_settings, sample_articles

    settings = replace(make_settings(tmp_path, max_items=2), llm_provider="gemini",
                       gemini_model="gemini-x", gemini_api_key="AIza-k")
    seen = {}
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: (sample_articles(), []))
    monkeypatch.setattr(main_mod, "post_to_slack", lambda url, payload: seen.setdefault("posted", payload))

    def fake_gemini(cands, max_items, model, api_key):
        seen["args"] = (len(cands), max_items, model, api_key)
        return gs.build_digest(
            {"overview": "G概況", "items": [{"id": 1, "title_ja": "日本語タイトル", "summary_ja": "要約"}]},
            cands, max_items,
        )

    monkeypatch.setattr(main_mod, "summarize_gemini", fake_gemini)
    monkeypatch.setattr(main_mod, "summarize", lambda *a, **k: pytest.fail("Claudeは呼ばない"))

    assert main_mod.run(settings, use_llm=True, now=NOW) == 0
    assert seen["args"] == (3, 2, "gemini-x", "AIza-k")   # キーワード不一致の1件は候補から除外済み
    assert "日本語タイトル" in str(seen["posted"])
