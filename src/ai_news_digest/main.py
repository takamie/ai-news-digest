from __future__ import annotations

import argparse
import json
import logging
import os
from dataclasses import replace
from pathlib import Path
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from .approval import (
    APPROVED,
    REJECTED,
    build_approval_request,
    check_reply,
    clear_pending,
    expiry_from,
    load_pending,
    new_token,
    save_pending,
)
from .collector import collect_all
from .config import DEFAULT_CONFIG_PATH, Settings, load_settings
from .email_notifier import build_email, send_email
from .filtering import (
    Blocklist,
    apply_blocklist,
    apply_keyword_filter,
    compile_keywords,
    deduplicate,
    select_candidates,
)
from .gemini_summarizer import summarize_gemini
from .materials import sync_materials, topic_keywords
from .models import Digest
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


MODES = ("auto", "prepare", "deliver", "direct")


def _hours_ok(settings: Settings, now_local: datetime) -> bool:
    return now_local.hour >= settings.approval_prepare_hour


def _load_topics(settings: Settings, store: SeenStore, persist: bool) -> tuple[list[str], str]:
    """講義資料を確認し、(トピック一覧, 更新のお知らせ文) を返す。資料フォルダがなければ空。"""
    directory = Path(settings.materials_dir)
    if not directory.is_dir():
        return [], ""
    try:
        materials, change = sync_materials(directory, store, persist=persist)
    except Exception:  # noqa: BLE001
        log.exception("講義資料の読み込みに失敗しました。講義連動なしで続行します")
        return [], ""
    note = change.describe() if change.changed and not change.first_time else ""
    return materials.topics, note


def _make_digest(
    settings: Settings,
    store: SeenStore,
    now: datetime,
    *,
    use_llm: bool,
    ignore_seen: bool,
    topics: list[str],
) -> Digest | None:
    """収集 → 絞り込み → 重複排除 → 要約。配信対象がなければ None。収集が全滅なら例外。"""
    cutoff = now - timedelta(hours=settings.lookback_hours)
    articles, failed = collect_all(settings.sources, cutoff, settings.summary_max_chars)
    log.info("収集 %d件 / 取得失敗ソース %d/%d", len(articles), len(failed), len(settings.sources))
    if len(failed) == len(settings.sources):
        raise RuntimeError("すべてのソースの取得に失敗しました")

    # 一般フィードの絞り込みには、講義のキーワード（RAG、MCP Server など）も加える
    keywords = list(settings.keywords) + [k for k in topic_keywords(topics) if k not in settings.keywords]
    articles, blocked = apply_blocklist(
        articles, Blocklist(tuple(settings.block_keywords), tuple(settings.block_domains), tuple(settings.block_sources))
    )
    for a, reason in blocked:
        log.info("ブロック（%s）: %s", reason, a.title[:60])
    if blocked:
        log.info("ブロックリストにより %d件を除外しました", len(blocked))
    articles = apply_keyword_filter(articles, compile_keywords(keywords))
    if ignore_seen:
        log.info("配信済みの除外をスキップします（--ignore-seen）")
    else:
        articles = store.filter_unseen(articles)
    articles = deduplicate(articles)
    candidates = select_candidates(articles, settings.max_candidates)
    log.info("候補 %d件", len(candidates))
    if not candidates:
        log.info("配信対象の新着記事がないため、配信をスキップします")
        return None

    digest = None
    llm_failed = False
    if use_llm:
        extra = {"topics": topics} if topics else {}  # 講義連動のときだけ渡す
        try:
            if settings.llm_provider == "gemini":
                digest = summarize_gemini(
                    candidates, settings.max_items, settings.gemini_model,
                    settings.gemini_api_key or "", **extra,
                )
            else:
                digest = summarize(candidates, settings.max_items, settings.model, **extra)
            if not digest.items:
                log.warning("LLMが記事を1件も選びませんでした")
                digest, llm_failed = None, True
        except Exception:  # noqa: BLE001
            log.exception("要約に失敗しました。原題のまま配信します")
            llm_failed = True
    if digest is None:
        notice = "※ 要約の生成に失敗したため、原題のままお届けします。" if llm_failed else ""
        digest = fallback_digest(candidates, settings.max_items, overview=notice)
    return digest


def _deliver(
    settings: Settings,
    store: SeenStore,
    digest: Digest,
    now: datetime,
    *,
    recipients: list[str] | None,
    dry_run: bool,
) -> int:
    """配信する（テストメール / MAIL_TO へのメール / Slack）。成功したら配信済みに記録する。"""
    test_mode = bool(recipients)
    now_local = now.astimezone(ZoneInfo(settings.timezone))

    if uses_mail_delivery(settings, recipients):
        to = list(recipients) if test_mode else list(settings.mail_to)
        if settings.smtp is None:
            log.error("SMTP_HOST が未設定のため、メールを送信できません")
            return 1
        msg = build_email(
            digest, now_local, sender=settings.smtp.sender, recipients=to,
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


def _delivery_desc(settings: Settings) -> str:
    if settings.slack_webhook_url:
        return "Slack（設定済みのチャンネル）"
    return "メール: " + ", ".join(settings.mail_to)


def _run_approval(
    settings: Settings,
    store: SeenStore,
    now: datetime,
    *,
    dry_run: bool,
    use_llm: bool,
    ignore_seen: bool,
    mode: str,
    scheduled: bool,
) -> int:
    """承認つき配信。保留中の依頼があれば返信を確認し、なければ（条件を満たせば）依頼を送る。"""
    now_local = now.astimezone(ZoneInfo(settings.timezone))
    today = now_local.date().isoformat()

    # --- 保留中の依頼の確認 ---
    if mode in ("auto", "deliver"):
        pending = load_pending(store)
        if pending is not None:
            if pending.expired(now):
                log.warning("承認の回答期限（%s）を過ぎたため、本日分の配信を取りやめます",
                            pending.expires_at.astimezone(ZoneInfo(settings.timezone)).strftime("%Y-%m-%d %H:%M"))
                if not dry_run:
                    clear_pending(store)
            elif dry_run:
                log.info("dry-run: 承認待ちの依頼があります（返信確認はしません）")
                return 0
            else:
                if settings.imap is None:
                    log.error("返信を確認するための IMAP 設定がありません（SMTP_USER / SMTP_PASSWORD を確認）")
                    return 1
                try:
                    decision = check_reply(
                        settings.imap, pending.token, settings.approvers,
                        require_auth=settings.approval_require_auth,
                    )
                except Exception:  # noqa: BLE001
                    log.exception("承認メールの確認に失敗しました（次回の実行で再試行します）")
                    return 1
                if decision == APPROVED:
                    digest = pending.digest
                    excluded = sorted(getattr(decision, "excluded", ()) or ())
                    if excluded:
                        removed = [it.article for n, it in enumerate(digest.items, start=1) if n in excluded]
                        kept = [it for n, it in enumerate(digest.items, start=1) if n not in excluded]
                        log.info("運営の指示により、記事 %s を配信から除外します（%d件）",
                                 ", ".join(str(n) for n in excluded), len(removed))
                        store.mark_sent(removed, now)      # 除外した記事は、翌日以降も出さない
                        digest = Digest(overview=digest.overview, items=kept)
                        if not kept:
                            log.info("配信する記事が残らないため、本日分は配信しません")
                            clear_pending(store)
                            return 0
                    log.info("承認されました。配信します")
                    rc = _deliver(settings, store, digest, now, recipients=None, dry_run=False)
                    if rc == 0:
                        clear_pending(store)
                        store.set_kv("last_delivered_date", today)
                    return rc
                if decision == REJECTED:
                    log.info("却下されたため、本日分は配信しません")
                    clear_pending(store)
                    return 0
                log.info("承認の返信を待っています（対象の依頼メールの件名末尾: #%s / 回答期限: %s）",
                         pending.token, pending.expires_at.astimezone(ZoneInfo(settings.timezone)).strftime("%H:%M"))
                return 0
        if mode == "deliver":
            log.info("承認待ちの依頼はありません")
            return 0

    # --- 確認依頼の送信 ---
    if mode == "auto" and scheduled:
        if not _hours_ok(settings, now_local):
            log.info("依頼を送る時刻（%d時）前のため、何もしません", settings.approval_prepare_hour)
            return 0
        if store.get_kv("last_prepared_date") == today:
            log.info("本日分の確認依頼は送信済みです")
            return 0

    topics, note = _load_topics(settings, store, persist=not dry_run)
    try:
        digest = _make_digest(settings, store, now, use_llm=use_llm, ignore_seen=ignore_seen, topics=topics)
    except RuntimeError as exc:
        log.error("%s", exc)
        return 1
    if digest is None:
        if not dry_run:
            store.set_kv("last_prepared_date", today)
        return 0

    if settings.smtp is None:
        log.error("SMTP_HOST が未設定のため、確認依頼メールを送れません")
        return 1
    token = new_token()
    expires = expiry_from(now, settings.approval_timeout_hours)
    request = build_approval_request(
        digest, now_local, sender=settings.smtp.sender, approvers=settings.approvers, token=token,
        expires_at_local=expires.astimezone(ZoneInfo(settings.timezone)),
        delivery_desc=_delivery_desc(settings), note=note,
        info=(f"講義トピック {len(topics)}件（先頭: {topics[0]} / 末尾: {topics[-1]}）"
              if topics else "講義トピック: なし（materials フォルダが見つからないか、空です）"),
    )
    if dry_run:
        body = request.get_body(preferencelist=("plain",)).get_content()
        print(f"Subject: {request['Subject']}\nTo: {request['To']}\n\n{body}")
        log.info("dry-run: 確認依頼を送信せず、保留にも保存しません")
        return 0

    send_email(settings.smtp, request)
    save_pending(store, token=token, created_at=now, expires_at=expires, digest=digest, note=note)
    store.set_kv("last_prepared_date", today)
    log.info("確認依頼を %s に送信しました。返信（OK/NG）を待ちます", ", ".join(settings.approvers))
    return 0


def run(
    settings: Settings,
    *,
    recipients: list[str] | None = None,
    dry_run: bool = False,
    use_llm: bool = True,
    ignore_seen: bool = False,
    now: datetime | None = None,
    mode: str = "auto",
    scheduled: bool = False,
) -> int:
    """1回の実行。終了コードを返す。

    配信先は次の優先順位で決まる:
      1. recipients（--to）あり … テスト配信。指定アドレスにだけメールし、配信済みとして記録しない
      2. SLACK_WEBHOOK_URL あり … Slackに本配信し、配信済みとして記録する
      3. MAIL_TO あり（Slack未設定）… MAIL_TO のアドレスにメールで本配信し、配信済みとして記録する

    APPROVER_EMAIL が設定されていて、テスト配信でも mode="direct" でもない場合は、承認つき配信になる
    （運営へ確認依頼 → 返信で配信）。
    """
    now = now or datetime.now(timezone.utc)
    if mode not in MODES:
        raise ValueError(f"mode は {', '.join(MODES)} のいずれかです")
    test_mode = bool(recipients)
    persist = not dry_run and not test_mode
    now_local = now.astimezone(ZoneInfo(settings.timezone))

    with SeenStore(settings.state_path) as store:
        if persist:
            store.purge(settings.state_retention_days, now)

        if settings.approvers and not test_mode and mode != "direct":
            return _run_approval(
                settings, store, now, dry_run=dry_run, use_llm=use_llm,
                ignore_seen=ignore_seen, mode=mode, scheduled=scheduled,
            )

        # --- 承認なし（従来どおり）。定期実行は、1日1回・指定時刻以降だけ配信する ---
        today = now_local.date().isoformat()
        if scheduled and persist:
            if not _hours_ok(settings, now_local):
                log.info("配信時刻（%d時）前のため、何もしません", settings.approval_prepare_hour)
                return 0
            if store.get_kv("last_delivered_date") == today:
                log.info("本日分は配信済みです")
                return 0

        topics, _ = _load_topics(settings, store, persist=persist)
        try:
            digest = _make_digest(settings, store, now, use_llm=use_llm, ignore_seen=ignore_seen, topics=topics)
        except RuntimeError as exc:
            log.error("%s", exc)
            return 1
        if digest is None:
            if scheduled and persist:
                store.set_kv("last_delivered_date", today)
            return 0
        rc = _deliver(settings, store, digest, now, recipients=recipients, dry_run=dry_run)
        if rc == 0 and scheduled and persist:
            store.set_kv("last_delivered_date", today)
        return rc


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
    parser.add_argument(
        "--mode",
        choices=MODES,
        default="auto",
        help="承認つき配信の動作。auto=状況に応じて自動 / prepare=確認依頼を送る / "
        "deliver=返信を確認して配信 / direct=承認なしで今すぐ配信",
    )
    parser.add_argument(
        "--scheduled", action="store_true", help="定期実行（cron）から呼ぶときの指定。1日1回の制御が有効になる"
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

    approval_on = bool(settings.approvers) and not recipients and args.mode != "direct"
    if approval_on:
        if not args.dry_run:
            if settings.smtp is None:
                raise SystemExit("承認フローには SMTP_HOST / SMTP_USER / SMTP_PASSWORD の設定が必要です")
            if settings.imap is None:
                raise SystemExit("承認メールの返信を読むため、SMTP_USER と SMTP_PASSWORD の設定が必要です")
            if not settings.slack_webhook_url and not settings.mail_to:
                raise SystemExit(
                    "配信先が設定されていません。SLACK_WEBHOOK_URL（Slack）または MAIL_TO（メールの宛先）を設定してください"
                )
    elif uses_mail_delivery(settings, recipients):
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
    needs_llm = not args.no_llm and not (approval_on and args.mode == "deliver")
    if needs_llm:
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
        mode=args.mode,
        scheduled=args.scheduled,
    )
