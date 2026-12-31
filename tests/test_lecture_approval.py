"""講義連動・日次更新チェック・承認フローのテスト。"""

from __future__ import annotations

import email
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from ai_news_digest import approval as appr
from ai_news_digest import main as main_mod
from ai_news_digest.config import ImapSettings, SmtpSettings, load_settings
from ai_news_digest.materials import clean_title, sync_materials
from ai_news_digest.models import Digest, DigestItem, digest_from_dict, digest_to_dict
from ai_news_digest.storage import SeenStore
from ai_news_digest.summarizer import build_digest, digest_tool, format_topics
from conftest import NOW, make_article
from test_main import make_settings, sample_articles

SMTP = SmtpSettings("smtp.test", 587, "bot@example.com", "user", "pw", "starttls")
IMAP = ImapSettings("imap.test", 993, "user", "pw")
APPROVERS = ["boss@example.com"]
# 2026-11-30 00:00 UTC = 09:00 JST
LATE = NOW + timedelta(hours=1)


# ------------------------------------------------------------ 講義資料

class KV(dict):
    def get_kv(self, k):
        return self.get(k)

    def set_kv(self, k, v):
        self[k] = v


def test_clean_title_drops_generic_and_prefixes():
    assert clean_title("アジェンダ") is None
    assert clean_title("12") is None
    assert clean_title("まとめ") is None
    assert clean_title("1/4 サブエージェント") == "サブエージェント"
    assert clean_title("補足：構造化出力") == "構造化出力"
    assert clean_title("MCP") == "MCP"


def test_sync_materials_detects_changes(tmp_path):
    d = tmp_path / "m"
    d.mkdir()
    (d / "a.md").write_text("# 見出し\n- 基盤モデル\n- サブエージェント\n", encoding="utf-8")
    kv = KV()
    m1, c1 = sync_materials(d, kv)
    assert m1.topics == ["基盤モデル", "サブエージェント"]
    assert c1.first_time and not c1.added_files

    m2, c2 = sync_materials(d, kv)
    assert m2.topics == m1.topics and not c2.changed

    (d / "a.md").write_text("- 基盤モデル\n- 構造化出力\n", encoding="utf-8")
    (d / "b.md").write_text("- MCP\n", encoding="utf-8")
    m3, c3 = sync_materials(d, kv)
    assert c3.changed and c3.updated_files == ["a.md"] and c3.added_files == ["b.md"]
    assert set(c3.added_topics) == {"構造化出力", "MCP"}
    assert c3.removed_topics == ["サブエージェント"]
    assert "構造化出力" in c3.describe()


def test_sync_materials_no_persist(tmp_path):
    d = tmp_path / "m"
    d.mkdir()
    (d / "a.md").write_text("- MCP\n", encoding="utf-8")
    kv = KV()
    sync_materials(d, kv, persist=False)
    assert kv == {}


def test_kv_store_roundtrip(tmp_path):
    with SeenStore(tmp_path / "s.db") as s:
        assert s.get_kv("k") is None
        s.set_kv("k", "1")
        s.set_kv("k", "2")
        assert s.get_kv("k") == "2"
        s.delete_kv("k")
        assert s.get_kv("k") is None


# ------------------------------------------------------------ 要約（講義連動）

def test_build_digest_maps_topics_and_rejects_bad_ids():
    cands = [make_article("A", "https://e.com/1"), make_article("B", "https://e.com/2")]
    raw = {
        "overview": "o",
        "items": [
            {"id": 1, "title_ja": "あ", "summary_ja": "s", "topic_id": 2, "connection_ja": "関係"},
            {"id": 2, "title_ja": "い", "summary_ja": "s", "topic_id": 99, "connection_ja": "x"},
            {"id": True, "title_ja": "u", "summary_ja": "s"},
        ],
    }
    d = build_digest(raw, cands, 5, topics=["T-one", "T-two"])
    assert d.items[0].topic == "T-two" and d.items[0].connection_ja == "関係"
    assert d.items[1].topic == ""                     # 範囲外の番号は捨てる
    assert [i.article.url for i in d.items] == ["https://e.com/1", "https://e.com/2"]
    # 講義なしのときは関連欄を使わない
    plain = build_digest(raw, cands, 5)
    assert plain.items[0].topic == "" and plain.items[0].connection_ja == ""


def test_lecture_tool_schema_and_topic_format():
    assert "topic_id" not in digest_tool(False)["input_schema"]["properties"]["items"]["items"]["properties"]
    props = digest_tool(True)["input_schema"]["properties"]["items"]["items"]
    assert {"topic_id", "connection_ja"} <= set(props["required"])
    assert format_topics(["a", "b"]) == "T1. a\nT2. b"


def test_gemini_lecture_request(monkeypatch):
    from ai_news_digest import gemini_summarizer as g

    sent = {}

    class Resp:
        status_code = 200
        text = ""

        def json(self):
            out = {"overview": "o", "items": [{"id": 1, "title_ja": "t", "summary_ja": "s",
                                                "topic_id": 1, "connection_ja": "c"}]}
            return {"candidates": [{"content": {"parts": [{"text": json.dumps(out)}]}}]}

    def fake_post(url, headers, json, timeout):  # noqa: A002
        sent["body"] = json
        return Resp()

    monkeypatch.setattr(g.requests, "post", fake_post)
    d = g.summarize_gemini([make_article("A")], 3, "m", "k", topics=["基盤モデル"])
    assert d.items[0].topic == "基盤モデル"
    assert "T1. 基盤モデル" in sent["body"]["contents"][0]["parts"][0]["text"]
    assert "topic_id" in sent["body"]["generationConfig"]["responseSchema"]["properties"]["items"]["items"]["properties"]


def test_digest_serialization_roundtrip():
    d = Digest("ov", [DigestItem(make_article("A", "https://e.com/1"), "あ", "い", "T", "関連")])
    back = digest_from_dict(json.loads(json.dumps(digest_to_dict(d))))
    assert back.overview == "ov" and back.items[0].topic == "T" and back.items[0].article.url == "https://e.com/1"
    assert back.items[0].article.published == d.items[0].article.published


# ------------------------------------------------------------ 設定

def test_config_approvers_and_imap(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "sources:\n  - {name: S, url: 'https://e.com/f'}\nkeywords: [LLM]\n", encoding="utf-8"
    )
    env = {"APPROVER_EMAIL": "a@x.com, b@x.com", "SMTP_HOST": "smtp.gmail.com", "SMTP_USER": "u@gmail.com",
           "SMTP_PASSWORD": "pw"}
    s = load_settings(cfg, env)
    assert s.approvers == ["a@x.com", "b@x.com"]
    assert s.imap is not None and s.imap.host == "imap.gmail.com" and s.imap.port == 993
    assert s.approval_require_auth is True
    s2 = load_settings(cfg, {**env, "APPROVAL_REQUIRE_AUTH": "0", "IMAP_HOST": "imap.corp"})
    assert s2.approval_require_auth is False and s2.imap.host == "imap.corp"
    assert load_settings(cfg, {}).approvers == []


# ------------------------------------------------------------ 返信の判定

@pytest.mark.parametrize(
    "body, expected",
    [
        ("OK", appr.APPROVED),
        ("ok!\n\n2026年…さんが書きました:\n> NG", appr.APPROVED),
        ("承認します。よろしく", appr.APPROVED),
        ("はい、お願いします", appr.APPROVED),
        ("ＮＧ", appr.REJECTED),
        ("却下します", appr.REJECTED),
        ("no", appr.REJECTED),
        ("\n\nNG\n> OK", appr.REJECTED),
        ("note: see below", None),          # no の前方一致で誤判定しない
        ("okayama", None),
        ("> OK\n", None),                   # 引用だけ
        ("On Mon, X wrote:\nOK", None),     # 引用の後ろは見ない
        ("", None),
        ("確認しました", None),
    ],
)
def test_parse_decision(body, expected):
    assert appr.parse_decision(body) == expected


def _reply(frm, subject, body, auth="mx.test; dmarc=pass header.from=example.com"):
    m = email.message.EmailMessage()
    m["From"] = frm
    m["Subject"] = subject
    m["Authentication-Results"] = auth
    m.set_content(body)
    return m.as_bytes()


class FakeImap:
    messages: list[bytes] = []
    seen: list = []

    def __init__(self, host, port):
        pass

    def login(self, u, p):
        return "OK", []

    def select(self, box):
        return "OK", []

    def search(self, charset, *criteria):
        return "OK", [" ".join(str(i + 1) for i in range(len(self.messages))).encode()]

    def fetch(self, num, what):
        return "OK", [(b"1 (RFC822 {1}", self.messages[int(num) - 1]), b")"]

    def store(self, num, op, flag):
        FakeImap.seen.append(num)

    def logout(self):
        return "BYE", []


@pytest.fixture
def fake_imap(monkeypatch):
    FakeImap.messages, FakeImap.seen = [], []
    monkeypatch.setattr(appr.imaplib, "IMAP4_SSL", FakeImap)
    return FakeImap


def test_check_reply_accepts_authenticated_approver(fake_imap):
    fake_imap.messages = [_reply("Boss <boss@example.com>", "Re: [承認依頼] 題 #abcd1234", "OK")]
    assert appr.check_reply(IMAP, "abcd1234", APPROVERS) == appr.APPROVED
    assert fake_imap.seen  # 既読にする


def test_check_reply_ignores_request_itself_other_sender_and_bad_token(fake_imap):
    fake_imap.messages = [
        _reply("bot@example.com", "[承認依頼] 題 #abcd1234", "OK"),             # 依頼メール自身
        _reply("evil@example.com", "Re: [承認依頼] 題 #abcd1234", "OK"),        # 承認者ではない
        _reply("boss@example.com", "Re: [承認依頼] 題 #zzzz9999", "OK"),        # 合言葉が違う
        _reply("boss@example.com", "Re: [承認依頼] 題 #abcd1234", "検討します"),  # 判断不能
    ]
    assert appr.check_reply(IMAP, "abcd1234", APPROVERS) is None


def test_check_reply_requires_authentication(fake_imap):
    fake_imap.messages = [_reply("boss@example.com", "Re: x #abcd1234", "OK", auth="mx.test; dmarc=fail")]
    assert appr.check_reply(IMAP, "abcd1234", APPROVERS) is None
    assert appr.check_reply(IMAP, "abcd1234", APPROVERS, require_auth=False) == appr.APPROVED
    # DKIM が差出人ドメインと一致すれば可、無関係なドメインなら不可
    ok = "mx.test; dkim=pass header.d=example.com"
    ng = "mx.test; dkim=pass header.d=attacker.net"
    fake_imap.messages = [_reply("boss@example.com", "Re: x #abcd1234", "OK", auth=ok)]
    assert appr.check_reply(IMAP, "abcd1234", APPROVERS) == appr.APPROVED
    fake_imap.messages = [_reply("boss@example.com", "Re: x #abcd1234", "OK", auth=ng)]
    assert appr.check_reply(IMAP, "abcd1234", APPROVERS) is None


def test_reply_without_auth_header_trusted_only_from_mailbox_owner(fake_imap):
    def raw(frm):
        m = email.message.EmailMessage()
        m["From"], m["Subject"] = frm, "Re: x #abcd1234"
        m.set_content("OK")
        return m.as_bytes()

    me = ImapSettings("imap.test", 993, "boss@example.com", "pw")
    fake_imap.messages = [raw("boss@example.com")]            # 自分のアカウントから（外部を経由しない）
    assert appr.check_reply(me, "abcd1234", APPROVERS) == appr.APPROVED
    other = ImapSettings("imap.test", 993, "someone@else.com", "pw")
    assert appr.check_reply(other, "abcd1234", APPROVERS) is None   # 別アカウントのメールボックスでは信頼しない


def test_check_reply_latest_wins(fake_imap):
    fake_imap.messages = [
        _reply("boss@example.com", "Re: x #abcd1234", "OK"),
        _reply("boss@example.com", "Re: x #abcd1234", "NG"),
    ]
    assert appr.check_reply(IMAP, "abcd1234", APPROVERS) == appr.REJECTED


# ------------------------------------------------------------ 承認フロー全体

def approval_settings(tmp_path, **kw):
    d = tmp_path / "materials"
    d.mkdir(exist_ok=True)
    (d / "t.md").write_text("- 基盤モデル\n- サブエージェント\n", encoding="utf-8")
    base = replace(
        make_settings(tmp_path, max_items=2),
        slack_webhook_url=None, mail_to=["team@example.com"], smtp=SMTP, imap=IMAP,
        approvers=APPROVERS, materials_dir=str(d), approval_prepare_hour=8, approval_timeout_hours=6,
    )
    return replace(base, **kw)


@pytest.fixture
def env(monkeypatch):
    st = {"mails": [], "slack": [], "decision": None, "checks": 0, "topics": None}
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: (sample_articles(), []))
    monkeypatch.setattr(main_mod, "send_email", lambda smtp, msg: st["mails"].append(msg))
    monkeypatch.setattr(main_mod, "post_to_slack", lambda url, p: st["slack"].append(p))

    def fake_check(imap, token, approvers, require_auth=True):
        st["checks"] += 1
        st["token"] = token
        return st["decision"]

    monkeypatch.setattr(main_mod, "check_reply", fake_check)

    def fake_summarize(cands, max_items, model, topics=None):
        st["topics"] = topics
        items = [DigestItem(cands[0], "題", "要約", topics[0] if topics else "", "関連説明" if topics else "")]
        return Digest("概要", items)

    monkeypatch.setattr(main_mod, "summarize", fake_summarize)
    return st


def plain(msg):
    return msg.get_body(preferencelist=("plain",)).get_content()


def test_prepare_sends_request_then_waits(tmp_path, env):
    s = approval_settings(tmp_path)
    assert main_mod.run(s, now=NOW, scheduled=True) == 0
    assert len(env["mails"]) == 1
    req = env["mails"][0]
    assert req["Subject"].startswith("[承認依頼]") and req["To"] == "boss@example.com"
    assert "#" in req["Subject"] and "関連説明" in plain(req) and "OK" in plain(req)
    assert env["topics"] == ["基盤モデル", "サブエージェント"]
    assert env["slack"] == [] and len(env["mails"]) == 1       # まだ配信されない

    # 同じ日の再実行: 返信待ち。依頼は再送されない
    assert main_mod.run(s, now=LATE, scheduled=True) == 0
    assert len(env["mails"]) == 1 and env["checks"] == 1


def test_approved_delivers_and_records(tmp_path, env):
    s = approval_settings(tmp_path)
    main_mod.run(s, now=NOW, scheduled=True)
    env["decision"] = appr.APPROVED
    assert main_mod.run(s, now=LATE, scheduled=True) == 0
    assert len(env["mails"]) == 2
    final = env["mails"][1]
    assert final["To"] == "team@example.com" and not final["Subject"].startswith("[")
    assert "関連説明" in plain(final)
    # その日はもう何もしない
    env["decision"] = None
    assert main_mod.run(s, now=LATE + timedelta(hours=1), scheduled=True) == 0
    assert len(env["mails"]) == 2
    # 配信済みとして記録: 翌日の通常実行（direct）では同じ記事は出ない
    monkey_articles = main_mod.run(s, now=NOW + timedelta(days=1), mode="direct", use_llm=False)
    assert monkey_articles == 0


def test_rejected_discards(tmp_path, env):
    s = approval_settings(tmp_path)
    main_mod.run(s, now=NOW, scheduled=True)
    env["decision"] = appr.REJECTED
    assert main_mod.run(s, now=LATE, scheduled=True) == 0
    assert len(env["mails"]) == 1                      # 配信されない
    assert main_mod.run(s, now=LATE + timedelta(hours=1), scheduled=True) == 0
    assert len(env["mails"]) == 1                      # 同日は再依頼しない


def test_expired_request_is_dropped(tmp_path, env):
    s = approval_settings(tmp_path)
    main_mod.run(s, now=NOW, scheduled=True)
    env["decision"] = appr.APPROVED                    # 期限後に返信が来ても配信しない
    assert main_mod.run(s, now=NOW + timedelta(hours=7), scheduled=True) == 0
    assert len(env["mails"]) == 1 and env["checks"] == 0


def test_before_prepare_hour_does_nothing(tmp_path, env):
    s = approval_settings(tmp_path)
    early = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)   # 05:00 JST
    assert main_mod.run(s, now=early, scheduled=True) == 0
    assert env["mails"] == []


def test_imap_failure_returns_error(tmp_path, env, monkeypatch):
    s = approval_settings(tmp_path)
    main_mod.run(s, now=NOW, scheduled=True)

    def boom(*a, **k):
        raise OSError("imap down")

    monkeypatch.setattr(main_mod, "check_reply", boom)
    assert main_mod.run(s, now=LATE, scheduled=True) == 1


def test_test_mode_and_direct_skip_approval(tmp_path, env):
    s = approval_settings(tmp_path)
    assert main_mod.run(s, now=NOW, recipients=["me@example.com"]) == 0
    assert env["mails"][0]["To"] == "me@example.com"
    assert main_mod.run(s, now=NOW, mode="direct") == 0
    assert env["mails"][1]["To"] == "team@example.com"


def test_dry_run_prepare_sends_and_saves_nothing(tmp_path, env, capsys):
    s = approval_settings(tmp_path)
    assert main_mod.run(s, now=NOW, dry_run=True, scheduled=True) == 0
    assert env["mails"] == [] and "[承認依頼]" in capsys.readouterr().out
    with SeenStore(s.state_path) as store:
        assert store.get_kv("pending_approval") is None


def test_manual_prepare_mode_ignores_hour_guard(tmp_path, env):
    s = approval_settings(tmp_path)
    early = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)
    assert main_mod.run(s, now=early, mode="prepare") == 0
    assert len(env["mails"]) == 1


def test_legacy_scheduled_delivers_once_per_day(tmp_path, env):
    s = replace(approval_settings(tmp_path), approvers=[], max_items=1)
    assert main_mod.run(s, now=NOW, scheduled=True) == 0
    assert main_mod.run(s, now=LATE, scheduled=True) == 0      # 同じ日は2回目を送らない
    assert len(env["mails"]) == 1 and env["mails"][0]["To"] == "team@example.com"
    assert main_mod.run(s, now=NOW + timedelta(days=1), scheduled=True) == 0
    assert len(env["mails"]) == 2


def test_materials_update_note_in_request(tmp_path, env):
    s = approval_settings(tmp_path)
    with SeenStore(s.state_path) as store:                      # 前日までの状態を作る
        sync_materials(s.materials_dir, store)
    (tmp_path / "materials" / "t.md").write_text("- 基盤モデル\n- MCP\n", encoding="utf-8")
    main_mod.run(s, now=NOW, scheduled=True)
    assert "MCP" in plain(env["mails"][0]) and "更新" in plain(env["mails"][0])


def test_cli_requires_imap_for_approval(tmp_path, monkeypatch):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("sources:\n  - {name: S, url: 'https://e.com/f'}\nkeywords: [LLM]\n", encoding="utf-8")
    for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "MAIL_TO", "SLACK_WEBHOOK_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("APPROVER_EMAIL", "boss@example.com")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTEST")
    monkeypatch.setattr(main_mod, "load_dotenv", lambda *a, **k: None)
    with pytest.raises(SystemExit) as e:
        main_mod.main(["--config", str(cfg)])
    assert "SMTP" in str(e.value)


# ------------------------------------------------------------ 講義回の表示

def test_session_labels_from_filename_and_headings(tmp_path):
    from ai_news_digest.materials import session_label

    assert session_label("第一回　講義資料.pdf") == "第1回"
    assert session_label("第3回 講義資料.pdf") == "第3回"
    assert session_label("notes.md") is None

    d = tmp_path / "m"
    d.mkdir()
    (d / "第二回 メモ.md").write_text(
        "- 基盤モデル\n\n## 第3回\n- サブエージェント\n- 【第1回】MCP\n", encoding="utf-8"
    )
    m, _ = sync_materials(d, KV(), persist=False)
    assert m.topics == ["【第2回】基盤モデル", "【第3回】サブエージェント", "【第1回】MCP"]


def test_topic_with_session_shown_in_email_and_slack():
    from ai_news_digest.email_notifier import build_email
    from ai_news_digest.slack_notifier import build_message

    item = DigestItem(make_article("A", "https://e.com/1"), "題", "要約", "【第3回】サブエージェント", "関連")
    digest = Digest("o", [item])
    mail = build_email(digest, NOW, sender="a@b.c", recipients=["x@y.z"])
    expect = "第3回関連記事｜講義との関連（サブエージェント）"
    assert expect in mail.get_body(preferencelist=("plain",)).get_content()
    assert expect in mail.get_body(preferencelist=("html",)).get_content()
    assert expect in json.dumps(build_message(digest, NOW), ensure_ascii=False)


def test_relation_label_without_session():
    from ai_news_digest.models import relation_label

    assert relation_label("MCP") == "講義との関連（MCP）"
    assert relation_label("") == "講義との関連"


def test_curriculum_file_topics_and_keywords(tmp_path):
    from pathlib import Path

    from ai_news_digest.materials import topic_keywords

    repo_materials = Path(__file__).resolve().parents[1] / "materials"
    m, _ = sync_materials(repo_materials, KV(), persist=False)
    assert "【第5回】基盤モデルとデータ／RAG" in m.topics
    assert "【第6回】外部との接続：ツール・MCP・A2A／MCP Server" in m.topics
    assert "【第13回】総括、最終課題フォローアップ／講座全体の地図" in m.topics
    assert {t[:6].split("】")[0] for t in m.topics} == {f"【第{n}回" for n in range(1, 14)}
    kws = topic_keywords(m.topics)
    assert {"RAG", "QLoRA", "OWASP Top 10", "プロンプトインジェクション"} <= set(kws)
    assert "失敗パターン" not in kws and "法規制" not in kws


def test_label_shows_theme_and_keyword():
    from ai_news_digest.models import relation_label

    assert relation_label("【第5回】基盤モデルとデータ／RAG") == "第5回関連記事｜講義との関連（基盤モデルとデータ／RAG）"


def test_password_whitespace_is_removed(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("sources:\n  - {name: S, url: 'https://e.com/f'}\nkeywords: [LLM]\n", encoding="utf-8")
    env = {"SMTP_HOST": "smtp.gmail.com", "SMTP_USER": "u@gmail.com", "SMTP_PASSWORD": "abcd efgh\u3000ijkl\nmnop\n"}
    s = load_settings(cfg, env)
    assert s.smtp.password == "abcdefghijklmnop" and s.imap.password == "abcdefghijklmnop"


def test_cached_topics_are_rebuilt_when_extractor_changes(tmp_path):
    d = tmp_path / "m"
    d.mkdir()
    (d / "x.md").write_text("## 第12回 セキュリティ\n- 法規制\n", encoding="utf-8")
    kv = KV()
    sync_materials(d, kv)
    # 古い抽出ルールで作られた結果（講義回なし）が、同じファイルのまま残っている状態
    kv["materials_topics"] = json.dumps(["法規制"], ensure_ascii=False)
    kv["materials_extractor"] = "1"
    m, change = sync_materials(d, kv)
    assert m.topics == ["【第12回】セキュリティ／法規制"]
    assert not change.changed                      # ルール変更は「資料の更新」として通知しない
    assert kv["materials_extractor"] != "1"


# ------------------------------------------------------------ ブロックリスト・除外

def test_blocklist_by_keyword_domain_and_source():
    from ai_news_digest.filtering import Blocklist, apply_blocklist

    arts = [
        make_article("通常のAIニュース", "https://news.example.com/a"),
        make_article("【PR】新サービス", "https://news.example.com/b"),
        make_article("Casual", "https://bad.example.org/c"),
        make_article("Sponsored content about AI", "https://news.example.com/d"),
        make_article("オンラインカジノ規制", "https://news.example.com/e"),
    ]
    bl = Blocklist(keywords=("【PR】", "Sponsored content", "オンラインカジノ"), domains=("example.org",))
    kept, blocked = apply_blocklist(arts, bl)
    assert [a.title for a in kept] == ["通常のAIニュース"]
    reasons = {a.title: r for a, r in blocked}
    assert reasons["Casual"].startswith("ドメイン") and reasons["【PR】新サービス"].startswith("キーワード")
    # 空のブロックリストは何も除かない
    assert apply_blocklist(arts, Blocklist())[0] == arts


def test_blocklist_from_config_and_default_file(tmp_path):
    from pathlib import Path

    repo_cfg = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
    s = load_settings(repo_cfg, {})
    assert "【PR】" in s.block_keywords and s.block_domains == []
    bad = tmp_path / "c.yaml"
    bad.write_text("sources:\n  - {name: S, url: 'https://e.com/f'}\nblocklist: [x]\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(bad, {})


def test_blocked_articles_never_reach_summarizer(tmp_path, env, monkeypatch):
    s = replace(approval_settings(tmp_path), block_keywords=["ブロック対象"])
    arts = sample_articles()
    arts[0] = make_article("ブロック対象の記事 LLM", "https://e.com/blocked")
    monkeypatch.setattr(main_mod, "collect_all", lambda *a, **k: (arts, []))
    seen = {}

    def spy(cands, max_items, model, topics=None):
        seen["titles"] = [c.title for c in cands]
        return Digest("o", [DigestItem(cands[0], "題", "要約")])

    monkeypatch.setattr(main_mod, "summarize", spy)
    main_mod.run(s, now=NOW, mode="direct")
    assert seen["titles"] and all("ブロック対象" not in t for t in seen["titles"])


@pytest.mark.parametrize(
    "body, expected",
    [
        ("OK\n除外: 2,5", (2, 5)),
        ("OK 除外 3", (3,)),
        ("ＯＫ\n除外：１、４", (1, 4)),
        ("OK\n2と3を除く", ()),             # 形式外は読まない（番号の誤認を避ける）
        ("OK\n> 除外: 1", ()),              # 引用は読まない
        ("OK", ()),
    ],
)
def test_parse_exclusions(body, expected):
    assert appr.parse_exclusions(body) == expected


def test_check_reply_returns_exclusions(fake_imap):
    fake_imap.messages = [_reply("boss@example.com", "Re: x #abcd1234", "OK\n除外: 2")]
    d = appr.check_reply(IMAP, "abcd1234", APPROVERS)
    assert d == appr.APPROVED and d.excluded == (2,)


def test_approver_exclusion_removes_items_and_marks_them_seen(tmp_path, env, monkeypatch):
    s = approval_settings(tmp_path)

    picked = {}

    def three(cands, max_items, model, topics=None):
        picked["cands"] = list(cands[:3])
        return Digest("o", [DigestItem(c, f"題{i}", "要約") for i, c in enumerate(cands[:3], start=1)])

    monkeypatch.setattr(main_mod, "summarize", three)
    s = replace(s, max_items=3)
    main_mod.run(s, now=NOW, scheduled=True)
    env["decision"] = appr.Decision(appr.APPROVED, (2,))
    assert main_mod.run(s, now=LATE, scheduled=True) == 0
    body = plain(env["mails"][1])
    assert "題1" in body and "題3" in body and "題2" not in body
    with SeenStore(s.state_path) as store:                        # 除外した記事は翌日以降も出ない
        second = picked["cands"][1]                               # 除外した2番目は「配信済み」扱いになる
        assert store.filter_unseen([second]) == []


def test_all_items_excluded_means_no_delivery(tmp_path, env):
    s = approval_settings(tmp_path)
    main_mod.run(s, now=NOW, scheduled=True)                     # 1件の下書き
    env["decision"] = appr.Decision(appr.APPROVED, (1,))
    assert main_mod.run(s, now=LATE, scheduled=True) == 0
    assert len(env["mails"]) == 1
