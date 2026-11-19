from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from knu_lms_assistant.logging_utils import (
    LOGGER_NAME,
    _HANDLER_MARKER,
    configure_logging,
)


class ConfigureLoggingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger(LOGGER_NAME)
        self.original_handlers = list(self.logger.handlers)
        for handler in self.original_handlers:
            self.logger.removeHandler(handler)

    def tearDown(self) -> None:
        for handler in list(self.logger.handlers):
            self.logger.removeHandler(handler)
            handler.close()
        for handler in self.original_handlers:
            self.logger.addHandler(handler)

    def _managed_handlers(self) -> list[logging.Handler]:
        return [
            handler
            for handler in self.logger.handlers
            if getattr(handler, _HANDLER_MARKER, False)
        ]

    def _close_managed_handlers(self) -> None:
        for handler in self._managed_handlers():
            self.logger.removeHandler(handler)
            handler.close()

    def test_arbitrary_handler_does_not_block_current_log_file(self) -> None:
        self.logger.addHandler(logging.NullHandler())
        with tempfile.TemporaryDirectory() as temporary:
            try:
                log_dir = Path(temporary) / "logs"
                logger = configure_logging(log_dir)
                logger.info("current-session-entry")
                for handler in self._managed_handlers():
                    handler.flush()

                self.assertEqual(len(self._managed_handlers()), 1)
                self.assertIn(
                    "current-session-entry",
                    (log_dir / "assistant.log").read_text(encoding="utf-8"),
                )
            finally:
                self._close_managed_handlers()

    def test_closed_managed_handler_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            try:
                log_dir = Path(temporary) / "logs"
                configure_logging(log_dir)
                stale = self._managed_handlers()[0]
                stale.close()

                logger = configure_logging(log_dir)
                replacement = self._managed_handlers()[0]
                logger.info("replacement-entry")
                replacement.flush()

                self.assertIsNot(replacement, stale)
                self.assertIn(
                    "replacement-entry",
                    (log_dir / "assistant.log").read_text(encoding="utf-8"),
                )
            finally:
                self._close_managed_handlers()


if __name__ == "__main__":
    unittest.main()
