from __future__ import annotations

import logging
import queue
import threading
from unittest.mock import MagicMock

import pytest

from knu_lms_assistant.config import AppConfig
from knu_lms_assistant.controller import AutomationController
from knu_lms_assistant.errors import PlaybackStartError
from knu_lms_assistant.models import AttendanceStatus, Lesson


class _Navigator:
    def __init__(self, lesson: Lesson) -> None:
        self.lesson = lesson
        self.opened = 0
        self.navigation_calls = 0

    def prepare_lesson_list(self, course_name: str) -> list[Lesson]:
        return [self.lesson]

    def remember_watch_list(self, course_name: str, lessons: list[Lesson]) -> None:
        pass

    def wait_for_attendance(self, timeout_seconds: float, *, lesson: Lesson) -> bool:
        return False

    def open_lesson(self, lesson: Lesson) -> None:
        self.opened += 1

    def has_next(self) -> bool:
        self.navigation_calls += 1
        return True

    def click_next(self) -> None:
        self.navigation_calls += 1

    def has_finish(self) -> bool:
        self.navigation_calls += 1
        return False

    def go_to_lesson_list(self, course_name: str) -> None:
        self.navigation_calls += 1


class _FailingPlayer:
    def start(self, *, replay_if_ended: bool = True, on_wait=None) -> None:
        raise PlaybackStartError("재생 버튼을 자동으로 누르지 못했습니다.")


def _controller_without_worker() -> AutomationController:
    controller = object.__new__(AutomationController)
    controller.config = AppConfig()
    controller.events = queue.Queue()
    controller._stop = threading.Event()
    controller.logger = logging.getLogger("knu_lms_assistant.test.controller")
    return controller


def test_playback_start_failure_stays_on_current_lesson() -> None:
    lesson = Lesson(
        lesson_id="lesson-1",
        course_name="테스트 과목",
        title="1-1 첫 강의",
        url="https://fixture.test/lesson-1",
        source_index=0,
        week=1,
        sequence=1,
        status=AttendanceStatus.INCOMPLETE,
    )
    navigator = _Navigator(lesson)
    controller = _controller_without_worker()
    controller._fresh_lesson = lambda _navigator, _course, wanted: (wanted, [wanted])
    controller._video_player = lambda _browser, _lesson: _FailingPlayer()

    with pytest.raises(PlaybackStartError):
        controller._watch_course(navigator, MagicMock(), lesson.course_name)

    assert navigator.opened == 1
    assert navigator.navigation_calls == 0
