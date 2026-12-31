"""ログ・標準出力に出るメールアドレスを伏せる。

リポジトリを公開（Public）にすると、GitHub Actions の実行ログは誰でも読める。
GitHub は Secrets の値そのものは `***` に伏せるが、複数の宛先を並べた設定などでは
伏せきれないことがある。そこで、プログラム側でもメールアドレスを自動で伏せる。
"""
from __future__ import annotations

import logging
import re
import sys

_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.([A-Za-z]{2,})")


def mask_emails(text: str) -> str:
    """文中のメールアドレスを「t***@***.com」の形に置き換える（先頭1文字と末尾のドメイン種別だけ残す）。"""
    return _EMAIL_IN_TEXT.sub(lambda m: f"{m.group(0)[0]}***@***.{m.group(1)}", str(text))


class MaskingFormatter(logging.Formatter):
    """ログ1行（例外の内容を含む）を整形したあと、メールアドレスを伏せる。"""

    def format(self, record: logging.LogRecord) -> str:
        return mask_emails(super().format(record))


def setup_logging(level: int = logging.INFO) -> None:
    """ログを標準エラーに出す設定。メールアドレスは自動で伏せる。"""
    root = logging.getLogger()
    if not root.handlers:  # 既に設定済み（テストなど）なら、その設定を壊さない
        handler = logging.StreamHandler()
        handler.setFormatter(MaskingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    root.setLevel(level)


def run_masked(main) -> int:
    """main() を実行する。想定外の例外や終了メッセージに含まれるアドレスも伏せて出力する。"""
    try:
        return main()
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(mask_emails(exc.code), file=sys.stderr)
            return 1
        raise
    except Exception:  # noqa: BLE001 - 最後の砦。トレースバックを伏せて出す
        logging.getLogger(__name__).exception("想定外のエラーで停止しました")
        return 1
