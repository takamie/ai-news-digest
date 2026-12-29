from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .filtering import normalize_url
from .models import Article


class SeenStore:
    """配信済みURLを記録するSQLite。再配信の防止に使う。"""

    def __init__(self, path: str | Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS sent ("
            " url_key TEXT PRIMARY KEY,"
            " title TEXT,"
            " sent_at TEXT NOT NULL)"
        )
        # 承認待ちの下書き・講義資料のハッシュ・実行日など、小さな状態の置き場
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        self._conn.commit()

    def __enter__(self) -> "SeenStore":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    def get_kv(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_kv(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self._conn.commit()

    def delete_kv(self, key: str) -> None:
        self._conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        self._conn.commit()

    def filter_unseen(self, articles: Iterable[Article]) -> list[Article]:
        unseen: list[Article] = []
        for article in articles:
            row = self._conn.execute(
                "SELECT 1 FROM sent WHERE url_key = ?", (normalize_url(article.url),)
            ).fetchone()
            if row is None:
                unseen.append(article)
        return unseen

    def mark_sent(self, articles: Iterable[Article], now: datetime) -> None:
        stamp = now.astimezone(timezone.utc).isoformat()
        self._conn.executemany(
            "INSERT OR IGNORE INTO sent (url_key, title, sent_at) VALUES (?, ?, ?)",
            [(normalize_url(a.url), a.title, stamp) for a in articles],
        )
        self._conn.commit()

    def purge(self, retention_days: int, now: datetime) -> int:
        """retention_days より古い記録を削除し、削除件数を返す。"""
        threshold = (now.astimezone(timezone.utc) - timedelta(days=retention_days)).isoformat()
        cur = self._conn.execute("DELETE FROM sent WHERE sent_at < ?", (threshold,))
        self._conn.commit()
        return cur.rowcount
