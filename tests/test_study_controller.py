from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from knu_lms_assistant.events import Command, CommandName, EventKind
from knu_lms_assistant.models import Lesson
from knu_lms_assistant.paths import build_lesson_path
from knu_lms_assistant.study_pipeline import StudyPipeline
from knu_lms_assistant.study_store import (StudyError, StudyItem, StudyMediaMismatchError,
                                         StudyStore, deletion_consent, output_directory, snapshot)
from knu_lms_assistant.controller import AutomationController
from knu_lms_assistant.errors import MediaObservationError
from test_controller_playback_failure import _controller_without_worker
from test_study_pipeline import Engine, Media


class Prompts:
    def __init__(self, *args, **kwargs):
        pass
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def allow_page_leave(self):
        return nullcontext()
    def handle_pending(self):
        return False


@pytest.fixture
def flow(tmp_path, monkeypatch):
    controller = _controller_without_worker()
    base, course = tmp_path / "output", "신호 및 시스템"
    root = output_directory(base, course)
    config = SimpleNamespace(app_dir=tmp_path / "private", study_engine_root="unused",
        study_language="en", course_name=course, download_root=str(base), study_delete_consent="")
    controller.config = config
    old = Lesson("11", course, "1-1 기존 강의", "https://fixture.test/courses/1/modules/items/11",
                 week=1, sequence=1, duration_seconds=60)
    new = Lesson("91", course, "9-1 새 강의", "https://fixture.test/courses/1/modules/items/91",
                 week=9, sequence=1, duration_seconds=60)
    old_path = build_lesson_path(base, old)
    old_path.parent.mkdir(parents=True)
    old_path.write_bytes(b"existing midterm - never process")
    navigator = SimpleNamespace(prepare_lesson_list=lambda _: [old, new], on_wait=None)
    browser = SimpleNamespace(current_page=lambda: object())
    engine, media = Engine(), Media()
    def factory(config, root, stop, log, status, progress, **kwargs):
        return StudyPipeline(config, root, stop, log, status, progress,
                             engine=engine, media=media, **kwargs)
    monkeypatch.setattr("knu_lms_assistant.controller.StudyPipeline", factory)
    monkeypatch.setattr("knu_lms_assistant.controller.ResumePromptHandler", Prompts)
    def download(_navigator, _browser, lesson, target, _prompts):
        assert lesson == new
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"new fixture download")
    controller._study_download_one = Mock(side_effect=download)
    token = deletion_consent(root, "online")
    config.study_delete_consent = token
    payload = {"course_name": course, "download_root": str(base),
               "delete_sources": True, "delete_consent": token}
    return SimpleNamespace(controller=controller, config=config, base=base, root=root,
        old_path=old_path, navigator=navigator, browser=browser, engine=engine, media=media,
        payload=payload, new=new)


def test_existing_untouched_new_only_and_next_run_does_not_download(flow):
    flow.controller._study_course(flow.navigator, flow.browser, flow.payload)
    assert flow.old_path.read_bytes() == b"existing midterm - never process"
    assert flow.engine.calls == flow.media.calls == 1
    flow.controller._study_download_one.assert_called_once()
    assert not (flow.root / "전사본" / "01주차.md").exists()
    assert (flow.root / "전사본" / "09주차.md").exists()
    flow.controller._study_course(flow.navigator, flow.browser, flow.payload)
    assert flow.engine.calls == flow.media.calls == 1
    flow.controller._study_download_one.assert_called_once()
    assert flow.old_path.read_bytes() == b"existing midterm - never process"
    assert flow.controller._has_study_archive(flow.new, flow.base)


def test_remembered_existing_does_not_become_new_when_file_removed(flow):
    flow.controller._study_course(flow.navigator, flow.browser, flow.payload)
    flow.old_path.unlink()  # Test fixture only: user manually removed an old video.
    flow.controller._study_course(flow.navigator, flow.browser, flow.payload)
    flow.controller._study_download_one.assert_called_once()
    assert flow.engine.calls == 1


def test_owned_loading_clip_is_preserved_and_replaced_by_lecture(flow, monkeypatch):
    item = StudyItem.from_lesson(flow.new, build_lesson_path(flow.base, flow.new))
    source = flow.root / "_작업중" / item.key[:20] / item.source.name
    source.parent.mkdir(parents=True)
    source.write_bytes(b"old loading clip")
    store = StudyStore(flow.config.app_dir / "study_library.sqlite3")
    try:
        row = store.register(item, flow.root)
        row.update(source_owned=True, acquired_source=snapshot(source, flow.controller._stop))
        store.put(row)
    finally:
        store.close()
    original_probe = flow.media.probe

    def probe(path, *, lecture=False):
        if path.read_bytes() == b"old loading clip":
            assert lecture
            raise StudyMediaMismatchError("저장된 MP4는 3초 이하의 영상입니다.")
        return original_probe(path, lecture=lecture)

    monkeypatch.setattr(flow.media, "probe", probe)
    flow.controller._study_course(flow.navigator, flow.browser, flow.payload)
    flow.controller._study_download_one.assert_called_once()
    assert source.with_name(source.name + ".rejected").read_bytes() == b"old loading clip"
    assert not source.exists()  # Only the verified new synthetic lecture was removed.
    assert (flow.root / "전사본" / "09주차.md").exists()
    assert flow.old_path.exists()


def test_retired_original_is_skipped_even_if_lms_id_changes(flow):
    from dataclasses import replace
    from knu_lms_assistant.study_store import StudyItem, StudyStore
    old = flow.navigator.prepare_lesson_list('')[0]
    item = StudyItem.from_lesson(old, flow.old_path)
    store = StudyStore(flow.config.app_dir/'study_library.sqlite3')
    store.retire_video(item.course_key, item.number)
    store.close()
    flow.old_path.unlink()  # Only this test's synthetic original.
    replaced = replace(old, lesson_id='new-lms-id', url='https://fixture.test/courses/1/modules/items/987')
    flow.navigator.prepare_lesson_list = lambda _: [replaced, flow.new]
    flow.controller._study_course(flow.navigator, flow.browser, flow.payload)
    flow.controller._study_download_one.assert_called_once()
    assert flow.engine.calls == 1
    assert not (flow.root/'전사본'/'01주차.md').exists()


def test_no_consent_means_no_acquisition_or_deletion(flow):
    payload = {**flow.payload, "delete_consent": "wrong scope"}
    with pytest.raises(StudyError, match="동의"):
        flow.controller._study_course(flow.navigator, flow.browser, payload)
    flow.controller._study_download_one.assert_not_called()
    assert flow.old_path.exists()


def test_repair_is_offline_and_cannot_select_legacy_files(flow):
    flow.controller._study_course(flow.navigator, flow.browser, flow.payload)
    token = deletion_consent(flow.root, "repair")
    flow.config.study_delete_consent = token
    command = Command(CommandName.STUDY, {**flow.payload, "source_kind": "repair",
                                         "delete_consent": token})
    browser = Mock()
    flow.controller._run_command(browser, command)
    browser.start.assert_not_called()
    assert flow.engine.calls == 1
    assert flow.old_path.exists()


def test_startup_retry_reopens_same_lesson_inside_new_request_observer(flow, monkeypatch, tmp_path):
    controller = flow.controller
    controller.config.media_ready_timeout_seconds = .1
    controller.config.navigation_ready_timeout_seconds = .1
    page = Mock(url=flow.new.url)
    browser = SimpleNamespace(current_page=lambda: page)
    navigator = Mock()
    player = Mock()
    controller._video_player = Mock(return_value=player)
    active, calls = [], []
    def reload(**kwargs):
        assert active == [True], 'Reload must be covered by request observation'
        calls.append('reload')
    page.reload.side_effect = reload
    class Downloader:
        def __init__(self, *args):
            pass
        def capture_and_download(self, _page, target, trigger, *args, **kwargs):
            active.append(True)
            try:
                trigger()
                calls.append('observe')
                if len(calls) == 1:
                    raise MediaObservationError('fixture not ready')
                target.write_bytes(b'new fixture download')
            finally:
                active.pop()
    monkeypatch.setattr('knu_lms_assistant.controller.ObservedRequestDownloader', Downloader)
    prompts = Mock(handled_prompt_count=0)
    target = tmp_path / 'staging' / '9-1.mp4'
    AutomationController._study_download_one(controller, navigator, browser, flow.new, target, prompts)
    assert calls == ['observe', 'reload', 'observe']
    assert target.read_bytes() == b'new fixture download'
    assert all(call.args == (flow.new,) for call in navigator.open_lesson.call_args_list)
