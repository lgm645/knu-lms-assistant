from __future__ import annotations

from pathlib import Path, PureWindowsPath
import unittest

from knu_lms_assistant.models import Lesson
from knu_lms_assistant.paths import (
    build_lesson_path,
    lesson_filename,
    partial_download_path,
    sanitize_extension,
    sanitize_filename_component,
)


def make_lesson(title: str = "1-1. 오티", **kwargs: object) -> Lesson:
    defaults: dict[str, object] = {
        "lesson_id": "lesson-1",
        "course_name": "신호및시스템 | 006 분반",
        "title": title,
        "url": "https://example.test/lesson-1",
        "week": 1,
        "sequence": 1,
    }
    defaults.update(kwargs)
    return Lesson(**defaults)  # type: ignore[arg-type]


class FilenameSanitizingTests(unittest.TestCase):
    def test_replaces_windows_invalid_characters_and_trailing_dots(self) -> None:
        value = '  신호:시스템 / 006? <분반>.  '
        self.assertEqual(
            sanitize_filename_component(value),
            "신호_시스템 _ 006_ _분반_",
        )

    def test_handles_reserved_names_and_empty_components(self) -> None:
        self.assertEqual(sanitize_filename_component("CON"), "_CON")
        self.assertEqual(sanitize_filename_component("nul.txt"), "_nul.txt")
        self.assertEqual(sanitize_filename_component("..."), "제목 없음")

    def test_preserves_and_normalizes_korean_unicode(self) -> None:
        decomposed = "신호"
        self.assertEqual(sanitize_filename_component(decomposed), "신호")


class LessonPathTests(unittest.TestCase):
    def test_requested_flat_course_and_lesson_filename(self) -> None:
        path = build_lesson_path(Path("D:/강의"), make_lesson())
        windows_path = PureWindowsPath(path)
        self.assertEqual(windows_path.parent.name, "신호및시스템 _ 006 분반")
        self.assertEqual(windows_path.name, "1-1. 오티.mp4")

    def test_does_not_duplicate_scraped_lesson_number(self) -> None:
        self.assertEqual(lesson_filename(make_lesson("1-1 신호의 소개")), "1-1. 신호의 소개.mp4")

    def test_extra_uses_display_number_not_numeric_metadata(self) -> None:
        lesson = make_lesson(
            "7-extra 신호 및 시스템(부분재개발_260417)",
            week=7, sequence=4, sequence_label="extra",
        )
        self.assertEqual(lesson_filename(lesson), "7-extra. 신호 및 시스템(부분재개발_260417).mp4")

    def test_extra_filename_also_supports_older_adapter_metadata(self) -> None:
        lesson = make_lesson("7-extra. 신호 및 시스템", week=7, sequence=4)
        self.assertEqual(lesson_filename(lesson), "7-extra. 신호 및 시스템.mp4")

    def test_extra_without_numeric_metadata_does_not_use_list_index_as_number(self) -> None:
        lesson = make_lesson(
            "7-extra 추가 강의", week=7, sequence=None, sequence_label="extra",
            source_index=23,
        )
        self.assertEqual(lesson_filename(lesson), "7-extra. 추가 강의.mp4")

    def test_sanitizes_title_and_supports_part_sidecar(self) -> None:
        filename = lesson_filename(make_lesson('1-1. 신호: "소개"?'))
        self.assertEqual(filename, "1-1. 신호_ _소개__.mp4")
        self.assertEqual(
            partial_download_path(Path("D:/강의") / filename).name,
            f"{filename}.part",
        )

    def test_extension_validation(self) -> None:
        self.assertEqual(sanitize_extension("MP4"), ".mp4")
        with self.assertRaises(ValueError):
            sanitize_extension(".mp4.exe")

    def test_enforces_component_length(self) -> None:
        filename = lesson_filename(make_lesson("1-1 " + "가" * 500), max_length=80)
        self.assertLessEqual(len(filename), 80)
        self.assertTrue(filename.endswith(".mp4"))


if __name__ == "__main__":
    unittest.main()
