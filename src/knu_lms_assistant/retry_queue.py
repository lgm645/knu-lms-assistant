"""Deterministic two-pass queue for lessons whose attendance is not confirmed."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from typing import Iterable

from .lesson_rules import sort_lessons
from .models import Lesson


class QueuePass(StrEnum):
    PRIMARY = "primary"
    RETRY = "retry"


class QueuePhase(StrEnum):
    PRIMARY = "primary"
    RETRY = "retry"
    FINISHED = "finished"


class LessonOutcome(StrEnum):
    ATTENDED = "attended"
    DEFERRED = "deferred"
    FINAL_HOLD = "final_hold"


@dataclass(frozen=True, slots=True)
class AttendanceRetryPolicy:
    """Retry the status check three times after its initial attempt by default."""

    max_retries: int = 3
    delay_seconds: float = 3.0

    def __post_init__(self) -> None:
        if self.max_retries < 0:
            raise ValueError("max_retries must not be negative")
        if self.delay_seconds < 0:
            raise ValueError("delay_seconds must not be negative")

    @property
    def max_attempts(self) -> int:
        return self.max_retries + 1

    def should_retry_after(self, failed_attempt_number: int) -> bool:
        """Return whether another click/check follows this failed attempt.

        Attempt numbers are one-based.  With the default policy, failures after
        attempts 1, 2, and 3 are retried; failure after attempt 4 is final for
        the current queue pass.
        """

        if failed_attempt_number < 1:
            raise ValueError("failed_attempt_number must be one or greater")
        return failed_attempt_number < self.max_attempts

    def attempt_numbers(self) -> range:
        return range(1, self.max_attempts + 1)


@dataclass(frozen=True, slots=True)
class QueueItem:
    lesson: Lesson
    queue_pass: QueuePass


@dataclass(frozen=True, slots=True)
class QueueRecord:
    lesson_id: str
    outcome: LessonOutcome
    queue_pass: QueuePass
    detail: str = ""


@dataclass(frozen=True, slots=True)
class QueueSummary:
    attended_ids: tuple[str, ...]
    final_hold_ids: tuple[str, ...]
    records: tuple[QueueRecord, ...]


class LessonRetryQueue:
    """Process the main list once, then retry only deferred lessons once.

    A caller obtains a lesson with :meth:`next_item` and must resolve it through
    :meth:`mark_attended` or :meth:`mark_unconfirmed` before requesting another.
    This prevents accidental navigation that loses the result for a lesson.
    """

    def __init__(self, lessons: Iterable[Lesson]) -> None:
        ordered = sort_lessons(lessons)
        identifiers = [lesson.lesson_id for lesson in ordered]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("lesson_id values must be unique")

        self._primary: deque[Lesson] = deque(ordered)
        self._retry: deque[Lesson] = deque()
        self._current: QueueItem | None = None
        self._phase = QueuePhase.PRIMARY
        self._records: list[QueueRecord] = []
        self._attended_ids: list[str] = []
        self._final_hold_ids: list[str] = []

    @property
    def phase(self) -> QueuePhase:
        return self._phase

    @property
    def current(self) -> QueueItem | None:
        return self._current

    @property
    def is_finished(self) -> bool:
        return self._phase is QueuePhase.FINISHED

    @property
    def remaining_count(self) -> int:
        return len(self._primary) + len(self._retry) + (self._current is not None)

    def next_item(self) -> QueueItem | None:
        if self._current is not None:
            raise RuntimeError("resolve the current lesson before requesting the next")

        if self._phase is QueuePhase.PRIMARY and not self._primary:
            self._phase = QueuePhase.RETRY

        if self._phase is QueuePhase.PRIMARY:
            lesson = self._primary.popleft()
            queue_pass = QueuePass.PRIMARY
        elif self._phase is QueuePhase.RETRY and self._retry:
            lesson = self._retry.popleft()
            queue_pass = QueuePass.RETRY
        else:
            self._phase = QueuePhase.FINISHED
            return None

        self._current = QueueItem(lesson=lesson, queue_pass=queue_pass)
        return self._current

    def mark_attended(self, detail: str = "") -> QueueRecord:
        item = self._require_current()
        record = QueueRecord(
            lesson_id=item.lesson.lesson_id,
            outcome=LessonOutcome.ATTENDED,
            queue_pass=item.queue_pass,
            detail=detail,
        )
        self._records.append(record)
        self._attended_ids.append(item.lesson.lesson_id)
        self._current = None
        return record

    def mark_unconfirmed(self, detail: str = "") -> QueueRecord:
        item = self._require_current()
        if item.queue_pass is QueuePass.PRIMARY:
            outcome = LessonOutcome.DEFERRED
            self._retry.append(item.lesson)
        else:
            outcome = LessonOutcome.FINAL_HOLD
            self._final_hold_ids.append(item.lesson.lesson_id)

        record = QueueRecord(
            lesson_id=item.lesson.lesson_id,
            outcome=outcome,
            queue_pass=item.queue_pass,
            detail=detail,
        )
        self._records.append(record)
        self._current = None
        return record

    def summary(self) -> QueueSummary:
        if not self.is_finished:
            raise RuntimeError("summary is available only after the queue is finished")
        return QueueSummary(
            attended_ids=tuple(self._attended_ids),
            final_hold_ids=tuple(self._final_hold_ids),
            records=tuple(self._records),
        )

    def _require_current(self) -> QueueItem:
        if self._current is None:
            raise RuntimeError("there is no current lesson to resolve")
        return self._current
