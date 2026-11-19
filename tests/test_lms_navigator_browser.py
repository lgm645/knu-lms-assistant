from __future__ import annotations

import re
import threading
import unittest

from playwright.sync_api import Browser, Page, Playwright, Route, sync_playwright

from knu_lms_assistant.lms_navigator import (
    LmsNavigator,
    normalize_text,
    without_url_secrets,
)
from knu_lms_assistant.models import AttendanceStatus


COURSE_HTML = """<!doctype html>
<html lang="ko">
  <head><meta charset="utf-8"><title>Offline LMS fixture</title></head>
  <body>
    <table>
      <tbody>
        <tr>
          <td><a id="lesson-one" href="/lessons/one?access_token=top-secret#resume"> 1 - 1. 오티 </a></td>
          <td>1주차 1차시 출석 완료</td>
        </tr>
        <tr>
          <td><a href="/lessons/two?session=do-not-retain">1-3 신호의 소개</a></td>
          <td>1주차 3차시 미출석</td>
        </tr>
        <tr>
          <td><a href="/lessons/three#locked">2–1. 다음 주 강의</a></td>
          <td>2주차 1차시 예정 · 열람 전</td>
        </tr>
        <tr style="display:none">
          <td><a href="/lessons/hidden">9-9 숨겨진 강의</a></td>
          <td>미출석</td>
        </tr>
      </tbody>
    </table>
    <a href="/notice">강의 공지</a>
  </body>
</html>
"""


class _StaticBrowser:
    def __init__(self, page: Page) -> None:
        self._page = page

    def current_page(self) -> Page:
        return self._page


class TextNormalizationTests(unittest.TestCase):
    def test_normalize_text_collapses_all_whitespace(self) -> None:
        self.assertEqual(normalize_text("  신호\n및\t 시스템  "), "신호 및 시스템")
        self.assertEqual(normalize_text(None), "")

    def test_without_url_secrets_drops_query_and_fragment(self) -> None:
        url = "https://canvas.knu.ac.kr/courses/42/lessons/7?token=secret&x=1#resume"
        self.assertEqual(
            without_url_secrets(url),
            "https://canvas.knu.ac.kr/courses/42/lessons/7",
        )

    def test_without_url_secrets_fails_closed_for_malformed_ipv6(self) -> None:
        self.assertEqual(without_url_secrets("https://[broken/path?token=secret"), "")


class LessonCollectionInSystemChromeTests(unittest.TestCase):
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

        def fulfill_fixture(route: Route) -> None:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=COURSE_HTML)

        cls.page.route(re.compile(r"^https://fixture\.test/.*"), fulfill_fixture)
        cls.page.goto("https://fixture.test/course?browser_session=secret")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self) -> None:
        self.page.set_content(COURSE_HTML)
        # set_content retains the navigation URL, so relative lesson URLs still
        # resolve against the intercepted, wholly offline fixture origin.
        self.navigator = LmsNavigator(  # type: ignore[arg-type]
            _StaticBrowser(self.page), threading.Event()
        )

    def test_collects_visible_lessons_in_dom_order_with_status_and_access(self) -> None:
        lessons = self.navigator.collect_lessons("신호및시스템 | 006 분반")

        self.assertEqual(
            [lesson.title for lesson in lessons],
            ["1-1 오티", "1-3 신호의 소개", "2-1 다음 주 강의"],
        )
        self.assertEqual([lesson.source_index for lesson in lessons], [0, 1, 2])
        self.assertEqual(
            [lesson.status for lesson in lessons],
            [
                AttendanceStatus.ATTENDED,
                AttendanceStatus.INCOMPLETE,
                AttendanceStatus.SCHEDULED,
            ],
        )
        self.assertEqual([lesson.available for lesson in lessons], [True, True, False])
        self.assertEqual([lesson.downloadable for lesson in lessons], [True, True, False])
        self.assertEqual(
            [lesson.url for lesson in lessons],
            [
                "https://fixture.test/lessons/one?access_token=top-secret#resume",
                "https://fixture.test/lessons/two?session=do-not-retain",
                "https://fixture.test/lessons/three#locked",
            ],
        )

    def test_lesson_identifier_does_not_retain_query_or_fragment_secrets(self) -> None:
        first = self.navigator.collect_lessons("신호및시스템 | 006 분반")
        first_ids = [lesson.lesson_id for lesson in first]

        self.page.locator("#lesson-one").evaluate(
            "element => element.href = '/lessons/one?access_token=a-different-secret#other'"
        )
        second = self.navigator.collect_lessons("신호및시스템 | 006 분반")

        self.assertEqual([lesson.lesson_id for lesson in second], first_ids)
        self.assertNotIn("secret", "".join(first_ids).casefold())

    def test_attendance_badge_is_read_when_inline_text_has_no_spaces(self) -> None:
        self.page.set_content(
            """<!doctype html><html lang="ko"><body>
            <div class="xnca-progress-info-container"><span class="xnca-progress-info-text">학습 진행 상태:</span><span><i></i><span class="xnca-progress-info-text submitted">완료</span></span><span class="xnca-progress-info-attendance-status attendance">출석</span><button class="xnca-progress-info-refresh_button"><i></i><span>학습 상태 확인</span></button></div>
            </body></html>"""
        )

        self.assertTrue(self.navigator.attendance_is_confirmed())

    def test_nonattendance_badge_wins_over_attendance_help_copy(self) -> None:
        self.page.set_content(
            """<!doctype html><html lang="ko"><body>
            <div class="xnca-progress-info-container"><span class="xnca-progress-info-text">학습 진행 상태:</span><span class="xnca-progress-info-text">미완료</span><span class="xnca-progress-info-attendance-status none">미출석</span><button class="xnca-progress-info-refresh_button"><span>학습 상태 확인</span></button></div>
            <p>학습 완료 후 출결현황에서 출석 처리상태를 확인하시기 바랍니다.</p>
            </body></html>"""
        )

        self.assertFalse(self.navigator.attendance_is_confirmed())

    def test_wait_for_attendance_observes_async_badge_change(self) -> None:
        self.page.set_content(
            """<!doctype html><html lang="ko"><body>
            <div class="xnca-progress-info-container"><span class="xnca-progress-info-text">학습 진행 상태:</span><span id="completion" class="xnca-progress-info-text">미완료</span><span id="attendance" class="xnca-progress-info-attendance-status none">미출석</span><button class="xnca-progress-info-refresh_button" onclick="setTimeout(() => { document.querySelector('#completion').textContent = '완료'; const badge = document.querySelector('#attendance'); badge.className = 'xnca-progress-info-attendance-status attendance'; badge.textContent = '출석'; }, 700)"><i></i><span>학습 상태 확인</span></button></div>
            <p>학습 완료 후 출결현황에서 출석 처리상태를 확인하시기 바랍니다.</p>
            </body></html>"""
        )

        self.navigator.click_attendance_check()

        self.assertTrue(self.navigator.wait_for_attendance(2.0))


if __name__ == "__main__":
    unittest.main()
