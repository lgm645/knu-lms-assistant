"""Offline regressions for the visible learning-progress row, not LMS traffic."""

from __future__ import annotations

import html
import logging
import queue
import threading

import pytest
from playwright.sync_api import Page, sync_playwright

from knu_lms_assistant.config import AppConfig
from knu_lms_assistant.controller import AutomationController
from knu_lms_assistant.errors import StructureChangedError
from knu_lms_assistant.lms_navigator import LmsNavigator
from knu_lms_assistant.models import Lesson
from knu_lms_assistant.retry_queue import AttendanceRetryPolicy, QueueItem, QueuePass


class _StaticBrowser:
    def __init__(self, page: Page) -> None:
        self._page = page

    def current_page(self) -> Page:
        return self._page


@pytest.fixture(scope="module")
def offline_browser():
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:
            pytest.skip(f"system Chrome headless unavailable: {type(exc).__name__}")
        yield browser
        browser.close()


@pytest.fixture
def attendance_page(offline_browser):
    context = offline_browser.new_context()
    # Intercept every HTTP request, including frame requests. No LMS is opened.
    context.route("**/*", lambda route: route.fulfill(
        status=200, content_type="text/html; charset=utf-8",
        body="<!doctype html><html lang='ko'><body></body></html>",
    ))
    page = context.new_page()
    page.goto("https://fixture.test/courses/42/modules/items/1")
    navigator = LmsNavigator(_StaticBrowser(page), threading.Event(),
                             readiness_timeout_seconds=2.0)
    yield page, navigator
    context.close()


def _row(status: str, *, extra: str = "", css: str = "unrelated-layout") -> str:
    return (
        f'<div class="{css}"><span>학습 진행 상태:</span>'
        '<span>26분 41초(100%)</span><span>완료</span>'
        f'{status}<button id="refresh">학습 상태 확인</button>{extra}</div>'
    )


@pytest.mark.parametrize("style_class", ["success", "attended", ""])
def test_explicit_attendance_badge_does_not_require_styling_class(attendance_page, style_class):
    page, navigator = attendance_page
    page.set_content(_row(
        f'<span class="xnca-progress-info-attendance-status {style_class}">출석</span>',
        css="xnca-progress-info-container",
    ))
    assert navigator.attendance_is_confirmed()


def test_custom_split_siblings_without_text_whitespace_are_status_values(attendance_page):
    page, navigator = attendance_page
    page.set_content(_row('<span class="vendor-v2-value"><b>출석</b></span>'))
    assert navigator.attendance_is_confirmed()


def test_hidden_first_marker_does_not_mask_visible_progress_row(attendance_page):
    page, navigator = attendance_page
    page.set_content('<div hidden>' + _row('<span>미결</span>') + '</div>'
                     + _row('<span>출석</span>'))
    assert navigator.attendance_is_confirmed()


def test_large_help_sibling_does_not_hide_actual_status(attendance_page):
    page, navigator = attendance_page
    page.set_content(_row('<span>출석</span>', extra=(
        '<p>학습 완료 후 출결현황에서 출석 처리상태를 확인하시기 바랍니다. '
        + '안내 문장입니다. ' * 60 + '</p>'
    )))
    assert navigator.attendance_is_confirmed()


def test_hidden_positive_badge_does_not_override_visible_negative(attendance_page):
    page, navigator = attendance_page
    page.set_content(_row(
        '<span style="display:none" class="xnca-progress-info-attendance-status attendance">출석</span>'
        '<span>미결</span>', css="xnca-progress-info-container",
    ))
    assert not navigator.attendance_is_confirmed()


def test_hidden_outer_frame_positive_status_is_not_current_attendance(attendance_page):
    page, navigator = attendance_page
    positive = _row('<span class="xnca-progress-info-attendance-status attendance">출석</span>',
                    css="xnca-progress-info-container")
    page.set_content('<div hidden><iframe srcdoc="' + html.escape(positive, quote=True)
                     + '"></iframe></div>' + _row('<span>미결</span>'))
    page.frame_locator('iframe').get_by_text('출석', exact=True).wait_for(state="attached")
    assert not navigator.attendance_is_confirmed()


@pytest.mark.parametrize("hidden", ['aria-hidden="true"', 'style="opacity:0"'])
def test_nonvisual_ancestor_status_is_ignored(attendance_page, hidden):
    page, navigator = attendance_page
    positive = _row('<span>출석</span>')
    page.set_content(f'<div {hidden}><iframe srcdoc="'
                     + html.escape(positive, quote=True) + '"></iframe></div>'
                     + _row('<span>미결</span>'))
    page.frame_locator('iframe').get_by_text('출석', exact=True).wait_for(state="attached")
    assert not navigator.attendance_is_confirmed()


def test_completion_and_full_percentage_alone_are_not_attendance(attendance_page):
    page, navigator = attendance_page
    page.set_content(_row('<span>-</span>'))
    assert not navigator.attendance_is_confirmed()


@pytest.mark.parametrize("status", ["미출석", "미결", "출석 불인정", "출석 미인정", "출석 예정"])
def test_negative_status_is_not_help_copy_attendance(attendance_page, status):
    page, navigator = attendance_page
    page.set_content(_row(f'<span>{status}</span>', extra=(
        '<p>학습 완료 후 출결현황에서 출석 처리상태를 확인하시기 바랍니다.</p>'
    )))
    assert not navigator.attendance_is_confirmed()


def test_help_copy_positive_word_is_not_status(attendance_page):
    page, navigator = attendance_page
    page.set_content(_row('<span>-</span>', extra=(
        '<p>학습 완료 후 출결현황에서 <span>출석</span> 처리상태를 확인하시기 바랍니다.</p>'
    )))
    assert not navigator.attendance_is_confirmed()


def test_conflicting_visible_progress_rows_fail_closed(attendance_page):
    page, navigator = attendance_page
    page.set_content(_row('<span>출석</span>') + _row('<span>미결</span>'))
    assert not navigator.attendance_is_confirmed()


def _delayed_status_page(page: Page) -> None:
    page.set_content(
        '<h2 id="title">5-1 첫 강의</h2>'
        + _row('<span id="attendance">미결</span>')
        + '<button id="next">다음</button>'
        + '''<script>
        window.refreshClicks = 0; window.nextClicks = 0;
        window.nextBeforeAttendance = false;
        document.querySelector('#refresh').onclick = () => {
          window.refreshClicks += 1;
          setTimeout(() => {
            document.querySelector('#attendance').textContent = '출석';
          }, 250);
        };
        document.querySelector('#next').onclick = () => {
          window.nextClicks += 1;
          window.nextBeforeAttendance = document.querySelector('#attendance').textContent !== '출석';
          document.querySelector('#title').textContent = '5-2 다음 강의';
          document.title = '5-2 다음 강의';
          history.pushState({}, '', '/courses/42/modules/items/2');
        };
        </script>'''
    )


def test_status_refresh_click_observes_delayed_dom_transition(attendance_page):
    page, navigator = attendance_page
    _delayed_status_page(page)
    messages = []
    navigator.log = messages.append
    assert not navigator.attendance_is_confirmed()
    navigator.click_attendance_check()
    assert navigator.wait_for_attendance(2.0)
    assert page.evaluate('window.refreshClicks') == 1
    assert page.evaluate('window.nextClicks') == 0
    assert any('버튼 클릭을 전달' in message for message in messages)
    assert '출석 상태 판독: 출석' in messages


def test_visible_controls_are_detected_after_hidden_copies_and_with_title(attendance_page):
    page, navigator = attendance_page
    page.set_content(
        '<button hidden>다음</button><button disabled>다음</button>'
        '<button id="next">› 다 음</button>'
        '<button hidden>학습 상태 확인</button>'
        '<button id="real-check" title="학습 상태 확인" onclick="window.checked=true">↻</button>'
    )
    assert navigator.has_next()
    navigator.click_attendance_check(timeout_seconds=2)
    assert page.evaluate('window.checked') is True


def test_attendance_in_a_different_lesson_cannot_confirm_the_previous_one(attendance_page):
    page, navigator = attendance_page
    other_url = page.url.replace('/items/1', '/items/2')
    expected = Lesson(lesson_id="two", course_name="테스트 과목", title="5-2 다음 강의", url=other_url)
    page.set_content(_row('<span>출석</span>'))
    assert navigator.attendance_is_confirmed()
    with pytest.raises(StructureChangedError, match="다른 강의"):
        navigator.wait_for_attendance(0, lesson=expected)


def test_real_controller_confirms_then_clicks_next_once(attendance_page):
    page, navigator = attendance_page
    _delayed_status_page(page)
    controller = object.__new__(AutomationController)
    controller.config = AppConfig(navigation_timeout_seconds=5, slow_network_grace_seconds=0)
    controller.events = queue.Queue()
    controller._stop = threading.Event()
    controller.logger = logging.getLogger("knu_lms_assistant.test.attendance_dom")
    current = Lesson(lesson_id="one", course_name="테스트 과목", title="5-1 첫 강의",
                     url=page.url, source_index=0, week=5, sequence=1)
    following = Lesson(lesson_id="two", course_name=current.course_name, title="5-2 다음 강의",
                       url="https://fixture.test/courses/42/modules/items/2",
                       source_index=1, week=5, sequence=2)

    assert controller._confirm_attendance(navigator, AttendanceRetryPolicy(max_retries=0, delay_seconds=0))
    assert page.evaluate('window.nextClicks') == 0
    assert controller._leave_or_advance(
        navigator, QueueItem(current, QueuePass.PRIMARY), QueueItem(following, QueuePass.PRIMARY),
    )
    assert page.evaluate('[window.refreshClicks, window.nextClicks, window.nextBeforeAttendance]') == [1, 1, False]
