from __future__ import annotations

import tkinter as tk
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest

from knu_lms_assistant.app import KnuLmsAssistantApp
from knu_lms_assistant.config import AppConfig
from knu_lms_assistant.events import AppEvent, CommandName, EventKind


@pytest.fixture(scope="module")
def tk_interpreter() -> Iterator[tk.Tk]:
    # Match the desktop app's single interpreter. Repeated Tk initialization
    # intermittently fails to resolve the non-ASCII Tcl library path on Windows.
    root = tk.Tk()
    root.withdraw()
    try:
        yield root
    finally:
        root.destroy()


@pytest.fixture
def app_window(tk_interpreter: tk.Tk) -> Iterator[tk.Toplevel]:
    window = tk.Toplevel(tk_interpreter)
    window.withdraw()
    try:
        yield window
    finally:
        # after() callbacks belong to the shared interpreter; cancel them
        # before deleting this test's window and its registered Tcl commands.
        for callback in window.tk.call("after", "info"):
            window.after_cancel(callback)
        window.destroy()


def test_actions_enable_only_after_courses_and_disable_on_login_expiry(
    app_window: tk.Toplevel,
) -> None:
    root = app_window
    with patch("knu_lms_assistant.app.AutomationController") as factory, patch(
        "knu_lms_assistant.app.AppConfig.load", return_value=AppConfig()
    ), patch("knu_lms_assistant.app.messagebox.showinfo"):
        factory.return_value = MagicMock()
        app = KnuLmsAssistantApp(root)
        assert root.title() == "KNU 강의 도우미 v0.2.6"
        assert not hasattr(app, 'download_button')
        assert app.study_button.cget('text') == '학습자료 만들기'
        assert str(app.watch_button.cget("state")) == "disabled"
        assert str(app.courses_button.cget("state")) == "normal"
        assert str(app.study_button.cget("state")) == "normal"  # Offline repair needs no login.

        app._set_busy(True)
        app._handle_event(AppEvent(
            EventKind.COURSES, "과목을 불러왔습니다.",
            {"courses": ["신호및시스템 | 006 분반"]},
        ))
        assert str(app.study_button.cget("state")) == "disabled"
        app._handle_event(AppEvent(EventKind.IDLE))
        assert str(app.study_button.cget("state")) == "normal"
        assert str(app.watch_button.cget("state")) == "normal"

        app._handle_event(AppEvent(
            EventKind.ACTION_REQUIRED, "로그인을 다시 확인하세요.",
            {"login_required": True},
        ))
        app._handle_event(AppEvent(EventKind.IDLE))
        assert str(app.study_button.cget("state")) == "normal"  # Offline repair remains available.
        assert str(app.watch_button.cget("state")) == "disabled"


def test_new_work_and_lesson_clear_stale_progress_and_guidance_has_separate_row(
    app_window: tk.Toplevel,
) -> None:
    root = app_window
    with patch("knu_lms_assistant.app.AutomationController"), patch(
        "knu_lms_assistant.app.AppConfig.load", return_value=AppConfig()
    ):
        app = KnuLmsAssistantApp(root)
        app.progress.configure(value=100)
        app.progress_text_var.set("이전 영상 — 0:01 / 0:01 (100%)")
        app._submit(CommandName.STUDY)
        assert float(app.progress.cget("value")) == 0
        assert app.progress_text_var.get() == "새 작업 준비 중…"
        app.progress.configure(value=100)
        app.progress_text_var.set("이전 영상 — 완료")
        app._handle_event(AppEvent(EventKind.STATUS, "다음 강의 준비 중…", {
            "reset_progress": True,
        }))
        assert float(app.progress.cget("value")) == 0
        assert app.progress_text_var.get() == "본영상 준비 중…"

        controls = app.watch_button.master
        assert app.study_button.master == controls == app.stop_button.master
        guidance = [child for child in controls.master.winfo_children()
                    if child != controls]
        assert len(guidance) == 1
        assert guidance[0].pack_info()["side"] == "top"
        assert "무음" in guidance[0].cget("text")
        assert "자동 시청 '예', 학습자료 생성 '아니오'" in guidance[0].cget("text")
        assert "검증 후 MP4 자동 삭제" in guidance[0].cget("text")
        assert "두 모드 모두 진도 체크 전환" in guidance[0].cget("text")
        assert "Chrome 나가기 경고를 자동 확인" in guidance[0].cget("text")
        assert "사용자 일시정지는 유지" in guidance[0].cget("text")


def test_unified_dialog_submits_only_study_with_automatic_cleanup(app_window, tmp_path):
    from types import SimpleNamespace
    from knu_lms_assistant.study_dialog import StudyDialog
    from knu_lms_assistant.study_store import deletion_consent, output_directory
    engine = tmp_path/'existing-engine'
    python = engine/'.venv'/'Scripts'/'python.exe'
    python.parent.mkdir(parents=True)
    python.write_bytes(b'fixture only')
    base, course = tmp_path/'output', '테스트 과목'
    config = SimpleNamespace(study_engine_root=str(engine), study_language='en', study_device='cuda',
        download_root=str(base), course_name=course, save=MagicMock(),
        study_delete_consent=deletion_consent(output_directory(base, course), 'online'))
    app = SimpleNamespace(root=app_window, _courses_ready=True, config=config, _submit=MagicMock())
    dialog = StudyDialog(app)
    assert dialog.window.title() == '학습자료 만들기'
    assert not hasattr(dialog, 'delete')  # The unified flow always cleans verified new MP4s.
    dialog.start()
    app._submit.assert_called_once_with(CommandName.STUDY, course_name=course,
        download_root=str(base), source_kind='online', delete_sources=True,
        delete_consent=config.study_delete_consent)


def test_open_folder_targets_course_results_instead_of_whisper_environment(app_window, tmp_path):
    from knu_lms_assistant.study_store import output_directory
    config = AppConfig(download_root=str(tmp_path/'output'), course_name='테스트 과목')
    with patch('knu_lms_assistant.app.AutomationController'), patch(
        'knu_lms_assistant.app.AppConfig.load', return_value=config
    ), patch('knu_lms_assistant.app.os.startfile') as open_folder:
        app = KnuLmsAssistantApp(app_window)
        app._open_download_folder()
        target = output_directory(tmp_path/'output', '테스트 과목')
        assert target.is_dir()
        open_folder.assert_called_once_with(target)
