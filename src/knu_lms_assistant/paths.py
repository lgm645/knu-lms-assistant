"""Safe, deterministic Windows paths for downloaded lecture videos."""

from __future__ import annotations

import os
from pathlib import Path
import re
import unicodedata

from .lesson_rules import lesson_number, lesson_title_without_number
from .models import Lesson


_INVALID_WINDOWS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_REPEATED_WHITESPACE = re.compile(r"\s+")
_RESERVED_WINDOWS_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


def sanitize_filename_component(
    value: str,
    *,
    replacement: str = "_",
    fallback: str = "제목 없음",
    max_length: int = 160,
) -> str:
    """Return one Windows-safe filename or directory component.

    Path separators, control characters, trailing dots/spaces, and reserved DOS
    device names are handled.  Unicode is normalized to NFC so Korean filenames
    remain stable across scraped text and the local filesystem.
    """

    if max_length < 1:
        raise ValueError("max_length must be positive")
    if not replacement or _INVALID_WINDOWS_CHARS.search(replacement):
        raise ValueError("replacement must be a non-empty, filename-safe string")

    normalized = unicodedata.normalize("NFC", value)
    normalized = _INVALID_WINDOWS_CHARS.sub(replacement, normalized)
    normalized = _REPEATED_WHITESPACE.sub(" ", normalized).strip(" .")
    normalized = normalized[:max_length].rstrip(" .")

    if not normalized or normalized in {".", ".."}:
        normalized = fallback[:max_length].rstrip(" .") or "_"

    # Windows reserves these names even when they are followed by an extension.
    first_segment = normalized.split(".", 1)[0].upper()
    if first_segment in _RESERVED_WINDOWS_NAMES:
        normalized = f"_{normalized}"
        normalized = normalized[:max_length].rstrip(" .")

    return normalized


def sanitize_extension(extension: str) -> str:
    """Normalize a simple extension such as ``mp4`` or ``.mp4``."""

    raw = extension.removeprefix(".").strip()
    if not raw or not raw.isalnum():
        raise ValueError("extension must contain only letters and digits")
    return f".{raw.lower()}"


def course_directory(base_directory: str | os.PathLike[str], course_name: str) -> Path:
    """Build (but do not create) the selected course's download directory."""

    return Path(base_directory) / sanitize_filename_component(course_name)


def lesson_filename(
    lesson: Lesson,
    *,
    extension: str = ".mp4",
    max_length: int = 220,
) -> str:
    """Build ``1-1. 오티.mp4`` or ``7-extra. 제목.mp4`` from the displayed number."""

    suffix = sanitize_extension(extension)
    number = lesson_number(lesson)
    if number is None:
        number = (
            str(lesson.source_index + 1)
            if lesson.source_index is not None
            else "강의"
        )
    safe_number = sanitize_filename_component(number, fallback="강의", max_length=30)
    prefix = f"{safe_number}. "
    available_title_length = max_length - len(prefix) - len(suffix)
    if available_title_length < 1:
        raise ValueError("max_length is too short for the lesson filename")
    safe_title = sanitize_filename_component(
        lesson_title_without_number(lesson),
        max_length=available_title_length,
    )
    return f"{prefix}{safe_title}{suffix}"


def build_lesson_path(
    base_directory: str | os.PathLike[str],
    lesson: Lesson,
    *,
    extension: str = ".mp4",
) -> Path:
    """Build the requested flat ``course name / numbered title`` path."""

    return course_directory(base_directory, lesson.course_name) / lesson_filename(
        lesson,
        extension=extension,
    )


def partial_download_path(target: str | os.PathLike[str]) -> Path:
    """Use a sidecar name that cannot be mistaken for a finished video."""

    path = Path(target)
    return path.with_name(f"{path.name}.part")
