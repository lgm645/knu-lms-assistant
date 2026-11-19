from __future__ import annotations

import logging
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from playwright.sync_api import sync_playwright

from knu_lms_assistant.browser_session import BrowserSession
from knu_lms_assistant.errors import LoginRequiredError, StructureChangedError
from knu_lms_assistant.lms_navigator import LmsNavigator


class BrowserPageSelectionTests(unittest.TestCase):
    @staticmethod
    def page(url: str) -> MagicMock:
        page = MagicMock()
        page.url = url
        page.is_closed.return_value = False
        return page

    def test_blank_and_auth_popup_do_not_replace_canvas(self) -> None:
        canvas = self.page("https://canvas.knu.ac.kr/courses/12001")
        popup = self.page("about:blank")
        session = BrowserSession(Path("unused"), logging.getLogger())
        session.context = MagicMock(pages=[canvas, popup])
        session.page = canvas

        session._handle_page(popup)
        self.assertIs(session.current_page(), canvas)
        popup.url = "https://sso.knu.ac.kr/login"
        self.assertIs(session.current_page(), canvas)

        # The same initially blank popup can instead become a useful LCMS
        # player. It must remain available to the player's frame discovery.
        popup.url = "https://lcms.knu.ac.kr/player/42"
        self.assertIs(session.current_page(), popup)
        self.assertIs(session.current_lms_page(), canvas)

    def test_a_closing_auth_popup_does_not_hide_live_canvas(self) -> None:
        canvas = self.page("https://canvas.knu.ac.kr/")
        popup = self.page("https://sso.knu.ac.kr/")
        popup.is_closed.side_effect = RuntimeError("popup closing")
        session = BrowserSession(Path("unused"), logging.getLogger())
        session.context = MagicMock(pages=[canvas, popup])
        session.page = popup

        self.assertIs(session.current_page(), canvas)


class CanvasReadinessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:
            cls.playwright.stop()
            raise unittest.SkipTest(f"system Chrome unavailable: {type(exc).__name__}") from exc

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self) -> None:
        self.page = self.browser.new_page()
        self.page.route(
            "https://canvas.knu.ac.kr/**",
            lambda route: route.fulfill(content_type="text/html", body="<html><body></body></html>"),
        )
        self.page.goto("https://canvas.knu.ac.kr/")
        self.session = BrowserSession(Path("unused"), logging.getLogger())
        self.session.context = self.page.context
        self.session.page = self.page
        self.navigator = LmsNavigator(self.session, threading.Event())

    def tearDown(self) -> None:
        self.page.close()

    def test_redirect_and_delayed_shell_are_waited_in_one_action(self) -> None:
        self.page.route(
            "https://canvas.knu.ac.kr/login",
            lambda route: route.fulfill(
                content_type="text/html",
                body="<p>통합 로그인</p><script>setTimeout(() => location.href='/', 150)</script>",
            ),
        )
        self.page.route(
            "https://canvas.knu.ac.kr/",
            lambda route: route.fulfill(
                content_type="text/html",
                body="<script>setTimeout(() => document.body.innerHTML='<a id=global_nav_courses_link href=#>과목</a>', 300)</script>",
            ),
        )
        self.page.goto("https://canvas.knu.ac.kr/login")

        self.navigator.wait_until_logged_in(timeout_seconds=3)

        self.assertEqual(self.page.url, "https://canvas.knu.ac.kr/")
        self.assertTrue(self.page.locator("#global_nav_courses_link").is_visible())

    def test_authenticated_canvas_ignores_login_copy_in_embedded_frame(self) -> None:
        self.page.set_content(
            '<a id="global_nav_courses_link" href="#">과목</a>'
            '<iframe srcdoc="<p>통합 로그인</p>"></iframe>'
        )
        self.navigator.wait_until_logged_in(timeout_seconds=2)
        self.assertFalse(self.navigator.is_login_page())

    def test_transient_page_error_is_retried(self) -> None:
        self.page.set_content('<a id="global_nav_courses_link" href="#">과목</a>')
        original = self.session.current_lms_page
        calls = 0

        def reacquire():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("execution context was destroyed")
            return original()

        self.session.current_lms_page = reacquire
        self.navigator.wait_until_logged_in(timeout_seconds=2)
        self.assertGreater(calls, 2)

    def test_no_login_text_does_not_count_as_authenticated(self) -> None:
        self.page.set_content("<p>Loading...</p>")
        with self.assertRaisesRegex(StructureChangedError, "화면 로딩 제한시간"):
            self.navigator.wait_until_logged_in(timeout_seconds=0.3)

    def test_course_drawer_ignores_loading_video_frame_and_seek_bar(self) -> None:
        self.page.set_content('''
            <a id="global_nav_courses_link" aria-expanded="true">과목</a>
            <div role="dialog" aria-label="과목">
              <a href="/courses/1">신호및시스템 | 006 분반</a>
              <a href="/courses">모든 과목</a>
            </div>
            <div role="progressbar">영상 탐색 막대</div>
            <iframe srcdoc="<div aria-busy='true'>플레이어 로딩 중</div>"></iframe>
        ''')
        self.assertEqual(self.navigator.list_courses(timeout_seconds=3),
                         ["신호및시스템 | 006 분반"])

    def test_course_drawer_hydration_is_waited_without_second_toggle(self) -> None:
        self.page.set_content("""
            <a id="global_nav_courses_link" href="#" aria-expanded="false"
               onclick="event.preventDefault(); window.clicks=(window.clicks||0)+1;
               if(document.querySelector('#drawer')) {document.querySelector('#drawer').remove(); return;}
               this.setAttribute('aria-expanded','true');
               setTimeout(() => document.body.insertAdjacentHTML('beforeend',
               '<div id=drawer role=dialog aria-label=과목><a href=/courses/1>신호및시스템 | 006 분반</a><a href=/courses/2>신경망개론 | 001 분반</a><a href=/courses>모든 과목</a></div>'), 700)">과목</a>
        """)

        courses = self.navigator.list_courses(timeout_seconds=3)

        self.assertEqual(courses, ["신호및시스템 | 006 분반", "신경망개론 | 001 분반"])
        self.assertEqual(self.page.evaluate("window.clicks"), 1)
        self.assertEqual(self.navigator.list_courses(timeout_seconds=2), courses)
        self.assertEqual(self.page.evaluate("window.clicks"), 1)

    def test_course_drawer_timeout_is_not_reported_as_zero_courses(self) -> None:
        self.page.set_content("""
            <a id="global_nav_courses_link" aria-expanded="true" href="#">과목</a>
            <div role="dialog" aria-label="과목">불러오는 중</div>
        """)
        with self.assertRaisesRegex(StructureChangedError, "과목 목록이 아직"):
            self.navigator.list_courses(timeout_seconds=0.8)

    def test_course_navigation_ignores_visible_icon_only_link(self) -> None:
        self.page.set_content("""
            <a href="/profile" aria-label="계정" style="display:block;width:40px;height:40px">
              <svg width="24" height="24"><circle cx="12" cy="12" r="10" /></svg>
            </a>
            <a id="wanted-course" href="/courses/12001">신호및시스템 | 006 분반</a>
        """)

        target = self.navigator._find_course_link("신호및시스템 | 006 분반")

        self.assertIsNotNone(target)
        self.assertEqual(target.get_attribute("id"), "wanted-course")


if __name__ == "__main__":
    unittest.main()
