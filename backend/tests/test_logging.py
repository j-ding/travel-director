import logging

from app.core.logging import JsonFormatter, Redactor


def test_redacts_configured_secrets_and_patterns():
    r = Redactor(["supersecretvalue123"])
    out = r("key supersecretvalue123 and Authorization: Bearer abc.def-123 and api_key=XYZ789&x=1 "
            "postgresql+psycopg://user:hunter22@db:5432/x")
    assert "supersecretvalue123" not in out
    assert "abc.def-123" not in out
    assert "XYZ789" not in out
    assert "hunter22" not in out
    assert "user:[REDACTED]@db" in out


def test_formatter_redacts_exceptions():
    fmt = JsonFormatter(Redactor(["tok_abcdef123456"]))
    try:
        raise RuntimeError("failed with tok_abcdef123456")
    except RuntimeError:
        import sys
        rec = logging.LogRecord("t", logging.ERROR, __file__, 1, "boom tok_abcdef123456", None, sys.exc_info())
    line = fmt.format(rec)
    assert "tok_abcdef123456" not in line and "[REDACTED]" in line
