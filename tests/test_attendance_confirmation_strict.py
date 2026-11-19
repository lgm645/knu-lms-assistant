from __future__ import annotations

import unittest

from knu_lms_assistant.lms_navigator import LmsNavigator


class _TextOnlyNavigator(LmsNavigator):
    """Exercise the status parser without opening a browser or LMS session."""

    def __init__(self, text: str) -> None:
        self._text = text

    def progress_status_text(self) -> str:
        return self._text


class StrictAttendanceConfirmationTests(unittest.TestCase):
    def test_help_copy_does_not_turn_an_empty_status_into_attendance(self) -> None:
        false_positive_texts = (
            "학습 진행 상태: - 학습 완료 후 출석 확인",
            "학습 진행 상태: - 완료 후 출석 확인",
            "학습 진행 상태: 상태: 완료 출석 확인",
            "학습 진행 상태: 미결 강의를 완료한 뒤 출석 확인",
        )
        for text in false_positive_texts:
            with self.subTest(text=text):
                self.assertFalse(_TextOnlyNavigator(text).attendance_is_confirmed())

    def test_only_a_standalone_attendance_value_is_accepted(self) -> None:
        for text in (
            "학습 진행 상태: 출석",
            "학습 진행 상태  출석  학습 상태 확인",
        ):
            with self.subTest(text=text):
                self.assertTrue(_TextOnlyNavigator(text).attendance_is_confirmed())

    def test_negative_attendance_value_wins_over_positive_substring(self) -> None:
        for text in (
            "학습 진행 상태: 미출석",
            "학습 진행 상태: 출석 미인정",
            "학습 진행 상태: 출석 불인정",
            "학습 진행 상태: 출석(불인정)",
            "학습 진행 상태: 미수강",
        ):
            with self.subTest(text=text):
                self.assertFalse(_TextOnlyNavigator(text).attendance_is_confirmed())


if __name__ == "__main__":
    unittest.main()
