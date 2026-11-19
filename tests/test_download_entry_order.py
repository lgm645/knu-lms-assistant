from __future__ import annotations

import logging
import queue
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from knu_lms_assistant.config import AppConfig
from knu_lms_assistant.controller import AutomationController
from knu_lms_assistant.downloader import DownloadResult
from knu_lms_assistant.errors import LoginRequiredError, PlaybackStartError
from knu_lms_assistant.models import AttendanceStatus, Lesson


def download_flow(monkeypatch: pytest.MonkeyPatch, count: int = 1) -> SimpleNamespace:
    """Observe controller ordering without touching a browser or an LMS account."""
    controller = object.__new__(AutomationController)
    controller.config = AppConfig()
    controller.events = queue.Queue()
    controller._stop = threading.Event()
    controller.logger = logging.getLogger("download-entry-order-test")
    lessons = [
        Lesson(
            lesson_id=str(index), course_name="신호및시스템", title=f"1-{index} 소개",
            url=f"https://canvas.knu.ac.kr/courses/1/modules/items/{index}",
            week=1, sequence=index, source_index=index - 1,
            duration_seconds=900.0,
        )
        for index in range(1, count + 1)
    ]
    page = MagicMock(name="lesson_list_and_player_page")
    browser = MagicMock()
    browser.current_page.return_value = page
    navigator = MagicMock()
    navigator.prepare_lesson_list.return_value = lessons
    controller._fresh_lesson = MagicMock(side_effect=lambda _nav, _course, wanted: (wanted, lessons))
    flow = SimpleNamespace(
        controller=controller, lessons=lessons, page=page, browser=browser,
        navigator=navigator, sequence=[], prompt_active=False, observer_active=False,
        current_id=None, players=[], handoff_options=[], restart_options=[], captured_pages=[],
        page_leave_allowed=False,
    )

    def make_player(_browser, lesson):
        flow.current_id = lesson.lesson_id
        player = MagicMock()
        player.launch_download.side_effect = lambda: flow.sequence.append(f"play:{lesson.lesson_id}") or 'clicked'
        player.pause.side_effect = lambda: flow.sequence.append(f"pause:{lesson.lesson_id}")
        flow.players.append(player)
        return player

    controller._video_player = make_player

    def open_lesson(lesson):
        assert flow.prompt_active, "Prompt handler must precede the first lesson load"
        assert flow.observer_active, "Request observer must precede the first lesson load"
        flow.sequence.append(f"open:{lesson.lesson_id}")

    navigator.open_lesson.side_effect = open_lesson
    def return_to_list(_course):
        assert flow.page_leave_allowed
        assert f"download:{flow.current_id}" in flow.sequence
        flow.sequence.append(f"list:{flow.current_id}")
    navigator.go_to_lesson_list.side_effect = return_to_list

    class PromptHandler:
        blocked_by_unknown_dialog = False
        handled_prompt_count = 0

        def __init__(
            self, selected_page, _log, *, allow_progress_handoff=False,
            restart_from_beginning=False,
        ):
            assert selected_page is page
            flow.handoff_options.append(allow_progress_handoff)
            flow.restart_options.append(restart_from_beginning)
            self.lesson_id = flow.current_id

        def __enter__(self):
            flow.prompt_active = True
            flow.sequence.append("prompts:job")
            return self

        def __exit__(self, *_args):
            flow.prompt_active = False

        def handle_pending(self):
            assert flow.prompt_active
            return False

        @contextmanager
        def allow_page_leave(self):
            assert flow.prompt_active
            flow.page_leave_allowed = True
            try:
                yield
            finally:
                flow.page_leave_allowed = False

    class Downloader:
        def __init__(self, *_args):
            self.lesson_id = flow.current_id

        def capture_and_download(
            self, selected_page, target, trigger, nudge, *, playback_cleanup, on_wait, **_kwargs
        ):
            assert flow.prompt_active
            assert _kwargs.get("expected_duration_seconds") == 900.0
            flow.captured_pages.append(selected_page)
            flow.observer_active = True
            flow.sequence.append(f"observe:{self.lesson_id}")
            cleaned = False
            try:
                trigger()
                nudge()
                on_wait()
                flow.sequence.append(f"verified:{self.lesson_id}")
                playback_cleanup()
                cleaned = True
                flow.sequence.append(f"download:{self.lesson_id}")
                return DownloadResult(path=target, bytes_written=100, total_bytes=100)
            except BaseException:
                if not cleaned:
                    playback_cleanup()
                raise
            finally:
                flow.observer_active = False

    monkeypatch.setattr("knu_lms_assistant.controller.ResumePromptHandler", PromptHandler)
    monkeypatch.setattr("knu_lms_assistant.controller.ObservedRequestDownloader", Downloader)
    def prepare(_course):
        assert flow.prompt_active, "Navigation must be covered before list preparation"
        return lessons
    navigator.prepare_lesson_list.side_effect = prepare
    return flow


def test_first_lesson_load_is_observed_once_without_reload(monkeypatch, tmp_path: Path) -> None:
    flow = download_flow(monkeypatch)
    flow.controller._download_course(flow.navigator, flow.browser, "신호및시스템", tmp_path)

    assert flow.sequence == [
        "prompts:job", "observe:1", "open:1", "play:1", "verified:1",
        "pause:1", "download:1", "list:1",
    ]
    flow.navigator.open_lesson.assert_called_once_with(flow.lessons[0])
    flow.page.reload.assert_not_called()
    assert flow.captured_pages == [flow.page]
    assert flow.handoff_options == [True]
    assert flow.restart_options == [True]


def test_previous_download_is_paused_and_left_before_next_lesson(monkeypatch, tmp_path: Path) -> None:
    flow = download_flow(monkeypatch, count=2)
    flow.controller._download_course(flow.navigator, flow.browser, "신호및시스템", tmp_path)

    assert flow.sequence == ["prompts:job"] + [
        f"{step}:{index}"
        for index in (1, 2)
        for step in ("observe", "open", "play", "verified", "pause", "download", "list")
    ]
    assert flow.navigator.open_lesson.call_count == 2
    assert flow.navigator.go_to_lesson_list.call_count == 2
    assert flow.restart_options == [True]
    flow.page.reload.assert_not_called()
    for player in flow.players:
        player.pause.assert_called_once()


@pytest.mark.parametrize("status", [AttendanceStatus.ATTENDED, AttendanceStatus.COMPLETED])
def test_completed_lesson_still_downloads_from_beginning(monkeypatch, tmp_path, status) -> None:
    flow = download_flow(monkeypatch)
    flow.lessons[0] = flow.lessons[0].with_status(status)

    flow.controller._download_course(flow.navigator, flow.browser, "신호및시스템", tmp_path)

    assert flow.restart_options == [True]
    assert flow.handoff_options == [True]
    flow.navigator.open_lesson.assert_called_once_with(flow.lessons[0])
    assert "download:1" in flow.sequence
    assert flow.sequence.index("verified:1") < flow.sequence.index("pause:1")
    assert flow.sequence.index("pause:1") < flow.sequence.index("download:1")


def test_login_failure_on_first_load_stops_without_opening_next(monkeypatch, tmp_path: Path) -> None:
    flow = download_flow(monkeypatch, count=2)

    def require_login(_lesson):
        assert flow.prompt_active and flow.observer_active
        raise LoginRequiredError("로그인이 만료되었습니다.")

    flow.navigator.open_lesson.side_effect = require_login
    with pytest.raises(LoginRequiredError):
        flow.controller._download_course(flow.navigator, flow.browser, "신호및시스템", tmp_path)

    flow.navigator.open_lesson.assert_called_once_with(flow.lessons[0])
    flow.navigator.go_to_lesson_list.assert_not_called()
    flow.players[0].start.assert_not_called()
    flow.players[0].pause.assert_called_once()
    assert not flow.observer_active and not flow.prompt_active
    assert not any(step.startswith("download:") for step in flow.sequence)


def test_unexpected_lesson_popup_stays_open_and_stops_queue(monkeypatch, tmp_path: Path) -> None:
    flow = download_flow(monkeypatch, count=2)
    popup = MagicMock(name="unexpected_lesson_popup")

    def open_popup(_lesson):
        assert flow.prompt_active and flow.observer_active
        flow.browser.current_page.return_value = popup

    flow.navigator.open_lesson.side_effect = open_popup
    with pytest.raises(PlaybackStartError, match="별도 창"):
        flow.controller._download_course(flow.navigator, flow.browser, "신호및시스템", tmp_path)

    flow.navigator.open_lesson.assert_called_once_with(flow.lessons[0])
    flow.navigator.go_to_lesson_list.assert_not_called()
    flow.players[0].start.assert_not_called()
    flow.players[0].pause.assert_called_once()
    assert flow.browser.current_page() is popup
    assert flow.captured_pages == [flow.page]
    popup.close.assert_not_called()
    popup.reload.assert_not_called()
    flow.page.reload.assert_not_called()
    assert not flow.observer_active and not flow.prompt_active
