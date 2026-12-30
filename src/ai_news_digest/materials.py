"""講義資料（materials/ フォルダ）から、講義トピック（スライドの見出し）を取り出す。

- 対応形式: PDF（各ページの1行目＝スライドの見出し）、.md/.txt（1行1トピック）
- AIには、見出しだけを渡す。講義資料の本文は、AIにも外部にも送らない。
- 毎回の実行でファイルのハッシュを前回と比べ、更新・追加・削除を検出する。
  変更がなければ、PDFを開き直さず、前回の抽出結果を使う。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

SUPPORTED_SUFFIXES = {".pdf", ".md", ".txt"}
MAX_TOPICS = 200
# トピックの抽出ルールを変えたら、この数字を上げる。ファイルが同じでも、前回の抽出結果を使い回さず、取り直す
EXTRACTOR_VERSION = "3"
MAX_TITLE_CHARS = 100

# 見出しとして意味のないもの（NFKC正規化・小文字化した文字列に対して判定）
_GENERIC_RE = re.compile(
    r"^(自己紹介|アジェンダ|目次|まとめ|付録|補足|最新動向|appendix|演習.*|次回予告|今日の(問い|構成)|"
    r"講座の進め方|前回の(復習|振り返り).*|クイズ.*|part ?\d+|\d{1,3}|第 ?\d+ ?回.*|"
    r"ai ?エンジニアリング(実践)?講座.*|塊 ?\d+.*|参考(文献|資料)|質問.*|q ?& ?a|"
    r"ありがとうございました.*|はじめに|おわりに)$",
    re.IGNORECASE,
)
_PAGE_NUMBER_PREFIX = re.compile(r"^\d+\s*/\s*\d+\s*")   # 「1/4 」のような章番号
_SUPPLEMENT_PREFIX = re.compile(r"^補足\s*[:：]\s*")
_BULLET_PREFIX = re.compile(r"^(?:#+|[-*・]|\d+[.)])\s*")
_KANJI_DIGITS = str.maketrans("一二三四五六七八九", "123456789")
_KEY_STRIP = re.compile(r"[\s:：、。,.()（）「」『』!！?？・\-–—/]+")


class _KeyValueStore(Protocol):
    def get_kv(self, key: str) -> str | None: ...
    def set_kv(self, key: str, value: str) -> None: ...


@dataclass(frozen=True)
class Materials:
    topics: list[str]
    fingerprint: str                      # 全ファイルの内容ハッシュをまとめたもの
    files: dict[str, str] = field(default_factory=dict)   # ファイル名 → sha256


@dataclass(frozen=True)
class MaterialsChange:
    first_time: bool = False
    added_files: list[str] = field(default_factory=list)
    updated_files: list[str] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)
    added_topics: list[str] = field(default_factory=list)
    removed_topics: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added_files or self.updated_files or self.removed_files)

    def describe(self, limit: int = 8) -> str:
        """承認依頼メールなどに載せる、更新内容の短い説明。変更がなければ空文字。"""
        if not self.changed:
            return ""
        parts = []
        if self.added_files:
            parts.append("追加されたファイル: " + "、".join(self.added_files))
        if self.updated_files:
            parts.append("更新されたファイル: " + "、".join(self.updated_files))
        if self.removed_files:
            parts.append("なくなったファイル: " + "、".join(self.removed_files))
        if self.added_topics:
            shown = "、".join(self.added_topics[:limit])
            more = f" ほか{len(self.added_topics) - limit}件" if len(self.added_topics) > limit else ""
            parts.append(f"新しく加わったトピック: {shown}{more}")
        return "\n".join(parts)


def clean_title(raw: str) -> str | None:
    """スライドの1行目を、トピック名に整える。意味のない見出しは None。"""
    title = re.sub(r"\s+", " ", raw.replace("\u3000", " ")).strip()
    title = _BULLET_PREFIX.sub("", title)
    title = _PAGE_NUMBER_PREFIX.sub("", title)
    title = _SUPPLEMENT_PREFIX.sub("", title).strip(" -–—")
    if len(title) < 3 or len(title) > MAX_TITLE_CHARS:   # 長すぎるものは、見出しでなく本文の可能性が高い
        return None
    if _GENERIC_RE.match(unicodedata.normalize("NFKC", title).lower()):
        return None
    return title


def _topic_key(title: str) -> str:
    return _KEY_STRIP.sub("", unicodedata.normalize("NFKC", title).lower())


def _natural_key(name: str) -> str:
    """「第一回」「第3回」のような表記を、数字として並べるためのキー。"""
    return unicodedata.normalize("NFKC", name).translate(_KANJI_DIGITS)


def _list_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    files = [p for p in root.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES]
    return sorted(files, key=lambda p: _natural_key(p.name))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _first_lines_from_pdf(path: Path) -> list[str]:
    from pypdf import PdfReader  # PDFを読むときだけ必要

    lines: list[str] = []
    for page in PdfReader(str(path)).pages:
        try:
            text = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - 壊れた1ページで全体を止めない
            continue
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        if first:
            lines.append(first)
    return lines


_SESSION_RE = re.compile(r"第\s*(\d+)\s*回")
TOPIC_SEP = "／"   # トピック名の中で、テーマとキーワードを区切る記号


def session_label(text: str) -> str | None:
    """「第一回　講義資料.pdf」「## 第3回」などから、「第1回」の形のラベルを取り出す。"""
    m = _SESSION_RE.search(_natural_key(text))
    return f"第{int(m.group(1))}回" if m else None


def _heading_theme(heading: str) -> str:
    """「## 第3回 AI エージェント」→「AI エージェント」。"""
    text = heading.lstrip("#").strip()
    m = _SESSION_RE.search(_natural_key(text))
    if not m:
        return ""
    # 位置は正規化後の文字列と元の文字列で同じ（全角数字は1文字のまま、漢数字も1文字）
    return text[m.end():].strip(" 　:：-–—")


def _lines_from_text(path: Path, default_label: str | None) -> list[tuple[str | None, str, str]]:
    """.md/.txt から (講義回, テーマ, 行) を取り出す。

    「## 第2回 基盤モデルの仕組み」のような見出しで、以降の行の講義回とテーマが切り替わる。
    それ以外の「#」見出しや「>」の引用行は、説明文として読み飛ばす。
    """
    label, theme = default_label, ""
    out: list[tuple[str | None, str, str]] = []
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = ln.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            found = session_label(stripped)
            if found:
                label, theme = found, _heading_theme(stripped)
            continue
        if stripped.startswith((">", "<!--", "※")):
            continue
        out.append((label, theme, stripped))
    return out


def with_label(label: str | None, title: str) -> str:
    """トピック名に講義回を付ける（例: 【第2回】サブエージェント）。すでに付いていれば、そのまま。"""
    return title if title.startswith("【") or not label else f"【{label}】{title}"


def extract_topics(files: list[Path]) -> list[str]:
    """ファイル群から、重複のないトピック名のリスト（出現順）を作る。

    各トピックは「【第N回】テーマ／キーワード」の形（テーマがなければ「【第N回】見出し」）。
    """
    topics: list[str] = []
    seen: set[str] = set()
    for path in files:
        default_label = session_label(path.name)
        try:
            if path.suffix.lower() == ".pdf":
                rows = [(default_label, "", ln) for ln in _first_lines_from_pdf(path)]
            else:
                rows = _lines_from_text(path, default_label)
        except Exception as exc:  # noqa: BLE001 - 読めないファイルは飛ばして続行
            log.warning("講義資料を読めませんでした: %s (%s)", path.name, exc)
            continue
        for label, theme, line in rows:
            title = clean_title(line)
            if title is None:
                continue
            # 「- 【第2回】xxx」のように書かれていれば、その講義回を使う
            m = re.match(r"^【(第\d+回)】\s*(.+)$", title)
            if m:
                label, theme, title = m.group(1), "", m.group(2)
            full = f"{theme}{TOPIC_SEP}{title}" if theme else title
            key = _topic_key(f"{label or ''}{full}")
            if key and key not in seen:
                seen.add(key)
                topics.append(with_label(label, full))
    return topics[:MAX_TOPICS]


_ASCII_LETTER = re.compile(r"[A-Za-z]")
_KATAKANA_ONLY = re.compile(r"^[ァ-ヶー]+$")


def topic_keywords(topics: list[str]) -> list[str]:
    """トピックのキーワード部分（「／」より後ろ）から、ニュース検索用のキーワードを取り出す。

    英字を含むもの（RAG、QLoRA、OWASP Top 10 など）と、長いカタカナ語（プロンプトインジェクション等）だけを使う。
    一般的な日本語の語句は、無関係な記事まで拾うので使わない。
    """
    out: list[str] = []
    for t in topics:
        if TOPIC_SEP not in t:
            continue
        kw = t.split(TOPIC_SEP, 1)[1].strip()
        if _ASCII_LETTER.search(kw) or (len(kw) >= 8 and _KATAKANA_ONLY.match(kw)):
            if kw not in out:
                out.append(kw)
    return out


def sync_materials(
    directory: str | Path,
    store: _KeyValueStore,
    *,
    persist: bool = True,
) -> tuple[Materials, MaterialsChange]:
    """講義資料を読み込み、前回からの変更を検出する（毎回の実行で呼ぶ）。

    persist=False（dry-run）のときは、状態を保存しない。
    """
    paths = _list_files(Path(directory))
    files = {p.name: _sha256(p) for p in paths}
    fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() if files else ""

    prev_files_raw = store.get_kv("materials_files")
    prev_topics_raw = store.get_kv("materials_topics")
    prev_files = json.loads(prev_files_raw) if prev_files_raw else None
    prev_topics = json.loads(prev_topics_raw) if prev_topics_raw else None

    rules_changed = store.get_kv("materials_extractor") != EXTRACTOR_VERSION
    if prev_files == files and prev_topics is not None and not rules_changed:
        topics = prev_topics            # 変更なし: PDFを開き直さず、前回の結果を使う
    else:
        topics = extract_topics(paths)
    if rules_changed and prev_topics is not None:
        prev_topics = topics            # 抽出ルールの変更によるトピック名の違いは、「資料の更新」として扱わない

    if prev_files is None:
        change = MaterialsChange(first_time=True)
    else:
        prev_set = set(prev_topics or [])
        change = MaterialsChange(
            added_files=[n for n in files if n not in prev_files],
            updated_files=[n for n in files if n in prev_files and files[n] != prev_files[n]],
            removed_files=[n for n in prev_files if n not in files],
            added_topics=[t for t in topics if t not in prev_set],
            removed_topics=[t for t in (prev_topics or []) if t not in set(topics)],
        )
    if change.changed:
        log.info("講義資料の更新を検出しました:\n%s", change.describe())
    elif files:
        log.info("講義資料: %dファイル / %dトピック（前回から変更なし）", len(files), len(topics))
    else:
        log.info("講義資料フォルダに、対象ファイルがありません（%s）", directory)

    if persist:
        store.set_kv("materials_files", json.dumps(files, ensure_ascii=False))
        store.set_kv("materials_topics", json.dumps(topics, ensure_ascii=False))
        store.set_kv("materials_extractor", EXTRACTOR_VERSION)
    return Materials(topics=topics, fingerprint=fingerprint, files=files), change
