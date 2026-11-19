from __future__ import annotations

import logging
import queue
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from knu_lms_assistant.config import AppConfig
from knu_lms_assistant.controller import AutomationController
from knu_lms_assistant.downloader import DownloadResult
from knu_lms_assistant.errors import LoginRequiredError, PlaybackStartError
from knu_lms_assistant.events import Command, CommandName, EventKind
from knu_lms_assistant.models import Lesson


def controller_without_worker() -> AutomationController:
    controller = object.__new__(AutomationController)
    controller.config = AppConfig()
    controller.events = queue.Queue()
    controller._stop = threading.Event()
    controller.logger = logging.getLogger("workflow-test")
    return controller


def test_course_load_waits_for_login_before_reading_links() -> None:
    controller = controller_without_worker()
    browser = MagicMock()
    browser.current_page.return_value.url = "https://canvas.knu.ac.kr/"
    sequence: list[str] = []
    with patch("knu_lms_assistant.controller.LmsNavigator") as factory:
        navigator = factory.return_value
        navigator.wait_until_logged_in.side_effect = lambda **_kwargs: sequence.append("ready")
        navigator.list_courses.side_effect = lambda **_kwargs: (
            sequence.append("courses") or ["신호및시스템 | 006 분반"]
        )
        controller._run_command(browser, Command(CommandName.LOAD_COURSES))
    assert sequence == ["ready", "courses"]
    events = list(controller.events.queue)
    assert events[-1].kind is EventKind.COURSES
    assert events[-1].payload["courses"] == ["신호및시스템 | 006 분반"]


@pytest.mark.parametrize("command", [CommandName.LOAD_COURSES, CommandName.DOWNLOAD])
def test_login_timeout_does_not_start_course_work(command: CommandName) -> None:
    controller = controller_without_worker()
    browser = MagicMock()
    browser.current_page.return_value.url = "https://canvas.knu.ac.kr/login"
    controller._download_course = MagicMock()
    with patch("knu_lms_assistant.controller.LmsNavigator") as factory:
        navigator = factory.return_value
        navigator.wait_until_logged_in.side_effect = LoginRequiredError("로그인 대기 종료")
        with pytest.raises(LoginRequiredError):
            controller._run_command(browser, Command(command))
        navigator.list_courses.assert_not_called()
    controller._download_course.assert_not_called()


def test_download_keeps_intro_playing_until_main_media_is_verified(tmp_path: Path) -> None:
    """Exercise controller callbacks, not just the downloader cleanup API."""
    controller = controller_without_worker()
    browser = MagicMock()
    lesson = Lesson(
        lesson_id="one", course_name="신호및시스템", title="1-1 소개",
        url="https://canvas.knu.ac.kr/courses/1/modules/items/1",
        week=1, sequence=1, source_index=0,
    )
    navigator = MagicMock()
    navigator.prepare_lesson_list.return_value = [lesson]
    controller._fresh_lesson = lambda *_args: (lesson, [lesson])
    player = MagicMock()
    sequence: list[str] = []
    player.start.side_effect = lambda **_kwargs: sequence.append("intro_started")
    player.pause.side_effect = lambda: sequence.append("paused")
    controller._video_player = lambda *_args: player

    def capture(_page, target, trigger, nudge, *, playback_cleanup, on_wait, **_kwargs):
        navigator.open_lesson.assert_not_called()
        trigger()
        navigator.open_lesson.assert_called_once_with(lesson)
        nudge()
        assert callable(on_wait)
        assert player.start.call_args.kwargs["on_wait"] == on_wait
        on_wait()
        assert sequence == ["intro_started"], "Intro must not be paused by nudge"
        sequence.append("main_verified")
        playback_cleanup()
        sequence.append("download")
        return DownloadResult(
            path=target, bytes_written=100, total_bytes=100, message="fixture"
        )

    with patch("knu_lms_assistant.controller.ObservedRequestDownloader") as factory:
        factory.return_value.capture_and_download.side_effect = capture
        controller._download_course(navigator, browser, lesson.course_name, tmp_path)
    assert sequence == ["intro_started", "main_verified", "paused", "download"]
    navigator.go_to_lesson_list.assert_called_once_with(lesson.course_name)
    browser.current_page.return_value.reload.assert_not_called()


def test_existing_download_does_not_open_or_reload_lesson(tmp_path: Path) -> None:
    controller = controller_without_worker()
    browser, navigator, player = MagicMock(), MagicMock(), MagicMock()
    lesson = Lesson(
        lesson_id="one", course_name="신호및시스템", title="1-1 소개",
        url="https://fixture.test/lesson", week=1, sequence=1, source_index=0,
    )
    navigator.prepare_lesson_list.return_value = [lesson]
    controller._fresh_lesson = lambda *_args: (lesson, [lesson])
    controller._video_player = lambda *_args: player
    with patch("knu_lms_assistant.controller.ObservedRequestDownloader") as factory:
        def skip(_page, target, _trigger, _nudge, **_kwargs):
            return DownloadResult(target, 100, 100, skipped=True)
        factory.return_value.capture_and_download.side_effect = skip
        controller._download_course(navigator, browser, lesson.course_name, tmp_path)
    navigator.open_lesson.assert_not_called()
    navigator.go_to_lesson_list.assert_not_called()
    player.start.assert_not_called()
    player.pause.assert_not_called()
    browser.current_page.return_value.reload.assert_not_called()


def test_download_unknown_popup_stops_without_skipping_lessons(tmp_path: Path) -> None:
    controller = controller_without_worker()
    browser = MagicMock()
    lesson = Lesson(
        lesson_id="one", course_name="신호및시스템", title="1-1 소개",
        url="https://fixture.test/lesson", week=1, sequence=1, source_index=0,
    )
    navigator = MagicMock()
    navigator.prepare_lesson_list.return_value = [lesson]
    controller._fresh_lesson = lambda *_args: (lesson, [lesson])
    player = MagicMock()
    controller._video_player = lambda *_args: player

    with patch("knu_lms_assistant.controller.ResumePromptHandler") as prompt_factory, patch(
        "knu_lms_assistant.controller.ObservedRequestDownloader"
    ) as downloader_factory:
        prompts = prompt_factory.return_value.__enter__.return_value
        prompts.blocked_by_unknown_dialog = True
        prompts.handle_pending.side_effect = PlaybackStartError("확인창을 직접 확인하세요")

        def capture(_page, _target, _trigger, _nudge, *, on_wait, playback_cleanup, **_kwargs):
            try:
                on_wait()
            finally:
                playback_cleanup()

        downloader_factory.return_value.capture_and_download.side_effect = capture
        with pytest.raises(PlaybackStartError):
            controller._download_course(navigator, browser, lesson.course_name, tmp_path)
        prompt_factory.return_value.__exit__.assert_called_once()
        assert prompt_factory.call_args.kwargs["restart_from_beginning"] is True

    player.pause.assert_not_called()  # Native dialog blocks DOM calls.
    navigator.go_to_lesson_list.assert_not_called()


def test_auto_watch_keeps_resume_policy_and_prioritizes_progress_session() -> None:
    """Download's restart policy must never leak into normal attended viewing."""
    controller = controller_without_worker()
    browser, navigator, player = MagicMock(), MagicMock(), MagicMock()
    lesson = Lesson(
        lesson_id="one", course_name="신호및시스템", title="1-1 소개",
        url="https://fixture.test/lesson", week=1, sequence=1, source_index=0,
    )
    navigator.prepare_lesson_list.return_value = [lesson]
    controller._fresh_lesson = lambda *_args: (lesson, [lesson])
    controller._video_player = lambda *_args: player
    controller._confirm_attendance = MagicMock(return_value=True)
    controller._safe_leave_or_advance = MagicMock(return_value=False)

    with patch("knu_lms_assistant.controller.ResumePromptHandler") as prompt_factory:
        prompts = prompt_factory.return_value.__enter__.return_value
        controller._watch_course(navigator, browser, lesson.course_name)

        prompt_factory.assert_called_once()
        assert prompt_factory.call_args.kwargs.get("restart_from_beginning", False) is False
        assert prompt_factory.call_args.kwargs["allow_progress_handoff"] is True
        prompts.allow_page_leave.assert_called_once()
        assert player.start.call_args.kwargs["on_wait"] == prompts.handle_pending
        assert player.wait_until_ended.call_args.kwargs["on_wait"] == prompts.handle_pending
    controller._confirm_attendance.assert_called_once()


@pytest.mark.parametrize("mode", ["watch", "download"])
def test_leave_scope_covers_whole_workflow_and_restores_on_failure(mode, tmp_path):
    controller = controller_without_worker()
    browser, navigator = MagicMock(), MagicMock()
    previous_wait = navigator.on_wait
    with patch("knu_lms_assistant.controller.ResumePromptHandler") as factory:
        prompts = factory.return_value.__enter__.return_value
        workflow_name = "_" + mode + "_course_with_prompts"
        def workflow(*_args):
            prompts.allow_page_leave.return_value.__enter__.assert_called_once()
            assert navigator.on_wait is prompts.handle_pending
            raise PlaybackStartError("Unknown confirmation")
        setattr(controller, workflow_name, MagicMock(side_effect=workflow))
        with pytest.raises(PlaybackStartError):
            if mode == "watch":
                controller._watch_course(navigator, browser, "신호및시스템")
            else:
                controller._download_course(navigator, browser, "신호및시스템", tmp_path)
        prompts.allow_page_leave.return_value.__exit__.assert_called_once()
        factory.return_value.__exit__.assert_called_once()
        assert navigator.on_wait is previous_wait


def test_unknown_dialog_during_next_is_not_swallowed_as_navigation_failure():
    controller = controller_without_worker()
    controller._leave_or_advance = MagicMock(side_effect=PlaybackStartError("Unknown dialog"))
    with pytest.raises(PlaybackStartError):
        controller._safe_leave_or_advance(MagicMock(), MagicMock(), MagicMock())
