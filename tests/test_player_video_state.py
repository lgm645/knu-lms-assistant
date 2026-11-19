from __future__ import annotations

import math
import unittest

from knu_lms_assistant.player import VideoState


def video_state(current_time: float, duration: float) -> VideoState:
    return VideoState(
        current_time=current_time,
        duration=duration,
        paused=False,
        ended=False,
        playback_rate=1.0,
        ready_state=4,
    )


class VideoStateProgressTests(unittest.TestCase):
    def test_reports_fractional_progress(self) -> None:
        self.assertAlmostEqual(video_state(15.0, 40.0).progress_percent, 37.5)

    def test_clamps_progress_to_zero_and_one_hundred(self) -> None:
        self.assertEqual(video_state(-5.0, 10.0).progress_percent, 0.0)
        self.assertEqual(video_state(15.0, 10.0).progress_percent, 100.0)

    def test_unknown_or_non_finite_duration_reports_zero(self) -> None:
        for duration in (0.0, -1.0, math.nan, math.inf, -math.inf):
            with self.subTest(duration=duration):
                self.assertEqual(video_state(5.0, duration).progress_percent, 0.0)

    def test_non_finite_current_time_does_not_report_false_completion(self) -> None:
        self.assertEqual(video_state(math.nan, 10.0).progress_percent, 0.0)


if __name__ == "__main__":
    unittest.main()
