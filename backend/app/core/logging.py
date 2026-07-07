"""
Server logging configuration.

Redacts sensitive query parameters (e.g. Firebase `token=`) from uvicorn
access logs so credentials never appear in server output.
"""

from __future__ import annotations

import logging
import re


_TOKEN_RE = re.compile(r"token=[^&\s]+", re.IGNORECASE)


class TokenRedactionFilter(logging.Filter):
    """Redact ``token=...`` query parameters from log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Redact tokens embedded in log arguments (e.g. uvicorn access log
        # full_path query string).  We must NOT clear record.args because
        # uvicorn's AccessFormatter.unpacks it directly expecting 5 values
        # (client_addr, method, full_path, http_version, status_code).
        if record.args:
            record.args = tuple(
                _TOKEN_RE.sub("token=REDACTED", str(a)) if isinstance(a, str) else a
                for a in record.args
            )
        # Redact tokens in the message itself when there are no arguments
        # (the message is already the final formatted string, so redaction
        # is stable — nothing will re-format it).
        elif record.msg:
            record.msg = _TOKEN_RE.sub("token=REDACTED", str(record.msg))
        return True


def setup_logging() -> None:
    """Install token redaction on direct and propagated log records."""

    def install_filter(target: logging.Filterer) -> None:
        if not any(isinstance(item, TokenRedactionFilter) for item in target.filters):
            target.addFilter(TokenRedactionFilter())

    # Uvicorn access logger (logs HTTP/WebSocket request URLs including query string)
    install_filter(logging.getLogger("uvicorn.access"))

    # Logger filters do not run on records propagated from child loggers.
    # Root handlers see those records, so attach the filter there as well.
    root_logger = logging.getLogger()
    install_filter(root_logger)
    for handler in root_logger.handlers:
        install_filter(handler)
