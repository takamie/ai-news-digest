import io
import logging
import sys

from ai_news_digest.redact import MaskingFormatter, mask_emails, run_masked


def test_mask_single_and_multiple():
    assert mask_emails("宛先: taro.yamada@example.co.jp") == "宛先: t***@***.jp"
    out = mask_emails("a@x.com, b.c@mail.example.org に送信")
    assert "a@x.com" not in out and "b.c@mail" not in out
    assert out == "a***@***.com, b***@***.org に送信"


def test_text_without_address_is_unchanged():
    s = "RSS 17件を取得。#ab12cd34 は合言葉。2026-12-31"
    assert mask_emails(s) == s


def test_formatter_masks_message_and_traceback():
    fmt = MaskingFormatter("%(levelname)s %(message)s")
    try:
        raise ValueError("refused: secret.user@corp.example.com")
    except ValueError:
        rec = logging.LogRecord("t", logging.ERROR, __file__, 1, "送信先 %s", ("boss@corp.example.com",), sys.exc_info())
    text = fmt.format(rec)
    assert "boss@corp" not in text and "secret.user@corp" not in text
    assert "b***@***.com" in text and "s***@***.com" in text


def test_run_masked_masks_exit_message(capsys):
    def boom():
        raise SystemExit("不正なアドレス: bad.user@x.com")
    assert run_masked(boom) == 1
    err = capsys.readouterr().err
    assert "bad.user@x.com" not in err and "b***@***.com" in err


def test_run_masked_logs_unexpected_error(capsys):
    def boom():
        raise RuntimeError("SMTP refused alice@corp.example.com")
    # ログ設定が無い環境でも、アドレスが漏れないこと
    root = logging.getLogger()
    saved = root.handlers[:]
    root.handlers = []
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(MaskingFormatter("%(message)s"))
    root.addHandler(h)
    try:
        assert run_masked(boom) == 1
    finally:
        root.handlers = saved
    assert "alice@corp" not in buf.getvalue() and "a***@***.com" in buf.getvalue()


def test_run_masked_passes_exit_code():
    assert run_masked(lambda: 0) == 0
