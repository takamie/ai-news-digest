"""配信前の承認フロー。

1. prepare: ダイジェストを作り、運営（APPROVER_EMAIL）に「確認依頼」メールを送る。内容は保留(pending)として保存。
2. 運営が、そのメールに「OK」または「NG」と返信する。
3. 次回以降の実行で IMAP から返信を読み、OKなら配信、NGなら破棄する。

なりすまし対策として、返信は次をすべて満たすものだけを有効にする:
  - 件名に、依頼ごとの合言葉（#xxxxxxxx）が含まれる
  - 差出人が APPROVER_EMAIL に登録されたアドレス
  - 受信サーバの認証結果（DMARC または 差出人ドメインと一致するDKIM）が pass
    （APPROVAL_REQUIRE_AUTH=0 で無効化できるが、非推奨）
  - 依頼メール自身（件名が [承認依頼] で始まるもの）は除く
"""

from __future__ import annotations

import imaplib
import json
import logging
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage, Message
from email.utils import parseaddr
from typing import Any

from .config import ImapSettings
from .email_notifier import build_email
from .models import Digest, digest_from_dict, digest_to_dict

log = logging.getLogger(__name__)

SUBJECT_PREFIX = "[承認依頼]"
PENDING_KEY = "pending_approval"
APPROVED = "approved"
REJECTED = "rejected"

APPROVE_WORDS = {
    "ok", "okay", "yes", "y", "approve", "approved", "lgtm",
    "承認", "はい", "了解", "配信", "配信してください", "お願いします",
}
REJECT_WORDS = {
    "ng", "no", "n", "reject", "rejected", "stop", "cancel",
    "却下", "中止", "停止", "不可", "いいえ", "配信しない", "見送り",
}

# 返信に付く引用部分の開始を示す行（これ以降は判定に使わない）
_QUOTE_START = re.compile(
    r"^(on .+ wrote:?|-{2,}\s*(original message|元のメッセージ)|from:|差出人:|送信者:|_{5,}|"
    r".*(に|、).*(書きました|作成しました|さんが書きました)[:：]?)",
    re.IGNORECASE,
)


def new_token() -> str:
    return secrets.token_hex(4)


def token_in_subject(token: str) -> str:
    return f"#{token}"


# --------------------------------------------------------------------- 依頼メール

def build_approval_request(
    digest: Digest,
    now_local: datetime,
    *,
    sender: str,
    approvers: list[str],
    token: str,
    expires_at_local: datetime,
    delivery_desc: str,
    note: str = "",
    info: str = "",
) -> EmailMessage:
    """運営に送る確認依頼メール。配信内容のプレビューを含む。"""
    preview = build_email(digest, now_local, sender=sender, recipients=approvers)
    preview_title = preview["Subject"]
    plain_preview = preview.get_body(preferencelist=("plain",)).get_content()

    guide = [
        "本日のニュース配信の確認依頼です。内容を確認し、このメールに返信してください。",
        "",
        "  配信してよい場合 : 本文の1行目に「OK」と書いて返信",
        "  配信しない場合   : 本文の1行目に「NG」と書いて返信",
        "  一部の記事だけ除く場合 : 1行目に「OK」、2行目に「除外: 2,5」のように、除きたい記事の番号を書いて返信（「ブロック: 4」でも可）",
        "",
        f"  配信先   : {delivery_desc}",
        f"  回答期限 : {expires_at_local.strftime('%Y-%m-%d %H:%M')}（期限を過ぎると、本日分は配信されません）",
        "  ※ 件名の合言葉（#で始まる英数字）は変えずに返信してください。",
    ]
    if note:
        guide += ["", "【お知らせ】", note]
    if info:
        guide += ["", f"（動作確認用）{info}"]
    guide += ["", "━━━━━━━━ 配信予定の内容 ━━━━━━━━", "", plain_preview]

    msg = EmailMessage()
    msg["Subject"] = f"{SUBJECT_PREFIX} {preview_title} {token_in_subject(token)}"
    msg["From"] = sender
    msg["To"] = ", ".join(approvers)
    msg["Reply-To"] = sender
    msg.set_content("\n".join(guide))
    return msg


# --------------------------------------------------------------------- 保留の保存

def save_pending(
    store: Any, *, token: str, created_at: datetime, expires_at: datetime, digest: Digest, note: str = ""
) -> None:
    store.set_kv(
        PENDING_KEY,
        json.dumps(
            {
                "token": token,
                "created_at": created_at.isoformat(),
                "expires_at": expires_at.isoformat(),
                "digest": digest_to_dict(digest),
                "note": note,
            },
            ensure_ascii=False,
        ),
    )


@dataclass
class Pending:
    token: str
    created_at: datetime
    expires_at: datetime
    digest: Digest
    note: str = ""

    def expired(self, now: datetime) -> bool:
        return now >= self.expires_at


def load_pending(store: Any) -> Pending | None:
    raw = store.get_kv(PENDING_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return Pending(
            token=str(data["token"]),
            created_at=datetime.fromisoformat(data["created_at"]),
            expires_at=datetime.fromisoformat(data["expires_at"]),
            digest=digest_from_dict(data["digest"]),
            note=str(data.get("note") or ""),
        )
    except (KeyError, ValueError, TypeError):
        log.warning("保留中の承認データが壊れているため、破棄します")
        store.delete_kv(PENDING_KEY)
        return None


def clear_pending(store: Any) -> None:
    store.delete_kv(PENDING_KEY)


def expiry_from(now: datetime, hours: int) -> datetime:
    return now + timedelta(hours=hours)


# --------------------------------------------------------------------- 返信の判定

def parse_decision(body: str) -> str | None:
    """返信本文の冒頭から、承認(APPROVED)／却下(REJECTED)を読み取る。判断できなければ None。

    引用部分（> で始まる行・「…が書きました」以降）は見ない。冒頭の最大5行だけを対象にする。
    """
    checked = 0
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">") or _QUOTE_START.match(line):
            break
        checked += 1
        if checked > 5:
            break
        norm = unicodedata.normalize("NFKC", line).lower().strip(" 　。.!！、,~〜")
        for words, decision in ((REJECT_WORDS, REJECTED), (APPROVE_WORDS, APPROVED)):
            if _starts_with_word(norm, words):
                return decision
    return None


class Decision(str):
    """承認の結果。文字列（approved / rejected）として扱え、除外する記事の番号も持てる。"""

    excluded: tuple[int, ...] = ()

    def __new__(cls, value: str, excluded: tuple[int, ...] = ()):
        obj = super().__new__(cls, value)
        obj.excluded = excluded
        return obj


_EXCLUDE_RE = re.compile(r"(?:除外|除いて|除く|削除|外して|外す|抜いて|ブロック|非表示|exclude|remove|block|hide|skip)\s*[:：=]?\s*((?:[0-9]+\s*[,、，・/]?\s*(?:と|および)?\s*)+)")


def parse_exclusions(body: str) -> tuple[int, ...]:
    """返信の冒頭にある「除外: 2,5」のような指示から、除く記事の番号を読み取る（1始まり）。"""
    nums: set[int] = set()
    checked = 0
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">") or _QUOTE_START.match(line):
            break
        checked += 1
        if checked > 6:
            break
        norm = unicodedata.normalize("NFKC", line).lower()
        for m in _EXCLUDE_RE.finditer(norm):
            nums.update(int(n) for n in re.findall(r"[0-9]+", m.group(1)) if 0 < int(n) < 100)
    return tuple(sorted(nums))


def _starts_with_word(text: str, words: set[str]) -> bool:
    for w in words:
        if text == w:
            return True
        if text.startswith(w):
            nxt = text[len(w)]
            # 英単語の途中（okay→ok, note→no）は除く。日本語や記号が続くのはOK
            if not (nxt.isascii() and nxt.isalnum()):
                return True
    return False


def _body_text(msg: Message) -> str:
    part = msg.get_body(preferencelist=("plain",)) if hasattr(msg, "get_body") else None
    if part is None:
        return ""
    try:
        return part.get_content()
    except (LookupError, UnicodeError):
        return ""


def _authenticated(msg: Message, from_addr: str, owner: str = "") -> bool:
    """最上位（自分のサーバが付けた）Authentication-Results が、差出人の正しさを示しているか。

    例外: メールボックスの持ち主自身のアドレスからの返信で、Authentication-Results が1つもないものは信頼する。
    外部から届いたメールは、受信サーバが必ずこのヘッダを付ける。付いていないのは、同じアカウントから
    ログイン済みの状態で送られた（外部を経由していない）メールだけで、なりすましはできない。
    """
    header = msg.get_all("Authentication-Results") or []
    if not header:
        return bool(owner) and from_addr.lower() == owner.lower()
    top = str(header[0]).lower()  # 先頭＝受信サーバが最後に付けたもの。下位は送信側が偽装できる
    if re.search(r"\bdmarc=pass\b", top):
        return True
    domain = from_addr.rsplit("@", 1)[-1].lower()
    for m in re.finditer(r"dkim=pass\b[^;]*", top):
        d = re.search(r"header\.(?:d|i)=@?([^\s;]+)", m.group(0))
        if d:
            signer = d.group(1).lower().split("@")[-1]
            if signer == domain or signer.endswith("." + domain) or domain.endswith("." + signer):
                return True
    return False


def check_reply(
    imap: ImapSettings,
    token: str,
    approvers: list[str],
    *,
    require_auth: bool = True,
    mailbox: str = "INBOX",
) -> str | None:
    """承認依頼への返信を探す。APPROVED / REJECTED / None（未返信・判断不能）を返す。

    複数の有効な返信があれば、最も新しいものを採用する。
    """
    allowed = {a.lower() for a in approvers}
    decision: str | None = None
    conn = imaplib.IMAP4_SSL(imap.host, imap.port)
    try:
        try:
            conn.login(imap.username, imap.password)
        except imaplib.IMAP4.error as exc:
            raise RuntimeError(
                "IMAPへのログインに失敗しました。SMTP_USER / SMTP_PASSWORD（Gmailはアプリパスワード）が正しいか、"
                "Gmailの設定「すべての設定を表示 → 転送とPOP/IMAP」でIMAPが有効か確認してください"
                f"（サーバーの応答: {exc}）"
            ) from exc
        conn.select(mailbox)
        # 「#」はサーバーによって検索の語として扱われないことがあるため、合言葉の英数字だけで探す
        status, data = conn.search(None, "SUBJECT", token)
        found = data[0].split() if status == "OK" and data and data[0] else []
        log.info("承認の合言葉 #%s を件名に含むメールを %d通 見つけました（%s）", token, len(found), mailbox)
        for num in found:
            status, parts = conn.fetch(num, "(BODY.PEEK[])")
            if status != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            msg = message_from_bytes(parts[0][1], policy=policy.default)
            subject = str(msg.get("Subject", "")).strip()
            if subject.startswith(SUBJECT_PREFIX) or token not in subject:
                log.info("無視: 依頼メール自身、または合言葉が一致しない（件名: %s）", subject[:60])
                continue
            from_addr = parseaddr(str(msg.get("From", "")))[1].lower()
            if from_addr not in allowed:
                log.warning("承認者以外からの返信を無視しました: %s（承認者: %s）", from_addr, ", ".join(sorted(allowed)))
                continue
            if require_auth and not _authenticated(msg, from_addr, imap.username):
                results = " ".join(str(msg.get("Authentication-Results", "(なし)")).split())
                log.warning(
                    "送信元の認証（DMARC/DKIM）を確認できない返信を無視しました。差出人: %s / 認証結果: %s",
                    from_addr, results[:200],
                )
                continue
            body = _body_text(msg)
            result = parse_decision(body)
            if result is None:
                head = " / ".join(ln.strip() for ln in body.splitlines() if ln.strip())[:60]
                log.info("返信の冒頭から「OK/NG」を読み取れませんでした（無視します）。読み取った冒頭: %s", head or "(本文なし)")
                continue
            decision = Decision(result, parse_exclusions(body) if result == APPROVED else ())
            conn.store(num, "+FLAGS", "\\Seen")
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass
    return decision
