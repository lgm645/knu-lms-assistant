from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from knu_lms_assistant import config as config_module
from knu_lms_assistant.config import AppConfig
from knu_lms_assistant.controller import AutomationController
from knu_lms_assistant.events import Command, CommandName
from knu_lms_assistant.models import AttendanceStatus, Lesson
from test_controller_playback_failure import _controller_without_worker


def test_existing_settings_get_network_grace(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "local_app_data_dir", lambda: tmp_path)
    (tmp_path / "settings.json").write_text(json.dumps({
        "navigation_timeout_seconds": 30,
        "media_request_timeout_seconds": 30,
        "course_name": "사용자 과목",
    }), encoding="utf-8")
    config = AppConfig.load()
    assert config.course_name == "사용자 과목"
    assert config.navigation_ready_timeout_seconds == 120
    assert config.media_ready_timeout_seconds == 120


def test_timeout_settings_remain_finite_and_bounded():
    config = AppConfig(navigation_timeout_seconds=float("nan"),
                       media_request_timeout_seconds="invalid",
                       slow_network_grace_seconds=float("inf"))
    assert config.navigation_ready_timeout_seconds == 120
    assert config.media_ready_timeout_seconds == 120
    config.navigation_timeout_seconds = 1e9
    config.slow_network_grace_seconds = 1e9
    assert config.navigation_ready_timeout_seconds == 600


@pytest.mark.parametrize("command", [CommandName.LOAD_COURSES, CommandName.WATCH,
                                    CommandName.DOWNLOAD])
def test_all_three_buttons_use_shared_readiness_budget(command):
    controller = _controller_without_worker()
    controller._watch_course = MagicMock()
    controller._download_course = MagicMock()
    browser = MagicMock()
    browser.current_page.return_value.url = "https://canvas.knu.ac.kr/"
    with patch("knu_lms_assistant.controller.LmsNavigator") as factory:
        navigator = factory.return_value
        navigator.list_courses.return_value = ["테스트 | 001 분반"]
        controller._run_command(browser, Command(command))
        assert factory.call_args.kwargs["readiness_timeout_seconds"] == 120
        navigator.wait_until_logged_in.assert_called_once_with(timeout_seconds=120)
        if command is CommandName.LOAD_COURSES:
            navigator.list_courses.assert_called_once_with(timeout_seconds=120)
        elif command is CommandName.WATCH:
            controller._watch_course.assert_called_once()
        else:
            controller._download_course.assert_called_once()


def _lesson():
    return Lesson(lesson_id="slow", course_name="테스트 과목", title="1-1 강의",
                  url="https://fixture.test/lesson", week=1, sequence=1,
                  status=AttendanceStatus.INCOMPLETE, duration_seconds=1200)


def test_player_receives_preparation_and_transition_budgets():
    controller = _controller_without_worker()
    with patch("knu_lms_assistant.controller.VideoPlayer") as factory:
        controller._video_player(MagicMock(), _lesson())
        assert factory.call_args.kwargs["startup_timeout_seconds"] == 120
        assert factory.call_args.kwargs["main_transition_timeout_seconds"] == 120


def test_download_has_no_hidden_fifteen_second_startup_limit(tmp_path):
    controller = _controller_without_worker()
    lesson = _lesson()
    navigator = MagicMock()
    navigator.prepare_lesson_list.return_value = [lesson]
    controller._fresh_lesson = lambda *_: (lesson, [lesson])
    controller._video_player = MagicMock()
    browser = MagicMock()
    with patch("knu_lms_assistant.controller.ResumePromptHandler"), patch(
        "knu_lms_assistant.controller.DownloadPlaybackPreparation"
    ) as preparation_factory, patch(
        "knu_lms_assistant.controller.ObservedRequestDownloader"
    ) as downloader_factory:
        preparation = preparation_factory.return_value.__enter__.return_value

        def capture(page, target, trigger, nudge, **kwargs):
            assert kwargs["request_timeout_seconds"] == 120
            trigger()
            nudge()
            return SimpleNamespace(path=Path(target), skipped=False)

        downloader_factory.return_value.capture_and_download.side_effect = capture
        controller._download_course(navigator, browser, lesson.course_name, tmp_path)
        preparation.start.assert_called_once_with(timeout_seconds=120)
