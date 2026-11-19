from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from knu_lms_assistant.browser_session import BrowserSession


class BrowserSessionSecurityTests(unittest.TestCase):
    def test_persistent_chrome_enables_chromium_sandbox(self) -> None:
        page = MagicMock()
        page.is_closed.return_value = False
        context = MagicMock()
        context.pages = [page]

        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.return_value = context
        starter = MagicMock()
        starter.start.return_value = playwright

        with tempfile.TemporaryDirectory() as temporary, patch(
            "knu_lms_assistant.browser_session.sync_playwright",
            return_value=starter,
        ):
            session = BrowserSession(Path(temporary) / "profile", logging.getLogger())
            session.start()
            session.close()

        kwargs = playwright.chromium.launch_persistent_context.call_args.kwargs
        self.assertIs(kwargs["chromium_sandbox"], True)
        self.assertEqual(kwargs["ignore_default_args"], ["--mute-audio"])
        context.add_init_script.assert_called_once()


if __name__ == "__main__":
    unittest.main()
