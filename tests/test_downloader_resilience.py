from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from knu_lms_assistant.downloader import (
    PassiveMediaDownloader,
    RangeManifest,
    is_probable_mp4,
    merge_ranges,
)
from knu_lms_assistant.paths import partial_download_path


MP4_BYTES = (
    b"\x00\x00\x00\x18ftypisom"
    b"\x00\x00\x02\x00isomiso2"
    b"\x00\x00\x00\x08free"
    b"fixture-media-payload"
)


def make_downloader(logs: list[str] | None = None) -> PassiveMediaDownloader:
    messages = logs if logs is not None else []
    return PassiveMediaDownloader(
        stop_signal=threading.Event(),
        log=messages.append,
        progress=lambda _received, _total: None,
    )


class MergeRangesTests(unittest.TestCase):
    def test_sorts_and_merges_overlapping_adjacent_and_nested_ranges(self) -> None:
        ranges = [[10, 12], [0, 2], [3, 5], [11, 20], [30, 30], [14, 16]]
        original = [item.copy() for item in ranges]

        self.assertEqual(merge_ranges(ranges), [[0, 5], [10, 20], [30, 30]])
        self.assertEqual(ranges, original, "merge_ranges must not mutate its caller")

    def test_empty_ranges_stay_empty(self) -> None:
        self.assertEqual(merge_ranges([]), [])


class RangeManifestTests(unittest.TestCase):
    def test_round_trip_canonicalizes_ranges_and_reports_completion(self) -> None:
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "video.part.json"
            manifest = RangeManifest(
                total_size=21,
                validator='"fixture-etag"',
                source="https://fixture.test/media/ssmovie.mp4",
                ranges=[[10, 20], [0, 4], [5, 9]],
            )

            manifest.save(path)
            loaded = RangeManifest.load(path)

            self.assertEqual(loaded.ranges, [[0, 20]])
            self.assertEqual(loaded.covered_bytes, 21)
            self.assertTrue(loaded.complete)
            self.assertEqual(loaded.validator, '"fixture-etag"')
            self.assertEqual(loaded.source, manifest.source)
            self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_corrupt_or_structurally_invalid_json_fails_closed(self) -> None:
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "video.part.json"
            for raw in (
                "{not json",
                json.dumps({"total_size": "not-an-int", "ranges": [[0, 3]]}),
                json.dumps({"total_size": 4, "ranges": [[0, "bad"]]}),
            ):
                with self.subTest(raw=raw):
                    path.write_text(raw, encoding="utf-8")
                    self.assertEqual(RangeManifest.load(path), RangeManifest())

    def test_gaps_and_out_of_bounds_ranges_are_not_complete(self) -> None:
        self.assertFalse(RangeManifest(total_size=10, ranges=[[0, 4], [6, 9]]).complete)
        self.assertFalse(RangeManifest(total_size=10, ranges=[[0, 10]]).complete)
        self.assertFalse(RangeManifest(total_size=None, ranges=[[0, 9]]).complete)


class Mp4ValidationTests(unittest.TestCase):
    def test_recognizes_an_ftyp_box_near_the_start(self) -> None:
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "fixture.mp4"
            path.write_bytes(MP4_BYTES)
            self.assertTrue(is_probable_mp4(path))

    def test_rejects_missing_short_and_late_ftyp_headers(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            missing = root / "missing.mp4"
            short = root / "short.mp4"
            invalid = root / "invalid.mp4"
            late = root / "late.mp4"
            short.write_bytes(b"ftyp")
            invalid.write_bytes(b"\x00\x00\x00\x18not-a-media-container")
            late.write_bytes(b"\x00" * 40 + b"ftyp" + b"\x00" * 20)

            self.assertFalse(is_probable_mp4(missing))
            self.assertFalse(is_probable_mp4(short))
            self.assertFalse(is_probable_mp4(invalid))
            self.assertFalse(is_probable_mp4(late))


class PartialDownloadRecoveryTests(unittest.TestCase):
    @staticmethod
    def _sidecar_for(target: Path) -> tuple[Path, Path]:
        part = partial_download_path(target)
        return part, part.with_name(part.name + ".json")

    def test_complete_valid_partial_is_promoted_and_sidecar_removed(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            part, sidecar = self._sidecar_for(target)
            part.write_bytes(MP4_BYTES)
            RangeManifest(
                total_size=len(MP4_BYTES),
                source="https://fixture.test/ssmovie.mp4",
                ranges=[[0, len(MP4_BYTES) - 1]],
            ).save(sidecar)

            result = make_downloader()._prepare_target(target)

            self.assertIsNotNone(result)
            assert result is not None
            self.assertEqual(result.message, "완료된 임시파일 복구")
            self.assertEqual(result.bytes_written, len(MP4_BYTES))
            self.assertEqual(target.read_bytes(), MP4_BYTES)
            self.assertFalse(part.exists())
            self.assertFalse(sidecar.exists())

    def test_oversized_partial_is_not_promoted_as_a_complete_download(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            part, sidecar = self._sidecar_for(target)
            part.write_bytes(MP4_BYTES + b"stale-trailing-bytes")
            RangeManifest(
                total_size=len(MP4_BYTES),
                ranges=[[0, len(MP4_BYTES) - 1]],
            ).save(sidecar)

            result = make_downloader()._prepare_target(target)

            self.assertIsNone(result)
            self.assertFalse(target.exists())
            self.assertTrue(part.exists())

    def test_incomplete_partial_and_manifest_are_preserved_for_later_ranges(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            part, sidecar = self._sidecar_for(target)
            received = MP4_BYTES[:20]
            part.write_bytes(received)
            RangeManifest(
                total_size=len(MP4_BYTES),
                validator='"v1"',
                ranges=[[0, len(received) - 1]],
            ).save(sidecar)

            result = make_downloader()._prepare_target(target)

            self.assertIsNone(result)
            self.assertEqual(part.read_bytes(), received)
            loaded = RangeManifest.load(sidecar)
            self.assertEqual(loaded.ranges, [[0, len(received) - 1]])
            self.assertFalse(loaded.complete)

    def test_manifest_without_partial_file_is_reset(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            part, sidecar = self._sidecar_for(target)
            RangeManifest(total_size=10, ranges=[[0, 4]]).save(sidecar)

            self.assertIsNone(make_downloader()._prepare_target(target))

            self.assertFalse(part.exists())
            self.assertEqual(RangeManifest.load(sidecar), RangeManifest())

    def test_existing_non_mp4_is_backed_up_instead_of_overwritten(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            target.write_bytes(b"not an mp4 file")
            logs: list[str] = []

            self.assertIsNone(make_downloader(logs)._prepare_target(target))

            backups = list(target.parent.glob("lecture.mp4.corrupt-*") )
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), b"not an mp4 file")
            self.assertFalse(target.exists())
            self.assertTrue(any("보존 이름으로 이동" in message for message in logs))


if __name__ == "__main__":
    unittest.main()
