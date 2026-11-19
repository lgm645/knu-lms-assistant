from __future__ import annotations

import unittest

from knu_lms_assistant.models import Lesson
from knu_lms_assistant.retry_queue import (
    AttendanceRetryPolicy,
    LessonOutcome,
    LessonRetryQueue,
    QueuePass,
    QueuePhase,
)


def make_lesson(number: int) -> Lesson:
    return Lesson(
        lesson_id=f"lesson-{number}",
        course_name="신호및시스템",
        title=f"1-{number} 강의 {number}",
        url=f"https://example.test/lesson-{number}",
        source_index=number - 1,
    )


class AttendanceRetryPolicyTests(unittest.TestCase):
    def test_default_is_initial_attempt_plus_three_retries(self) -> None:
        policy = AttendanceRetryPolicy()
        self.assertEqual(policy.max_attempts, 4)
        self.assertEqual(list(policy.attempt_numbers()), [1, 2, 3, 4])
        self.assertTrue(policy.should_retry_after(1))
        self.assertTrue(policy.should_retry_after(3))
        self.assertFalse(policy.should_retry_after(4))


class LessonRetryQueueTests(unittest.TestCase):
    def test_deferred_lessons_run_once_more_after_the_primary_pass(self) -> None:
        queue = LessonRetryQueue([make_lesson(3), make_lesson(1), make_lesson(2)])

        first = queue.next_item()
        assert first is not None
        self.assertEqual((first.lesson.lesson_id, first.queue_pass), ("lesson-1", QueuePass.PRIMARY))
        queue.mark_unconfirmed("three status-check retries exhausted")

        second = queue.next_item()
        assert second is not None
        self.assertEqual(second.lesson.lesson_id, "lesson-2")
        queue.mark_attended()

        third = queue.next_item()
        assert third is not None
        self.assertEqual(third.lesson.lesson_id, "lesson-3")
        queue.mark_attended()

        retry = queue.next_item()
        assert retry is not None
        self.assertEqual((retry.lesson.lesson_id, retry.queue_pass), ("lesson-1", QueuePass.RETRY))
        queue.mark_unconfirmed("retry pass still unconfirmed")

        self.assertIsNone(queue.next_item())
        self.assertIs(queue.phase, QueuePhase.FINISHED)
        summary = queue.summary()
        self.assertEqual(summary.attended_ids, ("lesson-2", "lesson-3"))
        self.assertEqual(summary.final_hold_ids, ("lesson-1",))
        self.assertEqual(
            [record.outcome for record in summary.records],
            [
                LessonOutcome.DEFERRED,
                LessonOutcome.ATTENDED,
                LessonOutcome.ATTENDED,
                LessonOutcome.FINAL_HOLD,
            ],
        )

    def test_deferred_lesson_can_succeed_on_retry(self) -> None:
        queue = LessonRetryQueue([make_lesson(1)])
        queue.next_item()
        queue.mark_unconfirmed()
        item = queue.next_item()
        assert item is not None
        self.assertIs(item.queue_pass, QueuePass.RETRY)
        queue.mark_attended()
        self.assertIsNone(queue.next_item())
        self.assertEqual(queue.summary().final_hold_ids, ())
        self.assertEqual(queue.summary().attended_ids, ("lesson-1",))

    def test_requires_each_current_lesson_to_be_resolved(self) -> None:
        queue = LessonRetryQueue([make_lesson(1)])
        with self.assertRaises(RuntimeError):
            queue.mark_attended()
        queue.next_item()
        with self.assertRaises(RuntimeError):
            queue.next_item()

    def test_duplicate_ids_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            LessonRetryQueue([make_lesson(1), make_lesson(1)])

    def test_empty_queue_finishes_cleanly(self) -> None:
        queue = LessonRetryQueue([])
        self.assertIsNone(queue.next_item())
        self.assertTrue(queue.is_finished)
        self.assertEqual(queue.summary().records, ())


if __name__ == "__main__":
    unittest.main()
