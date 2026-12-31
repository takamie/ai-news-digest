from __future__ import annotations

import unicodedata
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

import yaml

from .models import Source
from .recipients import parse_recipients

DEFAULT_CONFIG_PATH = "config/config.yaml"
DEFAULT_STATE_PATH = "data/state.db"


_VALID_SECURITY = ("starttls", "ssl", "none")


@dataclass(frozen=True)
class SmtpSettings:
    """テスト配信用のSMTP設定。"""

    host: str
    port: int
    sender: str
    username: str | None = None
    password: str | None = None
    security: str = "starttls"  # starttls / ssl / none


@dataclass(frozen=True)
class ImapSettings:
    """承認メールへの返信を読むための受信設定（SMTPと同じアカウントを使う）。"""

    host: str
    port: int
    username: str
    password: str


@dataclass(frozen=True)
class Settings:
    sources: list[Source]
    keywords: list[str]
    max_items: int
    lookback_hours: int
    max_candidates: int
    summary_max_chars: int
    state_retention_days: int
    timezone: str
    model: str
    state_path: Path
    slack_webhook_url: str | None
    smtp: SmtpSettings | None = None
    llm_provider: str = "anthropic"  # anthropic / gemini（load_settings で auto を解決済み）
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: str | None = None
    # Slack未設定のときの本配信先（環境変数 MAIL_TO。カンマ区切りで複数可）
    mail_to: list[str] = field(default_factory=list)
    # 講義連動: このフォルダの講義資料のスライド見出しを、講義トピックとして使う
    materials_dir: str = "materials"
    # 配信前の承認（APPROVER_EMAIL 未設定なら無効で、従来どおり即時に配信する）
    approvers: list[str] = field(default_factory=list)
    approval_prepare_hour: int = 8
    approval_timeout_hours: int = 6
    approval_require_auth: bool = True
    imap: ImapSettings | None = None
    # 配信しない記事（config.yaml の blocklist）
    block_keywords: list[str] = field(default_factory=list)
    block_domains: list[str] = field(default_factory=list)
    block_sources: list[str] = field(default_factory=list)


def _infer_imap_host(smtp_host: str) -> str | None:
    host = smtp_host.strip().lower()
    if host == "smtp.office365.com":
        return "outlook.office365.com"
    if host.startswith("smtp."):
        return "imap." + host[len("smtp."):]
    return None


def _str_list(value: object) -> list[str]:
    return [str(v).strip() for v in (value or []) if str(v).strip()]  # type: ignore[union-attr]


def _clean_password(raw: str | None) -> str | None:
    """パスワードから、空白・改行（全角含む）をすべて取り除く。

    Gmailのアプリパスワードは「abcd efgh ijkl mnop」と空白区切りで表示されるが、空白なしの16文字が正しい。
    コピー時に混入した改行や空白があると、IMAPが「Failed to parse your command」で失敗する。
    """
    if not raw:
        return None
    cleaned = "".join(unicodedata.normalize("NFKC", raw).split())
    return cleaned or None


def _load_imap(env: Mapping[str, str], smtp: SmtpSettings | None) -> ImapSettings | None:
    """SMTPと同じアカウントで、返信を読む。SMTP未設定、またはホストが推測できなければ None。"""
    if smtp is None or not smtp.username or not smtp.password:
        return None
    host = (env.get("IMAP_HOST") or "").strip() or _infer_imap_host(smtp.host)
    if not host:
        return None
    port = int((env.get("IMAP_PORT") or "").strip() or 993)
    return ImapSettings(host=host, port=port, username=smtp.username, password=smtp.password)


_VALID_PROVIDERS = ("auto", "anthropic", "gemini")


def _resolve_provider(data: dict, env: Mapping[str, str]) -> str:
    """LLM_PROVIDER（環境変数）> config.yaml の llm_provider。auto は設定済みのAPIキーで判定する。"""
    provider = (env.get("LLM_PROVIDER") or str(data.get("llm_provider") or "auto")).strip().lower()
    if provider not in _VALID_PROVIDERS:
        raise ValueError(f"llm_provider は {'/'.join(_VALID_PROVIDERS)} のいずれかで指定してください")
    if provider == "auto":
        if env.get("ANTHROPIC_API_KEY"):
            return "anthropic"
        return "gemini" if env.get("GEMINI_API_KEY") else "anthropic"
    return provider


def _load_smtp(env: Mapping[str, str]) -> SmtpSettings | None:
    """SMTP_HOST が未設定ならメール送信は無効（None）。"""
    host = (env.get("SMTP_HOST") or "").strip()
    if not host:
        return None

    security = (env.get("SMTP_SECURITY") or "").strip().lower()
    port_raw = (env.get("SMTP_PORT") or "").strip()
    if port_raw:
        port = int(port_raw)
        security = security or ("ssl" if port == 465 else "starttls")
    else:
        security = security or "starttls"
        port = {"ssl": 465, "none": 25}.get(security, 587)
    if security not in _VALID_SECURITY:
        raise ValueError(f"SMTP_SECURITY は {'/'.join(_VALID_SECURITY)} のいずれかで指定してください")

    username = (env.get("SMTP_USER") or "").strip() or None
    sender = (env.get("MAIL_FROM") or "").strip() or username
    if not sender:
        raise ValueError("SMTP_HOST を使う場合は MAIL_FROM（または SMTP_USER）が必要です")
    return SmtpSettings(
        host=host,
        port=port,
        sender=sender,
        username=username,
        password=_clean_password(env.get("SMTP_PASSWORD")),
        security=security,
    )


def load_settings(
    path: str | Path = DEFAULT_CONFIG_PATH,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """config.yaml と環境変数から設定を読み込む。

    環境変数:
      SLACK_WEBHOOK_URL  Slack Incoming Webhook URL（秘密情報）
      ANTHROPIC_MODEL    config.yaml の model を上書き
      GEMINI_API_KEY     Gemini（Google）のAPIキー。ANTHROPIC_API_KEY の代わりに使える
      GEMINI_MODEL       config.yaml の gemini_model を上書き
      LLM_PROVIDER       anthropic / gemini / auto（既定: 設定されているAPIキーで自動判定）
      MAIL_TO            Slack未設定のときに本配信するメールアドレス（カンマ区切りで複数可）
      APPROVER_EMAIL     配信前に確認依頼を送る運営のアドレス（設定すると承認フローが有効。複数可）
      IMAP_HOST/IMAP_PORT 承認の返信を読む受信サーバー（省略時は SMTP_HOST から推測。例: imap.gmail.com）
      APPROVAL_REQUIRE_AUTH 0 にすると、返信の送信元認証（DKIM/DMARC）の確認を省く（既定は確認する）
      STATE_PATH         配信済みURLを記録するSQLiteファイルのパス
      SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASSWORD / MAIL_FROM / SMTP_SECURITY
                         テスト配信（--to）のメール送信設定。SMTP_HOST 未設定ならメール無効
    ANTHROPIC_API_KEY は anthropic SDK が直接参照する。
    """
    env = os.environ if env is None else env
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}

    raw_sources = data.get("sources") or []
    if not raw_sources:
        raise ValueError("config: sources が空です")
    sources = [
        Source(
            name=str(s["name"]),
            url=str(s["url"]),
            keyword_filter=bool(s.get("keyword_filter", True)),
        )
        for s in raw_sources
    ]

    max_items = int(data.get("max_items", 10))
    if not 1 <= max_items <= 30:
        raise ValueError("config: max_items は 1〜30 で指定してください")

    prepare_hour = int(data.get("approval_prepare_hour", 8))
    timeout_hours = int(data.get("approval_timeout_hours", 6))
    if not 0 <= prepare_hour <= 23:
        raise ValueError("config: approval_prepare_hour は 0〜23 で指定してください")
    if not 1 <= timeout_hours <= 48:
        raise ValueError("config: approval_timeout_hours は 1〜48 で指定してください")

    smtp = _load_smtp(env)
    block = data.get("blocklist") or {}
    if not isinstance(block, dict):
        raise ValueError("config.yaml の blocklist は、keywords / domains / sources を持つ形で書いてください")
    return Settings(
        sources=sources,
        keywords=[str(k) for k in data.get("keywords") or []],
        max_items=max_items,
        lookback_hours=int(data.get("lookback_hours", 30)),
        max_candidates=int(data.get("max_candidates", 30)),
        summary_max_chars=int(data.get("summary_max_chars", 400)),
        state_retention_days=int(data.get("state_retention_days", 30)),
        timezone=str(data.get("timezone", "Asia/Tokyo")),
        model=env.get("ANTHROPIC_MODEL") or str(data.get("model", "claude-haiku-5-5")),
        state_path=Path(env.get("STATE_PATH") or DEFAULT_STATE_PATH),
        slack_webhook_url=env.get("SLACK_WEBHOOK_URL") or None,
        smtp=smtp,
        llm_provider=_resolve_provider(data, env),
        gemini_model=env.get("GEMINI_MODEL") or str(data.get("gemini_model", "gemini-3.5-flash-lite")),
        gemini_api_key=env.get("GEMINI_API_KEY") or None,
        mail_to=parse_recipients(env.get("MAIL_TO")),
        materials_dir=str(data.get("materials_dir") or "materials"),
        approvers=parse_recipients(env.get("APPROVER_EMAIL")),
        approval_prepare_hour=prepare_hour,
        approval_timeout_hours=timeout_hours,
        approval_require_auth=(env.get("APPROVAL_REQUIRE_AUTH") or "1").strip().lower()
        not in ("0", "false", "no", "off"),
        imap=_load_imap(env, smtp),
        block_keywords=_str_list(block.get("keywords")),
        block_domains=_str_list(block.get("domains")),
        block_sources=_str_list(block.get("sources")),
    )
