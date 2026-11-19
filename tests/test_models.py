from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from knu_lms_assistant.models import AttendanceStatus, Course, Lesson


class AttendanceStatusTests(unittest.TestCase):
    def test_normalizes_korean_lms_labels(self) -> None:
        cases = {
            "출석": AttendanceStatus.ATTENDED,
            "완료 ✓": AttendanceStatus.COMPLETED,
            "미출석": AttendanceStatus.INCOMPLETE,
            "출석 미인정": AttendanceStatus.INCOMPLETE,
            "미결": AttendanceStatus.INCOMPLETE,
            "예정": AttendanceStatus.SCHEDULED,
            "학습 중": AttendanceStatus.IN_PROGRESS,
            "-": AttendanceStatus.INCOMPLETE,
            None: AttendanceStatus.UNKNOWN,
        }
        for label, expected in cases.items():
            with self.subTest(label=label):
                self.assertIs(AttendanceStatus.from_lms_text(label), expected)

    def test_completion_and_watch_candidate_flags(self) -> None:
        self.assertTrue(AttendanceStatus.ATTENDED.is_complete)
        self.assertTrue(AttendanceStatus.COMPLETED.is_complete)
        self.assertFalse(AttendanceStatus.INCOMPLETE.is_complete)
        self.assertTrue(AttendanceStatus.INCOMPLETE.is_watch_candidate)
        self.assertFalse(AttendanceStatus.ON_HOLD.is_watch_candidate)


class LessonModelTests(unittest.TestCase):
    def test_extra_label_keeps_numeric_lms_metadata_separate(self) -> None:
        lesson = Lesson(
            lesson_id="extra", course_name="신호및시스템", title="7-extra 추가 강의",
            url="https://example.test/extra", week=7, sequence=4,
            sequence_label="extra", source_index=3,
        )
        self.assertEqual(lesson.number, "7-extra")
        self.assertEqual(lesson.sequence, 4)
        self.assertEqual(lesson.with_status(AttendanceStatus.ATTENDED).number, "7-extra")

    def test_extra_without_numeric_metadata_has_a_display_number(self) -> None:
        lesson = Lesson(
            lesson_id="extra", course_name="신호및시스템", title="7-extra 추가 강의",
            url="https://example.test/extra", week=7, sequence_label="extra",
        )
        self.assertEqual(lesson.number, "7-extra")
        self.assertIsNone(lesson.sequence)

    def test_availability_window_is_inclusive(self) -> None:
        now = datetime(2026, 9, 6, 12, tzinfo=timezone.utc)
        lesson = Lesson(
            lesson_id="lesson-1",
            course_name="신호및시스템",
            title="1-1 신호의 소개",
            url="https://example.test/lesson-1",
            week=1,
            sequence=1,
            opens_at=now,
            closes_at=now + timedelta(hours=1),
        )
        self.assertTrue(lesson.is_available_at(now))
        self.assertTrue(lesson.is_available_at(now + timedelta(hours=1)))
        self.assertFalse(lesson.is_available_at(now - timedelta(microseconds=1)))
        self.assertEqual(lesson.number, "1-1")

    def test_models_validate_required_fields(self) -> None:
        with self.assertRaises(ValueError):
            Course(course_id="", name="신호및시스템", url="https://example.test")
        with self.assertRaises(ValueError):
            Lesson(
                lesson_id="lesson-1",
                course_name="신호및시스템",
                title="1-1 소개",
                url="https://example.test",
                source_index=-1,
            )


if __name__ == "__main__":
    unittest.main()
