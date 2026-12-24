from __future__ import annotations

from pathlib import Path

import pytest

from ai_news_digest.config import load_settings

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config" / "config.yaml"


def test_bundled_config_is_valid():
    settings = load_settings(REPO_CONFIG, env={})
    assert settings.max_items == 10
    assert len(settings.sources) >= 1
    assert all(s.url.startswith("https://") for s in settings.sources)
    assert settings.slack_webhook_url is None


def test_env_overrides(tmp_path):
    env = {
        "SLACK_WEBHOOK_URL": "https://hooks.slack.test/x",
        "ANTHROPIC_MODEL": "claude-sonnet-5-5",
        "STATE_PATH": str(tmp_path / "s.db"),
    }
    settings = load_settings(REPO_CONFIG, env=env)
    assert settings.slack_webhook_url == "https://hooks.slack.test/x"
    assert settings.model == "claude-sonnet-5-5"
    assert settings.state_path == tmp_path / "s.db"


def test_rejects_empty_sources(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("sources: []\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(path, env={})


def test_rejects_out_of_range_max_items(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "max_items: 100\nsources:\n  - name: a\n    url: https://a.test/feed\n", encoding="utf-8"
    )
    with pytest.raises(ValueError):
        load_settings(path, env={})
