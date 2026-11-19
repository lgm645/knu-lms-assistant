"""Pure domain models shared by the UI and browser automation layers."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum


class AttendanceStatus(StrEnum):
    """Normalized attendance state for a lesson.

    The LMS has used more than one label for an unfinished lesson over time.
    Keeping the browser-facing text out of the rest of the application makes the
    queue rules deterministic and straightforward to test.
    """

    UNKNOWN = "unknown"
    INCOMPLETE = "incomplete"
    IN_PROGRESS = "in_progress"
    ATTENDED = "attended"
    COMPLETED = "completed"
    SCHEDULED = "scheduled"
    ON_HOLD = "on_hold"
    ERROR = "error"

    @property
    def is_complete(self) -> bool:
        return self in {self.ATTENDED, self.COMPLETED}

    @property
    def is_watch_candidate(self) -> bool:
        return self in {self.UNKNOWN, self.INCOMPLETE, self.IN_PROGRESS}

    @classmethod
    def from_lms_text(cls, value: str | None) -> "AttendanceStatus":
        """Convert common Korean LMS labels to a normalized state.

        Negative labels are deliberately checked before ``출석`` because text
        such as ``미출석`` contains the positive word as a substring.
        """

        if value is None:
            return cls.UNKNOWN

        normalized = "".join(value.split()).casefold()
        if not normalized or normalized in {"-", "--"}:
            return cls.INCOMPLETE

        if any(
            token in normalized
            for token in (
                "미출석",
                "결석",
                "미결",
                "미완료",
                "미수강",
                "미인정",
                "불인정",
            )
        ):
            return cls.INCOMPLETE
        if any(token in normalized for token in ("예정", "기간전", "오픈전")):
            return cls.SCHEDULED
        if "보류" in normalized:
            return cls.ON_HOLD
        if any(token in normalized for token in ("오류", "실패")):
            return cls.ERROR
        if "출석" in normalized:
            return cls.ATTENDED
        if "완료" in normalized:
            return cls.COMPLETED
        if any(token in normalized for token in ("진행", "학습중", "재생중")):
            return cls.IN_PROGRESS
        return cls.UNKNOWN


class RunMode(StrEnum):
    WATCH = "watch"
    DOWNLOAD = "download"


class RunState(StrEnum):
    IDLE = "idle"
    PREPARING = "preparing"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Course:
    """A course entry exposed by the LMS course menu."""

    course_id: str
    name: str
    url: str

    def __post_init__(self) -> None:
        if not self.course_id.strip():
            raise ValueError("course_id must not be empty")
        if not self.name.strip():
            raise ValueError("course name must not be empty")


@dataclass(frozen=True, slots=True)
class Lesson:
    """One video row from the lecture-room list.

    ``source_index`` is the zero-based DOM/list position.  It is authoritative
    when present: lesson numbers can be missing or discontinuous, so callers
    must not synthesize a next lesson by incrementing ``week``/``sequence``.
    """

    lesson_id: str
    course_name: str
    title: str
    url: str
    source_index: int | None = None
    week: int | None = None
    sequence: int | None = None
    status: AttendanceStatus = AttendanceStatus.UNKNOWN
    available: bool = True
    downloadable: bool = True
    opens_at: datetime | None = None
    closes_at: datetime | None = None
    media_url: str | None = None
    duration_seconds: float | None = None
    # The displayed number can use a named suffix ("7-extra"), while the
    # numeric LMS metadata still identifies it as that week's fourth lesson.
    sequence_label: str | None = None

    def __post_init__(self) -> None:
        if not self.lesson_id.strip():
            raise ValueError("lesson_id must not be empty")
        if not self.course_name.strip():
            raise ValueError("course_name must not be empty")
        if not self.title.strip():
            raise ValueError("lesson title must not be empty")
        if self.source_index is not None and self.source_index < 0:
            raise ValueError("source_index must be zero or greater")
        if self.week is not None and self.week < 0:
            raise ValueError("week must be zero or greater")
        if self.sequence is not None and self.sequence < 0:
            raise ValueError("sequence must be zero or greater")
        if self.sequence_label is not None and self.sequence_label != "extra":
            raise ValueError("sequence_label must be 'extra' or None")
        if self.duration_seconds is not None and self.duration_seconds < 0:
            raise ValueError("duration_seconds must be zero or greater")
        if (
            self.opens_at is not None
            and self.closes_at is not None
            and self.opens_at > self.closes_at
        ):
            raise ValueError("opens_at must not be after closes_at")

    @property
    def number(self) -> str | None:
        if self.week is None:
            return None
        if self.sequence_label is not None:
            return f"{self.week}-{self.sequence_label}"
        if self.sequence is None:
            return None
        return f"{self.week}-{self.sequence}"

    # Browser adapters often use DOM-oriented names. These read-only aliases
    # avoid forcing a second conversion object at the adapter boundary.
    @property
    def href(self) -> str:
        return self.url

    @property
    def raw_title(self) -> str:
        return self.title

    @property
    def order(self) -> int | None:
        return self.source_index

    @property
    def accessible(self) -> bool:
        return self.available

    @property
    def duration(self) -> float | None:
        return self.duration_seconds

    def is_available_at(self, moment: datetime) -> bool:
        if not self.available:
            return False
        if self.opens_at is not None and moment < self.opens_at:
            return False
        if self.closes_at is not None and moment > self.closes_at:
            return False
        return True

    def with_status(self, status: AttendanceStatus) -> "Lesson":
        return replace(self, status=status)
