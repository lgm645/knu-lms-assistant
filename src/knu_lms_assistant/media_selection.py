"""Download-only media selection; never changes playback or attendance."""
from __future__ import annotations

import math
from urllib.parse import unquote, urlsplit


def is_mp4_url(url: str) -> bool:
    """Recognize an MP4 path without rewriting the actual request URL."""
    try:
        return unquote(urlsplit(url).path).casefold().endswith(".mp4")
    except (TypeError, ValueError):
        return False


def is_main_duration(duration: float, expected: float | None = None) -> bool:
    # A filename, even ssmovie.mp4, is not evidence against a short loader.
    # Missing LMS duration still requires loaded media longer than two seconds.
    try:
        if not math.isfinite(duration) or duration <= 2.0:
            return False
        if expected is None:
            return True
        if not math.isfinite(expected) or expected <= 0:
            return False
        return abs(duration - expected) <= max(2.0, expected * 0.05)
    except (TypeError, ValueError):
        return False
