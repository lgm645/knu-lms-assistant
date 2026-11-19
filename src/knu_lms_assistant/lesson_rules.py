"""Ordering, parsing, and selection rules for LMS lessons."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Iterable

from .models import Lesson


_LESSON_PREFIX = re.compile(
    r"^\s*(?P<week>\d+)\s*[-\u2010-\u2015]\s*(?P<sequence>\d+|extra(?=\s|[.)\uff0e:]|$))"
    r"(?:\s*[.)\uff0e:]\s*|\s+)?(?P<title>.*)$",
    re.IGNORECASE,
)
_NATURAL_PART = re.compile(r"(\d+)")


@dataclass(frozen=True, slots=True)
class ParsedLessonTitle:
    week: int
    sequence: int | None
    title: str
    sequence_label: str | None = None

    @property
    def number(self) -> str:
        suffix = self.sequence_label if self.sequence_label is not None else self.sequence
        return f"{self.week}-{suffix}"


def parse_lesson_title(value: str) -> ParsedLessonTitle | None:
    """Parse numbered or extra lessons without inventing a numeric sequence."""

    match = _LESSON_PREFIX.match(value)
    if match is None:
        return None
    suffix = match.group("sequence").casefold()
    return ParsedLessonTitle(
        week=int(match.group("week")),
        sequence=int(suffix) if suffix.isdigit() else None,
        title=match.group("title").strip(),
        sequence_label="extra" if suffix == "extra" else None,
    )


def lesson_number(lesson: Lesson) -> str | None:
    """Return a scraped/parsed number without inventing a following lesson."""

    parsed = parse_lesson_title(lesson.title)
    # Older adapters can know only the numeric "4차시" metadata. Preserve an
    # explicit extra label in the title instead of saving that row as 7-4.
    if parsed is not None and parsed.sequence_label is not None:
        return parsed.number
    if lesson.number is not None:
        return lesson.number
    return parsed.number if parsed is not None else None


def lesson_title_without_number(lesson: Lesson) -> str:
    """Remove a leading lesson number so filenames do not duplicate it."""

    parsed = parse_lesson_title(lesson.title)
    if parsed is None or not parsed.title:
        return lesson.title.strip()
    return parsed.title


def _natural_text_key(value: str) -> tuple[tuple[int, object], ...]:
    parts: list[tuple[int, object]] = []
    for part in _NATURAL_PART.split(value.casefold()):
        if not part:
            continue
        if part.isdigit():
            parts.append((0, int(part)))
        else:
            parts.append((1, part))
    return tuple(parts)


def _fallback_order_key(lesson: Lesson) -> tuple[object, ...]:
    parsed = parse_lesson_title(lesson.title)
    week = lesson.week if lesson.week is not None else (parsed.week if parsed else None)
    sequence = (
        lesson.sequence
        if lesson.sequence is not None
        else (parsed.sequence if parsed else None)
    )
    return (
        week is None,
        week if week is not None else 0,
        sequence is None,
        sequence if sequence is not None else 0,
        _natural_text_key(lesson.title),
        lesson.lesson_id,
    )


def sort_lessons(lessons: Iterable[Lesson]) -> list[Lesson]:
    """Return lessons in their actual LMS list order.

    When every row has ``source_index``, that order wins even if numbering is
    discontinuous.  If an adapter could not capture list indices, a natural
    week/sequence order is used as a deterministic fallback.
    """

    materialized = list(lessons)
    if materialized and all(item.source_index is not None for item in materialized):
        return sorted(
            materialized,
            key=lambda item: (item.source_index, item.lesson_id),  # type: ignore[arg-type]
        )
    return sorted(materialized, key=_fallback_order_key)


def select_watchable_lessons(
    lessons: Iterable[Lesson],
    *,
    at: datetime | None = None,
) -> list[Lesson]:
    """Select currently accessible, unfinished lessons in visible list order."""

    moment = at or datetime.now().astimezone()
    return [
        lesson
        for lesson in sort_lessons(lessons)
        if lesson.is_available_at(moment) and lesson.status.is_watch_candidate
    ]


def select_downloadable_lessons(
    lessons: Iterable[Lesson],
    *,
    at: datetime | None = None,
) -> list[Lesson]:
    """Select accessible videos for download, regardless of attendance state."""

    moment = at or datetime.now().astimezone()
    return [
        lesson
        for lesson in sort_lessons(lessons)
        if lesson.downloadable and lesson.is_available_at(moment)
    ]
