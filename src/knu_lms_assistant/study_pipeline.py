"""Per-lecture acquisition/post-processing checkpoints; no legacy batch scan."""
from __future__ import annotations

from pathlib import Path

from .study_engine import WhisperWorker
from .study_media import MediaTools, delete_verified_source, protect_outputs
from .study_store import (StudyEnvironmentError, StudyError, StudyItem, StudyStore,
                          StudyMediaMismatchError, align_whisper_tail, check_stop,
                          file_hash, regular_path, snapshot, validate_segments)


class StudyPipeline:
    def __init__(self, config, root: Path, stop, log, status, progress, *,
                 delete_sources: bool, engine=None, media=None, store=None):
        self.root = regular_path(root)
        self.stop, self.log, self.status = stop, log, status
        self.delete_sources = delete_sources
        self.store = store or StudyStore(config.app_dir / "study_library.sqlite3")
        self.engine = engine or WhisperWorker(Path(config.study_engine_root),
                                              config.study_language, stop, log, progress,
                                              device=config.study_device)
        self.media = media

    def __enter__(self):
        try:
            self.media = self.media or MediaTools(self.stop)
            self.engine.preflight()
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *args):
        self.close()

    def close(self):
        try:
            self.engine.close()
        finally:
            self.store.close()

    def register(self, items):
        for item in items:
            self.store.register(item, self.root)

    def claim_download(self, item: StudyItem, expected_duration: float | None = None) -> None:
        """Only controller-acquired files inside this job's staging are owned."""
        source = regular_path(item.source, self.root / "_작업중")
        row = self.store.register(item, self.root)
        info = self.media.probe(source, lecture=True)
        if expected_duration is not None and abs(info["duration"] - float(expected_duration)) > 1.0:
            raise StudyMediaMismatchError("작업 중 MP4의 음성 길이가 LMS 강의와 다릅니다.")
        row.update(source_owned=True, acquired_source=snapshot(source, self.stop))
        self.store.put(row)

    def recover_staged_download(self, item: StudyItem, expected_duration: float | None) -> bool:
        """Reuse an incomplete acquisition or set aside a proven wrong clip."""
        source = regular_path(item.source, self.root / "_작업중")
        row = self.store.register(item, self.root)
        if row.get("audio"):
            return True  # Existing processed sources retain their normal checks.
        proof = row.get("acquired_source")
        if proof and snapshot(source, self.stop) != proof:
            raise StudyError("다운로드 후 원본이 변경되었습니다. 파일을 보존합니다.")
        try:
            self.claim_download(item, expected_duration)
        except StudyMediaMismatchError as exc:
            if proof and snapshot(source, self.stop) != proof:
                raise StudyError("확인 중 원본이 변경되었습니다. 파일을 보존합니다.") from exc
            backup = source.with_name(source.name + ".rejected")
            suffix = 1
            while backup.exists() or backup.is_symlink():
                backup = source.with_name(f"{source.name}.rejected-{suffix}")
                suffix += 1
            row.pop("source_owned", None)
            row.pop("acquired_source", None)
            self.store.put(row)
            source.rename(backup)
            self.log(f"{item.number}: {exc} 해당 파일을 작업 폴더에 따로 보존하고 본영상을 다시 받습니다.")
            return False
        return True

    def _audio_valid(self, row) -> bool:
        if not row or not row.get("audio") or row.get("stale"):
            return False
        audio = regular_path(Path(row["audio"]["path"]), self.root)
        return audio.is_file() and file_hash(audio, self.stop) == row["audio"]["sha256"]

    def can_resume(self, item: StudyItem) -> bool:
        row = self.store.get(item.key)
        if not self._audio_valid(row):
            return False
        if item.source.exists():
            return snapshot(item.source, self.stop)["sha256"] == row.get("source", {}).get("sha256")
        return True

    def process(self, item: StudyItem) -> dict:
        check_stop(self.stop)
        row = self.store.register(item, self.root)
        if not row.get("source_owned"):
            raise StudyError("기존 영상은 변환·삭제하지 않습니다. 새 다운로드의 확인 기록이 필요합니다.")
        reused = False
        if not self.can_resume(item):
            if not item.source.is_file():
                raise StudyError("원본 MP4 또는 유효한 보존 음성이 필요합니다.")
            self.status(f"{item.number} 원본·음성 확인 중…")
            stamp = snapshot(item.source, self.stop)
            if stamp != row.get("acquired_source"):
                raise StudyError("다운로드 후 원본이 변경되었습니다. 파일을 보존합니다.")
            target = regular_path(self.root / "음성" / item.audio_name, self.root)
            audio = self.media.extract(item.source, target, self.root)
            # Do not bind an output to a source changed while extracting it.
            if snapshot(item.source, self.stop) != stamp:
                raise StudyError("음성 추출 중 원본이 변경되었습니다. 원본은 보존합니다.")
            row.update(source=stamp, audio={**audio, "path": str(target)},
                       status="audio_verified", stale=False, segments=None,
                       source_state="present", fingerprint="")
            self.store.put(row)
        audio_path = Path(row["audio"]["path"])
        if row.get("segments") and row.get("fingerprint") == self.engine.fingerprint:
            validate_segments(row["segments"], row["audio"]["duration"] + .25)
            reused = True
        else:
            check_stop(self.stop)
            self.status(f"{item.number} 음성 전사 중…")
            cached = row.get('raw_transcription') or {}
            if (cached.get('fingerprint') == self.engine.fingerprint
                    and cached.get('audio_sha256') == row['audio']['sha256']):
                raw = cached['segments']
                self.log(f"{item.number}: 완료된 전사 원문을 재사용해 시간 정보를 확인합니다.")
            else:
                raw = self.engine.transcribe(audio_path, row["audio"]["duration"])
                # Preserve completed ASR before duration validation. A tail
                # timestamp problem must not discard minutes of GPU work.
                raw = validate_segments(raw, float('inf'))
                row['raw_transcription'] = {'segments': raw,
                    'fingerprint': self.engine.fingerprint,
                    'audio_sha256': row['audio']['sha256']}
                self.store.put(row)
            segments, adjustments = align_whisper_tail(raw, row["audio"]["duration"])
            if adjustments:
                self.log(f"{item.number}: 마지막 전사 구간의 종료 시각을 실제 음성 끝에 맞췄습니다. 전사 문장은 유지합니다.")
            offset = row["audio"].get("offset", 0)
            for part in segments:
                part["start"] = max(0.0, part["start"] + offset)
                part["end"] = max(part["start"], part["end"] + offset)
            row.update(segments=segments, fingerprint=self.engine.fingerprint,
                       status="transcription_verified", stale=False,
                       timestamp_adjustments=adjustments)
            self.store.put(row)
        self.status(f"{item.week}주차 전사본 저장·검증 중…")
        document, document_hash = self.store.render_week(row, self.stop)
        row.update(status="documents_committed", document=str(document),
                   document_sha256=document_hash)
        self.store.put(row)
        check_stop(self.stop)
        deleted = 0
        pending = False
        # The current job can clean only its exact selected/acquired input,
        # never another path found in a historic checkpoint.
        if self.delete_sources and item.source.exists():
            self.status(f"{item.number} 검증된 원본 영상 정리 중…")
            stamp = row.get("source")
            if not stamp or regular_path(item.source) != Path(stamp["path"]):
                raise StudyError("현재 선택 원본과 처리 기록의 경로가 다릅니다. 원본은 보존합니다.")
            try:
                with protect_outputs([audio_path, document]):
                    if not self._audio_valid(row) or file_hash(document, self.stop) != document_hash:
                        raise StudyError("삭제 전 결과물 검증에 실패했습니다. 원본은 보존합니다.")
                    validate_segments(row["segments"], row["audio"]["duration"] + .25)
                    row["source_state"] = "deletion_pending"
                    self.store.put(row)  # Durable intent precedes irreversible deletion.
                    delete_verified_source(stamp, self.stop)
            except OSError:
                pending = True
                self.log(f"{item.number}: 자료 생성 완료. 영상은 사용 중이거나 정리할 수 없어 보존했습니다.")
            else:
                deleted = stamp["size"]
                row["source_state"] = "removed"
                # Empty directories created for this one acquired file only.
                for directory in (item.source.parent, self.root / "_작업중"):
                    try:
                        directory.rmdir()
                    except OSError:
                        pass
        elif not item.source.exists():
            row["source_state"] = ("removed" if row.get("source_state") in
                                   {"removed", "deletion_pending"} else "missing_externally")
        else:
            row["source_state"] = "kept"
        row["status"] = "completed"
        self.store.put(row)
        self.log(f"{item.number}: {'기존 자료 확인' if reused else '자료 생성'} 완료"
                 + (f", 원본 MP4 {deleted / 1024**2:.1f}MB 정리" if deleted else "")
                 + " — 주차별 MD와 강의별 M4A만 보관합니다.")
        return {"reused": reused, "deleted_bytes": deleted, "delete_pending": pending,
                "week": item.week}
