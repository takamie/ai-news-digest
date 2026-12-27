from __future__ import annotations

import argparse
import json
import logging
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from .collector import collect_all
from .config import DEFAULT_CONFIG_PATH, Settings, load_settings
from .email_notifier import build_email, send_email
from .filtering import apply_keyword_filter, compile_keywords, deduplicate, select_candidates
from .gemini_summarizer import summarize_gemini
from .recipients import parse_recipients
from .slack_notifier import build_message, post_to_slack
from .storage import SeenStore
from .summarizer import fallback_digest, summarize

log = logging.getLogger("ai_news_digest")

TEST_SUBJECT_PREFIX = "[テスト配信] "


def uses_mail_delivery(settings: Settings, recipients: list[str] | None = None) -> bool:
    """今回の配信がメールで行われるか。

    - --to（recipients）を指定: テスト配信（メール）
    - 指定なしで、Slack未設定かつ MAIL_TO あり: メールで本配信
    - それ以外: Slack
    """
    return bool(recipients) or (not settings.slack_webhook_url and bool(settings.mail_to))


def run(
    settings: Settings,
    *,
    recipients: list[str] | None = None,
    dry_run: bool = False,
    use_llm: bool = True,
    ignore_seen: bool = False,
    now: datetime | None = None,
) -> int:
    """収集 → 絞り込み → 重複排除 → 要約 → 配信 を1回実行する。終了コードを返す。

    配信先は次の優先順位で決まる:
      1. recipients（--to）あり … テスト配信。指定アドレスにだけメールし、配信済みとして記録しない
      2. SLACK_WEBHOOK_URL あり … Slackに本配信し、配信済みとして記録する
      3. MAIL_TO あり（Slack未設定）… MAIL_TO のアドレスにメールで本配信し、配信済みとして記録する
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=settings.lookback_hours)
    test_mode = bool(recipients)
    mail_mode = uses_mail_delivery(settings, recipients)

    # 1. 収集（1ソースの失敗は許容。全滅のときだけ異常終了）
    articles, failed = collect_all(settings.sources, cutoff, settings.summary_max_chars)
    log.info("収集 %d件 / 取得失敗ソース %d/%d", len(articles), len(failed), len(settings.sources))
    if len(failed) == len(settings.sources):
        log.error("すべてのソースの取得に失敗しました")
        return 1

    # 2. キーワード絞り込み
    articles = apply_keyword_filter(articles, compile_keywords(settings.keywords))

    with SeenStore(settings.state_path) as store:
        if not dry_run and not test_mode:
            store.purge(settings.state_retention_days, now)

        # 3. 配信済み除外 → 重複排除 → 候補選定
        if ignore_seen:
            log.info("配信済みの除外をスキップします（--ignore-seen）")
        else:
            articles = store.filter_unseen(articles)
        articles = deduplicate(articles)
        candidates = select_candidates(articles, settings.max_candidates)
        log.info("候補 %d件", len(candidates))
        if not candidates:
            log.info("配信対象の新着記事がないため、配信をスキップします")
            return 0

        # 4. 要約（失敗時は原題のまま配信して、無配信を避ける）
        digest = None
        llm_failed = False
        if use_llm:
            try:
                if settings.llm_provider == "gemini":
                    digest = summarize_gemini(
                        candidates, settings.max_items, settings.gemini_model, settings.gemini_api_key or ""
                    )
                else:
                    digest = summarize(candidates, settings.max_items, settings.model)
                if not digest.items:
                    log.warning("LLMが記事を1件も選びませんでした")
                    digest, llm_failed = None, True
            except Exception:  # noqa: BLE001
                log.exception("要約に失敗しました。原題のまま配信します")
                llm_failed = True
        if digest is None:
            notice = "※ 要約の生成に失敗したため、原題のままお届けします。" if llm_failed else ""
            digest = fallback_digest(candidates, settings.max_items, overview=notice)

        now_local = now.astimezone(ZoneInfo(settings.timezone))

        # 5a. メール配信（テスト配信、またはSlack未設定時の本配信）
        if mail_mode:
            to = list(recipients) if test_mode else list(settings.mail_to)
            if settings.smtp is None:
                log.error("SMTP_HOST が未設定のため、メールを送信できません")
                return 1
            msg = build_email(
                digest,
                now_local,
                sender=settings.smtp.sender,
                recipients=to,
                subject_prefix=TEST_SUBJECT_PREFIX if test_mode else "",
            )
            if dry_run:
                body = msg.get_body(preferencelist=("plain",)).get_content()
                print(f"Subject: {msg['Subject']}\nTo: {msg['To']}\n\n{body}")
                log.info("dry-run: 送信せず、配信済みとしても記録しません")
                return 0

            send_email(settings.smtp, msg)
            if test_mode:
                log.info("テスト配信: %d件を %s に送信しました（配信済みには記録しません）",
                         len(digest.items), ", ".join(to))
            else:
                store.mark_sent([item.article for item in digest.items], now)
                log.info("Slack未設定のため、メールで %d件を %s に配信しました",
                         len(digest.items), ", ".join(to))
            return 0

        # 5b. Slack投稿
        payload = build_message(digest, now_local)
        if dry_run:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            log.info("dry-run: 投稿せず、配信済みとしても記録しません")
            return 0
        if not settings.slack_webhook_url:
            log.error("配信先がありません（SLACK_WEBHOOK_URL も MAIL_TO も未設定です）")
            return 1

        post_to_slack(settings.slack_webhook_url, payload)
        store.mark_sent([item.article for item in digest.items], now)
        log.info("Slackに %d件を投稿しました", len(digest.items))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="AI/LLM/エージェント ニュースを配信する"
        "（既定: Slack。Slack未設定なら MAIL_TO へメール。--to 指定時: テストメール）"
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="設定ファイルのパス")
    parser.add_argument(
        "--to",
        action="append",
        metavar="EMAIL",
        help="テスト配信先のメールアドレス（カンマ区切り・複数回指定可）。"
        "指定するとSlackにも MAIL_TO にも送らず、配信済みにも記録しない",
    )
    parser.add_argument("--dry-run", action="store_true", help="送信せず、内容を表示する")
    parser.add_argument("--no-llm", action="store_true", help="LLM要約を使わず、原題のまま並べる")
    parser.add_argument(
        "--ignore-seen",
        action="store_true",
        help="配信済みの記事も対象にする（繰り返しテストするときに使う）",
    )
    parser.add_argument(
        "--lookback-hours",
        type=int,
        metavar="N",
        help="直近N時間の記事を対象にする（config.yaml の値を一時的に上書き）",
    )
    args = parser.parse_args(argv)

    load_dotenv()  # ローカル開発用: .env があれば読み込む（本番は環境変数/Secrets）
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        recipients = parse_recipients(args.to)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.lookback_hours is not None and not 1 <= args.lookback_hours <= 24 * 14:
        raise SystemExit("--lookback-hours は 1〜336 で指定してください")

    try:
        settings = load_settings(args.config)
    except ValueError as exc:  # 環境変数・設定ファイルの値の誤り（例: SMTP_SECURITY、MAIL_TO）
        raise SystemExit(f"設定エラー: {exc}") from exc
    if args.lookback_hours is not None:
        settings = replace(settings, lookback_hours=args.lookback_hours)

    if uses_mail_delivery(settings, recipients):
        if not args.dry_run and settings.smtp is None:
            reason = "" if recipients else "Slack未設定のため MAIL_TO へメール配信しますが、"
            raise SystemExit(
                f"{reason}SMTP_HOST が設定されていません（--dry-run なら不要。設定は README 参照）"
            )
    elif not args.dry_run and not settings.slack_webhook_url:
        raise SystemExit(
            "配信先が設定されていません。SLACK_WEBHOOK_URL（Slack）または "
            "MAIL_TO（メールの宛先）を設定してください（--dry-run なら不要）"
        )
    if not args.no_llm:
        if settings.llm_provider == "gemini":
            if not settings.gemini_api_key:
                raise SystemExit("GEMINI_API_KEY が設定されていません（--no-llm なら不要）")
        else:
            anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
            if not anthropic_key:
                raise SystemExit(
                    "APIキーが設定されていません。ANTHROPIC_API_KEY（Claude）または "
                    "GEMINI_API_KEY（Gemini）を設定してください（--no-llm なら不要）"
                )
            if anthropic_key.startswith("AIza"):
                # Googleのキーを ANTHROPIC_API_KEY という名前で登録してしまった場合
                raise SystemExit(
                    "ANTHROPIC_API_KEY に入っているのは Google（Gemini）のAPIキーのようです。"
                    "名前を GEMINI_API_KEY に変えて登録し直してください"
                )

    return run(
        settings,
        recipients=recipients,
        dry_run=args.dry_run,
        use_llm=not args.no_llm,
        ignore_seen=args.ignore_seen,
    )
