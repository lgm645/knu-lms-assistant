from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit


LOGGER_NAME = "knu_lms_assistant"
_HANDLER_MARKER = "_knu_lms_assistant_file_handler"


def safe_url(value: str) -> str:
    """Remove query strings, fragments and user-info before a URL reaches a log."""
    try:
        parsed = urlsplit(value)
        if not parsed.scheme or not parsed.hostname:
            return "<local-or-invalid-url>"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{parsed.hostname}{port}{parsed.path}"
    except (TypeError, ValueError):
        return "<invalid-url>"


def configure_logging(log_dir: Path) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    expected_path = (log_dir / "assistant.log").resolve()

    # Other libraries or a previous, already-closed app instance can leave a
    # handler attached to this named logger. Such a handler must not prevent
    # the app from installing its own file handler for the current log_dir.
    for existing in list(logger.handlers):
        if not getattr(existing, _HANDLER_MARKER, False):
            continue
        stream = getattr(existing, "stream", None)
        existing_path = getattr(existing, "baseFilename", None)
        if (
            existing_path
            and Path(existing_path).resolve() == expected_path
            and stream is not None
            and not stream.closed
        ):
            logger.propagate = False
            return logger
        logger.removeHandler(existing)
        existing.close()

    handler = RotatingFileHandler(
        expected_path,
        maxBytes=1_000_000,
        backupCount=3,
        encoding="utf-8",
    )
    setattr(handler, _HANDLER_MARKER, True)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    logger.addHandler(handler)
    logger.propagate = False
    return logger
