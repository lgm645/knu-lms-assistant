from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from knu_lms_assistant.errors import LoginRequiredError, OperationStopped, StructureChangedError
from knu_lms_assistant.lms_navigator import LmsNavigator
from knu_lms_assistant.models import Lesson


@pytest.fixture
def rig(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    page = SimpleNamespace(url="https://canvas.knu.ac.kr/courses/old")
    page.wait_for_timeout = lambda milliseconds: setattr(clock, "now", clock.now + milliseconds / 1000)
    browser = SimpleNamespace(current_page=lambda: page, current_lms_page=lambda: page)
    stop = SimpleNamespace(is_set=lambda: False)
    navigator = LmsNavigator(browser, stop, readiness_timeout_seconds=120)
    monkeypatch.setattr("knu_lms_assistant.lms_navigator.time.monotonic", lambda: clock.now)
    navigator.is_login_page = lambda _page=None: False
    return clock, page, navigator, stop


def test_late_canvas_menu_does_not_end_login_action(rig):
    clock, _page, navigator, _stop = rig
    navigator._has_authenticated_shell = lambda _: clock.now >= 40
    navigator.wait_until_logged_in(timeout_seconds=120)
    assert 40.4 <= clock.now < 41


def test_loading_timeout_is_not_login_failure(rig):
    clock, _page, navigator, _stop = rig
    navigator._has_authenticated_shell = lambda _: False
    with pytest.raises(StructureChangedError, match="화면 로딩 제한시간"):
        navigator.wait_until_logged_in(timeout_seconds=2)
    assert clock.now == 2


def test_real_login_still_requires_user(rig):
    _clock, _page, navigator, _stop = rig
    navigator._has_authenticated_shell = lambda _: False
    navigator.is_login_page = lambda _: True
    with pytest.raises(LoginRequiredError):
        navigator.wait_until_logged_in(timeout_seconds=2)


def test_course_click_timeout_waits_for_destination_without_second_click(rig):
    clock, page, navigator, _stop = rig
    target = Mock()
    target.get_attribute.return_value = "/courses/new"
    target.click.side_effect = PlaywrightTimeoutError("navigation still loading")
    navigator._find_course_link = lambda _: target

    def menu(_labels):
        return clock.now >= 50

    navigator._has_named = menu
    original_wait = page.wait_for_timeout

    def wait(milliseconds):
        original_wait(milliseconds)
        if clock.now >= 40:
            page.url = "https://canvas.knu.ac.kr/courses/new"

    page.wait_for_timeout = wait
    navigator.open_course("테스트 과목")
    assert 50 <= clock.now < 51
    target.click.assert_called_once()


def test_course_list_receives_separate_budget_after_login(rig):
    clock, _page, navigator, _stop = rig
    navigator.wait_until_logged_in = lambda **_: setattr(clock, "now", 40)
    navigator._open_course_drawer = Mock(return_value=True)
    navigator._course_drawer_is_open = lambda: clock.now >= 45
    navigator._visible_course_names = lambda: ["테스트 | 001 분반"] if clock.now >= 55 else []
    navigator._loading_visible = lambda **_: False
    assert navigator.list_courses(timeout_seconds=20) == ["테스트 | 001 분반"]
    assert 55.75 <= clock.now < 60
    navigator._open_course_drawer.assert_called_once()


def test_loading_list_is_not_accepted_while_partial(rig):
    clock, _page, navigator, _stop = rig
    navigator._click_named = Mock(return_value=True)
    navigator._loading_visible = lambda: clock.now < 50
    navigator.collect_lessons = lambda course_name: [
        Lesson(lesson_id=str(index), course_name=course_name, title=f"1-{index} 강의", url="")
        for index in range(1, 2 if clock.now < 50 else 3)
    ]
    assert len(navigator._wait_lesson_list("테스트")) == 2
    assert 50.75 <= clock.now < 52
    navigator._click_named.assert_called_once()


def test_readiness_is_bounded_and_cancellable(rig):
    clock, _page, navigator, stop = rig
    assert not navigator._wait_ready(lambda: False, "테스트", timeout_seconds=2)
    assert clock.now == 2
    stop.is_set = lambda: clock.now >= 3
    with pytest.raises(OperationStopped):
        navigator._wait_ready(lambda: False, "테스트", timeout_seconds=120)
    assert 3 <= clock.now < 3.5
