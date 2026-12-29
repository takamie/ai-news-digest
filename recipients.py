from __future__ import annotations

import re
from typing import Iterable

# 簡易チェック。空白・引用符・区切り文字を含むものは弾く（ヘッダインジェクション対策を兼ねる）
_EMAIL_RE = re.compile(r"^[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[^@\s<>,;\"']+$")
_SPLIT_RE = re.compile(r"[,\s;]+")


def parse_recipients(raw: str | Iterable[str] | None) -> list[str]:
    """宛先文字列を検証してリストにする。

    カンマ・空白・セミコロン区切りの複数指定、および複数回の指定に対応する。
    重複（大文字小文字は区別しない）は先に現れたものを残す。不正なアドレスがあれば ValueError。
    """
    if raw is None:
        return []
    chunks = [raw] if isinstance(raw, str) else list(raw)
    addresses: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        for token in _SPLIT_RE.split(chunk.strip()):
            if not token:
                continue
            if not _EMAIL_RE.match(token):
                invalid.append(token)
            elif token.lower() not in seen:
                seen.add(token.lower())
                addresses.append(token)
    if invalid:
        raise ValueError("メールアドレスの形式が不正です: " + ", ".join(invalid))
    return addresses
