"""Keep the real DOM parser, Lesson validation and navigation wired together."""
import json
import threading
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import MagicMock

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.errors import StructureChangedError
from knu_lms_assistant.lms_navigator import LmsNavigator
from knu_lms_assistant.models import Lesson
from test_controller_playback_failure import _controller_without_worker


COURSES = {"a": "신호및시스템 | 006 분반", "b": "다른 과목 | 001 분반"}


def page_html(url):
    path = urlsplit(url).path
    if path == "/":
        return "".join(f'<a href="/courses/{key}">{name}</a>' for key, name in COURSES.items())
    key = path.split("/")[2]
    prefix = f'<h1>{COURSES[key]}</h1><a href="/courses/{key}/room">강의실</a>'
    if path.endswith("/room"):
        rows = "".join(
            f'<tr><td><a href="/courses/{key}/lesson/{number}">1-{number} 강의 {key}</a></td>'
            '<td>미결 | 12:30</td></tr>' for number in (1, 2)
        )
        table = json.dumps(f"<table>{rows}</table>", ensure_ascii=False)
        return prefix + '<main id="list" aria-busy="true">로딩 중</main>' + (
            f'<script>setTimeout(() => {{const list=document.querySelector("#list"); '
            f'list.innerHTML={table}; list.setAttribute("aria-busy","false");}}, 200);</script>'
        )
    if "/lesson/" in path:
        number = path.rsplit("/", 1)[1]
        return prefix + f'<h2>1-{number} 강의 {key}</h2>' + (
            f'<a href="/courses/{key}/room">목록으로 이동</a>'
            f'<a href="/courses/{key}/room">학습 종료</a>'
        )
    return prefix


@pytest.fixture(scope="module")
def chrome():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        yield browser
        browser.close()


@pytest.fixture
def site(chrome):
    context = chrome.new_context()
    # All browser requests are served in memory. No school account or server.
    context.route("**/*", lambda route: route.fulfill(
        content_type="text/html; charset=utf-8", body=page_html(route.request.url)))
    page = context.new_page()
    page.goto("https://fixture.test/")
    browser = SimpleNamespace(current_page=lambda: page)
    navigator = LmsNavigator(browser, threading.Event(), readiness_timeout_seconds=5)
    yield page, browser, navigator
    context.close()


def test_prepare_creates_real_lessons_and_switches_course(site):
    page, _browser, navigator = site
    for key, course_name in COURSES.items():
        page.goto("https://fixture.test/")
        lessons = navigator.prepare_lesson_list(course_name)
        assert len(lessons) == 2
        assert all(isinstance(lesson, Lesson) and lesson.course_name == course_name for lesson in lessons)
        assert all(f"/courses/{key}/lesson/" in lesson.url for lesson in lessons)


def test_return_from_lesson_and_finish_preserve_course(site):
    _page, _browser, navigator = site
    course = COURSES["a"]
    lessons = navigator.prepare_lesson_list(course)
    navigator.go_to_lesson_list(course)  # Already on the list.
    navigator.open_lesson(lessons[0])
    navigator.go_to_lesson_list(course)  # Back from the player page.
    navigator.open_lesson(lessons[1])
    navigator.click_finish(course)       # Last lesson -> list.
    assert [lesson.course_name for lesson in navigator.collect_lessons(course)] == [course, course]


def test_auto_watch_reaches_player_with_real_navigation_and_models(site):
    _page, browser, navigator = site
    controller = _controller_without_worker()
    player = MagicMock()
    controller._video_player = lambda *_: player
    controller._confirm_attendance = MagicMock(return_value=True)
    controller._watch_course(navigator, browser, COURSES["a"])
    assert player.start.call_count == 2
    assert player.wait_until_ended.call_count == 2
    assert controller._confirm_attendance.call_count == 2


def test_course_selection_uses_visible_tray_link_instead_of_covered_dashboard_link(site):
    page, browser, navigator = site
    browser.lms_hosts = {"fixture.test"}
    course = COURSES["a"]
    page.route("https://fixture.test/", lambda route: route.fulfill(
        content_type="text/html; charset=utf-8", body=f"""
        <button id="global_nav_courses_link" onclick="
            document.querySelector('dialog').showModal();
            document.querySelector('main').setAttribute('aria-hidden', 'true');">과목</button>
        <main><a href="/courses/a">{course}</a></main>
        <dialog aria-label="과목 트레이">
            <button onclick="this.parentElement.close()">닫기</button>
            <a href="/courses/a">{course}</a>
        </dialog>
        """))
    page.reload()

    assert navigator.list_courses() == [course]
    assert page.get_by_role("dialog").is_visible()
    assert len(navigator.prepare_lesson_list(course)) == 2
    assert page.url == "https://fixture.test/courses/a/room"
    assert not page.get_by_role("dialog").is_visible()


def test_auto_watch_reads_only_video_in_week_14_with_an_unnumbered_title(site):
    page, browser, navigator = site
    course = COURSES["a"]
    title = "lecture20_Retrieval Augmented Generation"

    def row(kind, name, path):
        return f"""<div class="xnmb-module_item-wrapper">
            <i class="xnmb-module_item-icon {kind}"></i>
            <a class="xnmb-module_item-left-title link" href="{path}" target="_parent"
               onclick="sessionStorage.setItem('openedLesson', this.href)">{name}</a>
            <p class="xnlal-attendance-list-item-meta_data-lecture_periods">
              <span class="xnlal-attendance-list-item-meta_data-lecture_periods-lock_at">종료 오후 11:59</span><span>44:49</span>
            </p>
            <span class="xnmb-module_item-meta_data-lesson_periods-week">14주차</span><span class="xnmb-module_item-meta_data-lesson_periods-lesson">1차시</span>
            <span>12/1 (화)</span><span>-</span>
        </div>"""

    weeks = "".join(f"<h3>{week}주차</h3>" for week in range(1, 15))
    room = weeks + row("assignment", "보강 과제", "/assignment") + row("movie", title, "../lesson/14")
    responses = {
        "**/courses/a/room": '<iframe src="/courses/a/module/list"></iframe>',
        "**/courses/a/module/list": room,
        "**/courses/a/lesson/14": (
            f'<h1>{title}</h1><video width="320" height="180"></video>'
            '<a href="/courses/a/room">목록으로 이동</a>'
        ),
    }
    for route_pattern in responses:
        page.route(route_pattern, lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body=responses["**" + urlsplit(route.request.url).path],
        ))

    lessons = navigator.prepare_lesson_list(course)
    assert [(x.title, x.week, x.sequence, x.duration_seconds) for x in lessons] == [
        (f"14-1 {title}", 14, 1, 2689)
    ]
    assert lessons[0].url == "https://fixture.test/courses/a/lesson/14"
    page.goto("https://fixture.test/")

    controller = _controller_without_worker()
    player = MagicMock()
    controller._video_player = lambda *_: player
    controller._confirm_attendance = MagicMock(return_value=True)
    controller._watch_course(navigator, browser, course)

    assert page.url == "https://fixture.test/courses/a/room"
    assert page.evaluate("sessionStorage.getItem('openedLesson')") == lessons[0].url
    player.start.assert_called_once()


@pytest.mark.parametrize("method", ["prepare_lesson_list", "open_lecture_room", "collect_lessons",
                                   "_wait_lesson_list", "go_to_lesson_list", "click_finish"])
def test_blank_course_fails_before_browser_actions(method):
    browser = MagicMock()
    navigator = LmsNavigator(browser, threading.Event())
    with pytest.raises(StructureChangedError, match="과목명이 없어"):
        getattr(navigator, method)("  ")
    browser.current_page.assert_not_called()


def test_lesson_model_still_rejects_empty_course():
    with pytest.raises(ValueError, match="course_name must not be empty"):
        Lesson(lesson_id="one", course_name="", title="1-1 강의", url="")
