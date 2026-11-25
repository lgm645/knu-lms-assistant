from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest

from knu_lms_assistant.errors import OperationStopped
from knu_lms_assistant.models import Lesson
from knu_lms_assistant.paths import build_lesson_path
from knu_lms_assistant.study_pipeline import StudyPipeline
from knu_lms_assistant.study_store import (StudyError, StudyItem, StudyStore,
    align_whisper_tail, output_directory, snapshot, validate_segments)
from knu_lms_assistant.controller import AutomationController
from test_controller_playback_failure import _controller_without_worker


class Engine:
    fingerprint = "fixture-profile"

    def __init__(self):
        self.calls = 0
        self.failure = None

    def preflight(self):
        pass

    def close(self):
        pass

    def transcribe(self, path, duration):
        self.calls += 1
        if self.failure:
            raise self.failure
        return [{"start": 0, "end": duration, "text": "Original spoken words."}]


class Media:
    def __init__(self):
        self.calls = 0

    def probe(self, path, *, lecture=False):
        return {"duration": 60}

    def extract(self, source, target, root):
        self.calls += 1
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fixture retained full audio: " + source.read_bytes())
        return {"duration": 60, "offset": 0,
                "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                "packet_sha256": "fixture-proof"}


@pytest.fixture
def rig(tmp_path):
    root = output_directory(tmp_path / "output", "테스트 과목")
    config = SimpleNamespace(app_dir=tmp_path / "private",
                             study_engine_root="unused", study_language="en")
    engine, media, stop = Engine(), Media(), threading.Event()
    def pipeline(delete=True):
        return StudyPipeline(config, root, stop, Mock(), Mock(), Mock(),
                             delete_sources=delete, engine=engine, media=media)
    def item(number="9-1"):
        source = root / "_작업중" / number / f"{number}. 강의.mp4"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(("test-owned-video-" + number).encode())
        return StudyItem.local("테스트 과목", source)
    return SimpleNamespace(root=root, config=config, engine=engine, media=media,
                           stop=stop, pipeline=pipeline, item=item)


def test_only_two_public_artifact_types_and_no_redownload_or_retranscribe(rig):
    item = rig.item()
    with rig.pipeline() as pipeline:
        pipeline.register([item])
        pipeline.claim_download(item)
        result = pipeline.process(item)
        assert result["deleted_bytes"] > 0
        assert not item.source.exists()
        assert (rig.root / "전사본" / "09주차.md").is_file()
        assert (rig.root / "음성" / item.audio_name).is_file()
    with rig.pipeline() as pipeline:
        assert pipeline.can_resume(item)
        result = pipeline.process(item)
        assert result["reused"]
    assert rig.engine.calls == rig.media.calls == 1
    assert {path.suffix for path in rig.root.rglob("*") if path.is_file()} == {".md", ".m4a"}


def test_weekly_rebuild_retains_removed_sources_and_sorts_extra(rig):
    items = [rig.item(number) for number in ("9-extra", "9-3", "9-1", "9-0")]
    with rig.pipeline() as pipeline:
        pipeline.register(items)
        for item in items:
            pipeline.claim_download(item)
            pipeline.process(item)
        document = rig.root / "전사본" / "09주차.md"
        text = document.read_text(encoding="utf-8")
        assert text.index("## 9-0") < text.index("## 9-1") < text.index("## 9-3") < text.index("## 9-extra")
        document.unlink()  # Test-created artifact, never a user file.
        pipeline.process(items[-1])
        assert "## 9-extra" in document.read_text(encoding="utf-8")
        assert all(not item.source.exists() for item in items)
    assert rig.engine.calls == 4


def test_unclaimed_existing_video_is_never_processed_or_deleted(rig):
    item = rig.item("1-1")
    with rig.pipeline() as pipeline:
        with pytest.raises(StudyError, match="기존 영상"):
            pipeline.process(item)
    assert item.source.exists()
    assert rig.engine.calls == rig.media.calls == 0


@pytest.mark.parametrize("failure", [StudyError("전사 실패"), OperationStopped("stop")])
def test_transcription_failure_or_stop_keeps_source(rig, failure):
    item = rig.item()
    rig.engine.failure = failure
    with rig.pipeline() as pipeline:
        pipeline.claim_download(item)
        with pytest.raises(type(failure)):
            pipeline.process(item)
    assert item.source.exists()


def test_document_failure_keeps_source_and_retry_does_not_retranscribe(rig):
    item = rig.item()
    with rig.pipeline() as pipeline:
        pipeline.claim_download(item)
        original = pipeline.store.render_week
        pipeline.store.render_week = Mock(side_effect=StudyError("disk"))
        with pytest.raises(StudyError):
            pipeline.process(item)
        assert item.source.exists()
        pipeline.store.render_week = original
        pipeline.process(item)
    assert rig.engine.calls == 1


def test_changed_source_is_not_deleted(rig):
    item = rig.item()
    with rig.pipeline() as pipeline:
        pipeline.claim_download(item)
        item.source.write_bytes(b"user replaced file")
        with pytest.raises(StudyError, match="원본이 변경"):
            pipeline.process(item)
    assert item.source.read_bytes() == b"user replaced file"


def test_changed_audio_after_transcription_prevents_deletion(rig):
    item = rig.item()
    with rig.pipeline() as pipeline:
        pipeline.claim_download(item)
        render = pipeline.store.render_week
        def tamper(row, stop):
            result = render(row, stop)
            Path(row["audio"]["path"]).write_bytes(b"replaced output")
            return result
        pipeline.store.render_week = tamper
        with pytest.raises(StudyError, match="결과물 검증"):
            pipeline.process(item)
    assert item.source.exists()


def test_user_edited_markdown_is_preserved_and_source_remains(rig):
    first, second = rig.item(), rig.item("9-2")
    with rig.pipeline() as pipeline:
        pipeline.claim_download(first)
        pipeline.process(first)
        document = rig.root / "전사본" / "09주차.md"
        document.write_text("USER NOTES", encoding="utf-8")
        pipeline.claim_download(second)
        with pytest.raises(StudyError, match="외부에서 수정"):
            pipeline.process(second)
    assert document.read_text() == "USER NOTES"
    assert second.source.exists()


def test_delete_permission_failure_is_retry_only_not_asr(rig, monkeypatch):
    item = rig.item()
    with rig.pipeline() as pipeline:
        pipeline.claim_download(item)
        with monkeypatch.context() as patch:
            patch.setattr("knu_lms_assistant.study_pipeline.delete_verified_source",
                          Mock(side_effect=PermissionError("used")))
            assert pipeline.process(item)["delete_pending"]
        assert item.source.exists()
        assert pipeline.process(item)["deleted_bytes"] > 0
    assert rig.engine.calls == 1


def test_keep_source_option(rig):
    item = rig.item()
    with rig.pipeline(delete=False) as pipeline:
        pipeline.claim_download(item)
        assert pipeline.process(item)["deleted_bytes"] == 0
    assert item.source.is_file()


def test_claim_cannot_delete_outside_private_staging(rig, tmp_path):
    source = tmp_path / "existing" / "9-1. lecture.mp4"
    source.parent.mkdir()
    source.write_bytes(b"owned by user")
    item = StudyItem.local("테스트 과목", source)
    with rig.pipeline() as pipeline:
        with pytest.raises(StudyError, match="범위 밖"):
            pipeline.claim_download(item)
    assert source.read_bytes() == b"owned by user"


@pytest.mark.parametrize("segments", [
    [], [{"start": float("nan"), "end": 1, "text": "x"}],
    [{"start": 10, "end": 2, "text": "x"}],
    [{"start": 0, "end": 100, "text": "x"}],
    [{"start": 1, "end": 2, "text": "x"}, {"start": 0, "end": 1, "text": "y"}],
])
def test_invalid_transcripts_are_not_completed(segments):
    with pytest.raises(StudyError):
        validate_segments(segments, 60)


def test_actual_9_1_tail_window_is_aligned_without_changing_words():
    original = [{'start': 1868.83, 'end': 1869.83, 'text': 'Before the final words.'},
                {'start': 1869.83, 'end': 1899.81, 'text': 'The final spoken words.'}]
    result, notes = align_whisper_tail(original, 1871.87)
    assert [part['text'] for part in result] == [part['text'] for part in original]
    assert result[-1]['end'] == 1871.87
    assert original[-1]['end'] == 1899.81
    assert notes == [{'kind': 'whisper_tail', 'original_end': 1899.81, 'audio_end': 1871.87}]


@pytest.mark.parametrize('segments', [
    [{'start': 61, 'end': 90, 'text': 'Starts after the audio'}],
    [{'start': 59, 'end': 100, 'text': 'Too much excess'}],
    [{'start': 59, 'end': 88, 'text': 'Interior error'},
     {'start': 59.5, 'end': 60, 'text': 'Tail'}],
])
def test_tail_alignment_does_not_mask_other_timestamp_faults(segments):
    with pytest.raises(StudyError):
        align_whisper_tail(segments, 60)


def test_invalid_finished_asr_is_cached_and_not_retranscribed(rig):
    item = rig.item()
    rig.engine.transcribe = Mock(return_value=[{'start': 59, 'end': 100, 'text': 'Preserved original.'}])
    with rig.pipeline() as pipeline:
        pipeline.claim_download(item)
        for _ in range(2):
            with pytest.raises(StudyError):
                pipeline.process(item)
        row = pipeline.store.get(item.key)
        assert row['raw_transcription']['segments'][0]['text'] == 'Preserved original.'
        assert item.source.is_file()
    rig.engine.transcribe.assert_called_once()


def test_aligned_tail_pipeline_can_commit_outputs_and_clean_owned_source(rig):
    item = rig.item()
    rig.engine.transcribe = Mock(return_value=[{'start': 58, 'end': 87.98, 'text': 'Unedited words.'}])
    with rig.pipeline() as pipeline:
        pipeline.claim_download(item)
        result = pipeline.process(item)
        assert result['deleted_bytes'] > 0
        row = pipeline.store.get(item.key)
        assert row['segments'][-1]['end'] == 60
        assert row['raw_transcription']['segments'][-1]['end'] == 87.98
        assert 'Unedited words.' in (rig.root/'전사본'/'09주차.md').read_text(encoding='utf-8')


def test_general_download_recognizes_removed_study_video(tmp_path, monkeypatch):
    course, base = "테스트 과목", tmp_path / "output"
    root = output_directory(base, course)
    lesson = Lesson("91", course, "9-1 강의", "https://fixture.test/courses/1/modules/items/91",
                    week=9, sequence=1, duration_seconds=60)
    normal = build_lesson_path(base, lesson)
    item = StudyItem.from_lesson(lesson, normal)
    source = root / "_작업중" / item.key[:20] / normal.name
    source.parent.mkdir(parents=True)
    source.write_bytes(b"fixture new download")
    item = replace(item, source=source)
    config = SimpleNamespace(app_dir=tmp_path / "private", study_engine_root="unused", study_language="en")
    with StudyPipeline(config, root, threading.Event(), Mock(), Mock(), Mock(),
                       delete_sources=True, engine=Engine(), media=Media()) as pipeline:
        pipeline.claim_download(item)
        pipeline.process(item)
    controller = _controller_without_worker()
    controller.config = config
    assert controller._has_study_archive(lesson, base)


def test_legacy_existing_is_remembered_without_touching_the_video(tmp_path):
    store = StudyStore(tmp_path / "internal" / "library.sqlite3")
    try:
        store.exclude_existing("old-item")
        assert store.is_excluded("old-item")
        assert store.get("old-item") is None  # No fake ASR completion record.
    finally:
        store.close()


def test_retired_number_persists_and_is_scoped_to_actual_course(tmp_path):
    database = tmp_path/'private'/'library.sqlite3'
    store = StudyStore(database)
    store.retire_video('semester-course-A', '7-extra')
    store.close()
    store = StudyStore(database)
    try:
        assert store.is_excluded('changed-lms-id', 'semester-course-A', '7-extra')
        assert not store.is_excluded('changed-lms-id', 'semester-course-B', '7-extra')
        assert not store.is_excluded('another', 'semester-course-A', '9-1')
    finally:
        store.close()


def test_new_layout_does_not_strand_an_unmoved_legacy_library(tmp_path):
    from knu_lms_assistant.paths import course_directory
    course = course_directory(tmp_path, '과목')
    assert output_directory(tmp_path, '과목') == course/'학습자료'
    legacy = course/'기말 학습자료'
    legacy.mkdir(parents=True)
    assert output_directory(tmp_path, '과목') == legacy
    legacy.rename(course/'학습자료')
    assert output_directory(tmp_path, '과목') == course/'학습자료'
