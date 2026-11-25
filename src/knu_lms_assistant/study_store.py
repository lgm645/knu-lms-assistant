"""Private checkpoints and the only public text artifact: one Markdown per week."""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from .errors import LmsAssistantError, OperationStopped
from .lesson_rules import parse_lesson_title
from .models import Lesson
from .paths import course_directory, sanitize_filename_component


class StudyError(LmsAssistantError):
    """A safe, credential-free per-item failure."""


class StudyEnvironmentError(StudyError):
    """Stop acquiring more videos when the shared processing environment fails."""


class StudyMediaMismatchError(StudyError):
    """A valid probe identified a staged file that is not the expected lecture."""


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def check_stop(stop) -> None:
    if stop.is_set():
        raise OperationStopped("학습자료 생성을 중지했습니다. 미완료 원본은 보존합니다.")


def regular_path(path: Path, root: Path | None = None) -> Path:
    """Reject every reparse-point component, not merely a symlink leaf."""
    path = Path(os.path.abspath(path))
    for component in (path, *path.parents):
        if component.exists() or component.is_symlink():
            info = component.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise StudyError("링크·junction 경로는 학습자료 자동 정리 대상으로 사용할 수 없습니다.")
    resolved = path.resolve()
    if root is not None and not resolved.is_relative_to(Path(root).resolve()):
        raise StudyError("선택한 작업 범위 밖의 파일입니다. 원본은 보존합니다.")
    return resolved


def file_hash(path: Path, stop=None) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            if stop is not None:
                check_stop(stop)
            value.update(block)
    return value.hexdigest()


def snapshot(path: Path, stop) -> dict:
    path = regular_path(path)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or path.suffix.lower() != ".mp4":
        raise StudyError("선택한 단일 MP4 일반 파일만 처리할 수 있습니다.")
    value = file_hash(path, stop)
    after = path.stat()
    keys = lambda entry: (entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns)
    if keys(before) != keys(after):
        raise StudyError("처리 중 원본이 변경되었습니다. 원본은 삭제하지 않습니다.")
    return {"path": str(path), "root": str(path.parent), "sha256": value,
            "size": after.st_size, "mtime_ns": after.st_mtime_ns,
            "ino": after.st_ino, "dev": after.st_dev}


@dataclass(frozen=True)
class StudyItem:
    course: str
    course_key: str
    key: str
    number: str
    title: str
    week: int
    source: Path
    remote_signature: str = ""

    @classmethod
    def from_lesson(cls, lesson: Lesson, source: Path) -> "StudyItem":
        parsed = parse_lesson_title(lesson.title)
        if parsed is None:
            raise StudyError("강의 번호를 확인할 수 없어 학습자료 생성을 보류합니다.")
        url = urlsplit(lesson.url)
        parts = url.path.split("/")
        course_id = parts[parts.index("courses") + 1] if "courses" in parts else lesson.course_name
        course_key = digest([url.hostname or "local", course_id])
        return cls(lesson.course_name, course_key, digest([course_key, lesson.lesson_id]),
                   parsed.number, lesson.title, parsed.week, source,
                   digest([lesson.title, lesson.duration_seconds]))

    @classmethod
    def local(cls, course: str, source: Path) -> "StudyItem":
        parsed = parse_lesson_title(source.stem)
        if parsed is None:
            raise StudyError("선택한 MP4 이름은 '9-1. 제목'처럼 강의 번호로 시작해야 합니다.")
        course_key = digest(["local", course.strip().casefold()])
        return cls(course, course_key, digest([course_key, parsed.number]),
                   parsed.number, f"{parsed.number} {parsed.title}", parsed.week, source)

    @property
    def audio_name(self) -> str:
        parsed = parse_lesson_title(self.title)
        title = parsed.title if parsed else self.title
        return sanitize_filename_component(f"{self.number}. {title}", max_length=190) + ".m4a"


def output_directory(base: Path, course: str) -> Path:
    folder = course_directory(base, course)
    current, legacy = folder / "학습자료", folder / "기말 학습자료"
    # Existing installations can keep their registered paths until their
    # files and checkpoints are moved together. Do not strand an old library.
    return legacy if legacy.is_dir() and not current.exists() else current


def deletion_consent(root: Path, source_kind: str) -> str:
    # Consent applies to this output scope and operation, not arbitrary files.
    return digest(["permanent-mp4-delete-v2", str(root.resolve()), source_kind, "new-downloads-only"])


def validate_segments(segments: object, duration: float) -> list[dict]:
    if not isinstance(segments, list) or not segments or len(segments) > 200_000:
        raise StudyError("완성된 전사 구간이 없습니다. 원본은 보존합니다.")
    result, previous = [], -1.0
    for entry in segments:
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
            raise StudyError("전사 결과 구조가 올바르지 않습니다.")
        try:
            start, end = float(entry["start"]), float(entry["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise StudyError("전사 시각을 확인할 수 없습니다.") from exc
        if (not all(map(math.isfinite, (start, end))) or start < 0 or
                end < start or start < previous or end > duration + 1.0):
            raise StudyError("전사 시각이 음성 길이·순서와 맞지 않습니다. 원본은 보존합니다.")
        if not entry["text"].strip():
            continue
        result.append({"start": start, "end": end, "text": entry["text"].strip()})
        previous = start
    if not result:
        raise StudyError("발화 전사 결과가 비어 있습니다. 원본은 보존합니다.")
    return result


def align_whisper_tail(segments: object, duration: float) -> tuple[list[dict], list[dict]]:
    """Bound only a final Whisper decode window to the verified audio end.

    A last partial 30-second window can have a predicted end in its padded
    tail. Keep every word and the original ordering. Do not repair interior
    errors, backward times, segments starting beyond the file, or >1 window.
    Strict validation is still required after this narrow alignment.
    """
    result = validate_segments(segments, math.inf)
    last = result[-1]
    notes = []
    if (math.isfinite(duration) and duration > 0 and last['end'] > duration
            and max(0, duration - 30.02) <= last['start'] < duration
            and last['end'] - last['start'] <= 30.02
            and last['end'] - duration <= 30.02):
        notes.append({'kind': 'whisper_tail', 'original_end': last['end'],
                      'audio_end': duration})
        last['end'] = duration
    return validate_segments(result, duration), notes


def timestamp(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


def _sort_record(record: dict) -> tuple:
    parsed = parse_lesson_title(record["title"])
    if parsed is None:
        return (1, 0, record["number"])
    return (parsed.sequence_label is not None, parsed.sequence or 0, parsed.number)


class StudyStore:
    def __init__(self, path: Path):
        regular_path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS study_assets "
                        "(key TEXT PRIMARY KEY, course TEXT NOT NULL, root TEXT NOT NULL,"
                        "week INTEGER NOT NULL, payload TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS study_weeks "
                        "(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS study_existing "
                        "(key TEXT PRIMARY KEY, reason TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS study_retired "
                        "(course TEXT NOT NULL, number TEXT NOT NULL, reason TEXT NOT NULL, "
                        "PRIMARY KEY(course,number))")
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def get(self, key: str) -> dict | None:
        row = self.db.execute("SELECT payload FROM study_assets WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def registered_items(self, root: Path) -> list[StudyItem]:
        rows = self.db.execute("SELECT payload FROM study_assets WHERE root=?",
                               (str(root.resolve()),)).fetchall()
        result = []
        for entry in sorted((json.loads(row[0]) for row in rows), key=lambda x: (x["week"], _sort_record(x))):
            source = (entry.get("source") or entry.get("acquired_source") or {}).get("path")
            if source and entry.get("source_owned"):
                result.append(StudyItem(entry["course_name"], entry["course_key"], entry["key"],
                    entry["number"], entry["title"], entry["week"], Path(source),
                    entry.get("remote_signature", "")))
        return result

    def exclude_existing(self, key: str) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO study_existing VALUES (?,?)",
                            (key, "existing-video-not-selected-for-processing"))

    def retire_video(self, course_key: str, number: str) -> None:
        """Remember a user-removed original independently of its current LMS ID."""
        parsed = parse_lesson_title(f"{number} excluded")
        if not course_key or parsed is None or parsed.number != number:
            raise StudyError("처리 제외할 과목·강의 번호를 확인할 수 없습니다.")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO study_retired VALUES (?,?,?)",
                            (course_key, number, "user-removed-original-do-not-process"))

    def is_excluded(self, key: str, course_key: str = "", number: str = "") -> bool:
        if self.db.execute("SELECT 1 FROM study_existing WHERE key=?", (key,)).fetchone():
            return True
        return bool(course_key and number and self.db.execute(
            "SELECT 1 FROM study_retired WHERE course=? AND number=?", (course_key, number)).fetchone())

    def document_valid(self, record: dict, stop) -> bool:
        path = regular_path(Path(record["root"]) / "전사본" / f"{record['week']:02d}주차.md",
                            Path(record["root"]))
        proof = self.db.execute("SELECT sha256 FROM study_weeks WHERE path=?", (str(path),)).fetchone()
        return bool(proof and path.is_file() and file_hash(path, stop) == proof[0])

    def put(self, record: dict) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO study_assets VALUES (?,?,?,?,?)",
                            (record["key"], record["course_key"], record["root"], record["week"],
                             json.dumps(record, ensure_ascii=False, allow_nan=False)))

    def register(self, item: StudyItem, root: Path) -> dict:
        existing = self.get(item.key)
        if existing is not None:
            if existing["root"] != str(root.resolve()):
                raise StudyError("이 강의의 기존 결과 위치가 다릅니다. 기존 저장 위치로 실행해 주세요.")
            if existing.get("remote_signature", "") != item.remote_signature:
                # Do not silently reuse the old transcript for a changed LMS entry.
                existing["stale"] = True
                existing["remote_signature"] = item.remote_signature
                self.put(existing)
            return existing
        record = {"key": item.key, "course_key": item.course_key, "course_name": item.course,
                  "root": str(root.resolve()), "week": item.week, "number": item.number,
                  "title": item.title, "remote_signature": item.remote_signature,
                  "status": "pending", "source_state": "not_processed"}
        self.put(record)
        return record

    def render_week(self, record: dict, stop) -> tuple[Path, str]:
        check_stop(stop)
        root = regular_path(Path(record["root"]))
        path = regular_path(root / "전사본" / f"{record['week']:02d}주차.md", root)
        rows = self.db.execute("SELECT payload FROM study_assets WHERE course=? AND root=? AND week=?",
                               (record["course_key"], str(root), record["week"])).fetchall()
        records = sorted((json.loads(row[0]) for row in rows), key=_sort_record)
        valid = [entry for entry in records if entry.get("segments") and not entry.get("stale")]
        pending = [entry["number"] for entry in records if entry not in valid]
        lines = [f"# {record['course_name']} — {record['week']}주차", "",
                 "자동 음성인식 원문입니다. 오인식이 있을 수 있으며 요약·번역·자동 교정하지 않았습니다.",
                 "타임스탬프는 각 강의 음성의 원래 시간축입니다.",
                 "포함 차시: " + (", ".join(entry["number"] for entry in valid) or "없음")]
        if pending:
            lines.append("미완료·보류 차시: " + ", ".join(pending))
        lines += ["", "---", ""]
        for entry in valid:
            lines += [f"## {entry['title']}", ""]
            if entry.get('timestamp_adjustments'):
                lines += ["마지막 구간의 ASR 종료시각을 실제 음성 끝에 맞췄습니다. 전사 문장은 그대로입니다.", ""]
            lines += [f"[{timestamp(part['start'])}–{timestamp(part['end'])}] {part['text']}"
                      for part in entry["segments"]]
            lines += ["", "---", ""]
        data = "\n".join(lines).encode("utf-8")
        wanted = hashlib.sha256(data).hexdigest()
        if path.exists():
            previous = self.db.execute("SELECT sha256 FROM study_weeks WHERE path=?", (str(path),)).fetchone()
            current = file_hash(path, stop)
            if current != wanted and (not previous or current != previous[0]):
                raise StudyError("주차 MD가 외부에서 수정되었거나 같은 이름의 파일이 있습니다. 파일을 보존합니다.")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = regular_path(path.with_suffix(".md.partial"), root)
        with temporary.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        check_stop(stop)
        temporary.replace(path)
        if file_hash(path, stop) != wanted:
            raise StudyError("주차 전사본 저장 검증에 실패했습니다. 원본은 보존합니다.")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO study_weeks VALUES (?,?)", (str(path), wanted))
        return path, wanted
