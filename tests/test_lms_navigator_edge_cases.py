from __future__ import annotations

import re
import threading
import unittest

from playwright.sync_api import Browser, Page, Playwright, Route, sync_playwright

from knu_lms_assistant.lms_navigator import LmsNavigator, without_url_secrets
from knu_lms_assistant.models import AttendanceStatus


EDGE_HTML = """<!doctype html>
<html lang="ko">
  <body>
    <div class="week-container">
      <div class="vendor-specific-entry">
        <a href="/lessons/one">1-1 첫 강의</a><span>출석</span>
      </div>
      <div class="vendor-specific-entry">
        <a href="/lessons/two">1-2 둘째 강의</a><span>미출석</span>
      </div>
    </div>
    <div id="progress"><span>학습 진행 상태</span><strong>미결</strong> 완료</div>
  </body>
</html>
"""


class _StaticBrowser:
    def __init__(self, page: Page) -> None:
        self.page = page

    def current_page(self) -> Page:
        return self.page


class UrlCredentialRemovalTests(unittest.TestCase):
    def test_userinfo_credentials_are_removed_with_other_url_secrets(self) -> None:
        self.assertEqual(
            without_url_secrets(
                "https://student:plain-password@canvas.knu.ac.kr/lessons/1?token=x#y"
            ),
            "https://canvas.knu.ac.kr/lessons/1",
        )


class NavigatorDomBoundaryTests(unittest.TestCase):
    playwright: Playwright
    browser: Browser
    page: Page

    @classmethod
    def setUpClass(cls) -> None:
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:
            cls.playwright.stop()
            raise unittest.SkipTest(f"system Chrome headless unavailable: {exc}") from exc
        cls.page = cls.browser.new_page()
        cls.page.route(
            re.compile(r"^https://fixture\.test/.*"),
            lambda route: route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body=EDGE_HTML
            ),
        )
        cls.page.goto("https://fixture.test/course")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self) -> None:
        self.page.set_content(EDGE_HTML)
        self.navigator = LmsNavigator(  # type: ignore[arg-type]
            _StaticBrowser(self.page), threading.Event()
        )

    def test_status_text_is_scoped_to_each_vendor_specific_lesson_entry(self) -> None:
        lessons = self.navigator.collect_lessons("신호및시스템 | 006 분반")

        self.assertEqual(len(lessons), 2)
        self.assertEqual(
            [lesson.status for lesson in lessons],
            [AttendanceStatus.ATTENDED, AttendanceStatus.INCOMPLETE],
        )

    def test_mijyeol_status_is_not_overridden_by_a_nearby_completion_word(self) -> None:
        self.assertFalse(self.navigator.attendance_is_confirmed())

    def test_status_words_in_lesson_title_are_not_row_metadata(self) -> None:
        self.page.set_content(
            """<!doctype html><html><body>
            <div class="vendor-specific-entry">
              <a href="/lessons/title-words">1-1 출석 예정 실패 사례 분석</a>
              <span>-</span>
            </div>
            </body></html>"""
        )

        lessons = self.navigator.collect_lessons("신호및시스템 | 006 분반")

        self.assertEqual(len(lessons), 1)
        self.assertEqual(lessons[0].status, AttendanceStatus.INCOMPLETE)
        self.assertTrue(lessons[0].available)


if __name__ == "__main__":
    unittest.main()
