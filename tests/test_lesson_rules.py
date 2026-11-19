from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from knu_lms_assistant.lesson_rules import (
    lesson_title_without_number,
    parse_lesson_title,
    select_downloadable_lessons,
    select_watchable_lessons,
    sort_lessons,
)
from knu_lms_assistant.models import AttendanceStatus, Lesson


def make_lesson(
    lesson_id: str,
    title: str,
    *,
    source_index: int | None = None,
    status: AttendanceStatus = AttendanceStatus.INCOMPLETE,
    available: bool = True,
    downloadable: bool = True,
) -> Lesson:
    return Lesson(
        lesson_id=lesson_id,
        course_name="신호및시스템 | 006 분반",
        title=title,
        url=f"https://example.test/{lesson_id}",
        source_index=source_index,
        status=status,
        available=available,
        downloadable=downloadable,
    )


class LessonParsingTests(unittest.TestCase):
    def test_parses_numbered_titles(self) -> None:
        parsed = parse_lesson_title("  1-2. 신호의 소개 ")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual((parsed.week, parsed.sequence), (1, 2))
        self.assertEqual(parsed.title, "신호의 소개")

    def test_removes_only_a_leading_number(self) -> None:
        lesson = make_lesson("1", "1-1. 오티")
        self.assertEqual(lesson_title_without_number(lesson), "오티")
        plain = make_lesson("2", "신호 1-1 소개")
        self.assertEqual(lesson_title_without_number(plain), "신호 1-1 소개")

    def test_parses_extra_without_inventing_a_numeric_sequence(self) -> None:
        for prefix in ("7-extra", "7-EXTRA.", " 7 – extra:"):
            with self.subTest(prefix=prefix):
                parsed = parse_lesson_title(prefix + " 신호 및 시스템(부분재개발_260417)")
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(parsed.week, 7)
                self.assertIsNone(parsed.sequence)
                self.assertEqual(parsed.sequence_label, "extra")
                self.assertEqual(parsed.number, "7-extra")
                self.assertEqual(parsed.title, "신호 및 시스템(부분재개발_260417)")

    def test_extra_requires_a_complete_prefix_token(self) -> None:
        self.assertIsNone(parse_lesson_title("7-extravagant 강의"))
        self.assertIsNone(parse_lesson_title("본문의 7-extra 강의"))


class LessonOrderingTests(unittest.TestCase):
    def test_extra_stays_in_actual_list_position_for_watch_and_download(self) -> None:
        lessons = [
            make_lesson("next-week", "8-1 다음 주", source_index=4),
            make_lesson("extra", "7-extra 추가 강의", source_index=3),
            make_lesson("third", "7-3 세 번째", source_index=2),
            make_lesson("first", "7-1 첫 번째", source_index=0),
            make_lesson("second", "7-2 두 번째", source_index=1),
        ]
        expected = ["first", "second", "third", "extra", "next-week"]
        self.assertEqual([item.lesson_id for item in select_watchable_lessons(lessons)], expected)
        self.assertEqual([item.lesson_id for item in select_downloadable_lessons(lessons)], expected)

    def test_extra_fallback_is_after_week_numbers_without_dom_metadata(self) -> None:
        lessons = [
            make_lesson("next-week", "8-1 다음 주"),
            make_lesson("extra", "7-extra 추가 강의"),
            make_lesson("third", "7-3 세 번째"),
        ]
        self.assertEqual([item.lesson_id for item in sort_lessons(lessons)], ["third", "extra", "next-week"])

    def test_dom_order_wins_over_discontinuous_numbers(self) -> None:
        lessons = [
            make_lesson("third", "2-1 다음 주", source_index=2),
            make_lesson("first", "1-1 시작", source_index=0),
            make_lesson("second", "1-3 주차 마지막", source_index=1),
        ]
        self.assertEqual(
            [lesson.lesson_id for lesson in sort_lessons(lessons)],
            ["first", "second", "third"],
        )

    def test_number_is_a_deterministic_fallback(self) -> None:
        lessons = [
            make_lesson("10", "10-1 열 번째"),
            make_lesson("2b", "2-2 두 번째"),
            make_lesson("2a", "2-1 첫 번째"),
            make_lesson("other", "OT 안내"),
        ]
        self.assertEqual(
            [lesson.lesson_id for lesson in sort_lessons(lessons)],
            ["2a", "2b", "10", "other"],
        )


class LessonSelectionTests(unittest.TestCase):
    def test_watch_selects_only_accessible_unfinished_lessons(self) -> None:
        now = datetime(2026, 9, 6, 12, tzinfo=timezone.utc)
        unfinished = make_lesson("unfinished", "1-1 시작", source_index=0)
        complete = make_lesson(
            "complete",
            "1-2 완료",
            source_index=1,
            status=AttendanceStatus.ATTENDED,
        )
        scheduled = make_lesson(
            "scheduled",
            "2-1 예정",
            source_index=2,
            status=AttendanceStatus.SCHEDULED,
        )
        unavailable = make_lesson(
            "unavailable", "2-2 접근 불가", source_index=3, available=False
        )
        future = Lesson(
            lesson_id="future",
            course_name="신호및시스템",
            title="3-1 미래 강의",
            url="https://example.test/future",
            source_index=4,
            status=AttendanceStatus.INCOMPLETE,
            opens_at=now + timedelta(days=1),
        )
        selected = select_watchable_lessons(
            [future, unavailable, scheduled, complete, unfinished], at=now
        )
        self.assertEqual([lesson.lesson_id for lesson in selected], ["unfinished"])

    def test_download_includes_completed_but_honors_access(self) -> None:
        now = datetime(2026, 9, 6, 12, tzinfo=timezone.utc)
        complete = make_lesson(
            "complete",
            "1-1 완료",
            source_index=0,
            status=AttendanceStatus.ATTENDED,
        )
        no_download = make_lesson(
            "blocked", "1-2 저장 불가", source_index=1, downloadable=False
        )
        selected = select_downloadable_lessons([no_download, complete], at=now)
        self.assertEqual([lesson.lesson_id for lesson in selected], ["complete"])


if __name__ == "__main__":
    unittest.main()
