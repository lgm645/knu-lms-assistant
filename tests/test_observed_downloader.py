from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import threading
import unittest

from knu_lms_assistant.errors import DownloadIncompleteError
from knu_lms_assistant.observed_downloader import (
    ObservedMediaRequest,
    ObservedRequestDownloader,
    ResumeMetadata,
    _origin,
    _full_url_digest,
    _url_digest,
    _validator_digest,
    validate_mp4_structure,
)
from knu_lms_assistant.paths import partial_download_path


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


MEDIA_BYTES = (
    _box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2")
    + _box(b"mdat", bytes(range(256)) * 32)
    + _box(b"moov", b"")
)


class _MediaHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    seen_ranges: list[str] = []
    etag = '"fixture-v1"'

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = self.path.partition("?")[0]
        if path == "/redirect":
            self.send_response(302)
            self.send_header(
                "Location",
                f"http://localhost:{self.server.server_port}/ssmovie.mp4",
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path not in {"/ssmovie.mp4", "/lecture-ot.mp4"}:
            self.send_error(404)
            return

        raw_range = self.headers.get("Range", "")
        self.seen_ranges.append(raw_range)
        start = 0
        if raw_range.startswith("bytes=") and raw_range.endswith("-"):
            start = int(raw_range[6:-1])
        if start >= len(MEDIA_BYTES):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{len(MEDIA_BYTES)}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        body = MEDIA_BYTES[start:]
        if raw_range:
            self.send_response(206)
            self.send_header(
                "Content-Range",
                f"bytes {start}-{len(MEDIA_BYTES) - 1}/{len(MEDIA_BYTES)}",
            )
        else:
            self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", self.etag)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


class ObservedDownloaderTests(unittest.TestCase):
    server: ThreadingHTTPServer
    server_thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _MediaHandler)
        cls.server.daemon_threads = True
        cls.server.block_on_close = False
        cls.server_thread = threading.Thread(
            target=cls.server.serve_forever,
            daemon=True,
        )
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=5)

    def setUp(self) -> None:
        _MediaHandler.seen_ranges.clear()
        _MediaHandler.etag = '"fixture-v1"'
        self.logs: list[str] = []
        self.progress: list[tuple[int, int | None]] = []
        self.downloader = ObservedRequestDownloader(
            threading.Event(),
            self.logs.append,
            lambda received, total: self.progress.append((received, total)),
        )

    def _observed(self, path: str = "/ssmovie.mp4") -> ObservedMediaRequest:
        return ObservedMediaRequest(
            url=f"http://127.0.0.1:{self.server.server_port}{path}",
            headers={"Cookie": "session=not-persisted", "Accept-Encoding": "gzip"},
        )

    def test_validates_complete_top_level_mp4_boxes(self) -> None:
        with TemporaryDirectory() as temp_dir:
            good = Path(temp_dir) / "good.mp4"
            bad = Path(temp_dir) / "bad.mp4"
            good.write_bytes(MEDIA_BYTES)
            bad.write_bytes(MEDIA_BYTES[:-1])
            self.assertTrue(validate_mp4_structure(good))
            self.assertFalse(validate_mp4_structure(bad))

    def test_downloads_and_atomically_promotes_a_verified_file(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            result = self.downloader.download(
                self._observed(),
                target,
                network_timeout_seconds=5,
            )
            self.assertEqual(target.read_bytes(), MEDIA_BYTES)
            self.assertEqual(result.total_bytes, len(MEDIA_BYTES))
            self.assertEqual(self.progress[-1], (len(MEDIA_BYTES), len(MEDIA_BYTES)))
            self.assertFalse(partial_download_path(target).exists())

    def test_resumes_from_the_exact_existing_part_size(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            part = partial_download_path(target)
            prefix_size = 1024
            part.write_bytes(MEDIA_BYTES[:prefix_size])
            observed = self._observed()
            ResumeMetadata(
                url_sha256=_url_digest(observed.url),
                validator_sha256=_validator_digest({"ETag": '"fixture-v1"'}),
                total_size=len(MEDIA_BYTES),
            ).save(part.with_name(part.name + ".json"))

            self.downloader.download(
                observed,
                target,
                network_timeout_seconds=5,
            )

            self.assertEqual(_MediaHandler.seen_ranges[-1], f"bytes={prefix_size}-")
            self.assertEqual(target.read_bytes(), MEDIA_BYTES)

    def test_other_mp4_name_transfers_and_validates_full_file(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "1-0. OT.mp4"
            self.downloader.download(self._observed("/lecture-ot.mp4"), target,
                                     network_timeout_seconds=5)
            self.assertEqual(target.read_bytes(), MEDIA_BYTES)
            self.assertTrue(validate_mp4_structure(target))
            self.assertFalse(partial_download_path(target).exists())

    def test_changed_path_never_appends_to_an_old_partial(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            part = partial_download_path(target)
            part.write_bytes(MEDIA_BYTES[:1024])
            old = self._observed("/other/ssmovie.mp4?version=old-secret")
            ResumeMetadata(
                url_sha256=_url_digest(old.url),
                validator_sha256=_validator_digest({"ETag": '"fixture-v1"'}),
                total_size=len(MEDIA_BYTES),
            ).save(part.with_name(part.name + ".json"))

            current = self._observed("/ssmovie.mp4?version=new-secret")
            self.downloader.download(current, target, network_timeout_seconds=5)

            self.assertEqual(_MediaHandler.seen_ranges[-1], "bytes=0-")
            self.assertEqual(target.read_bytes(), MEDIA_BYTES)
            self.assertTrue(list(target.parent.glob("lecture.mp4.part.corrupt-*")))

    def test_rotated_signed_query_can_resume_after_validator_check(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            part = partial_download_path(target)
            prefix_size = 1024
            part.write_bytes(MEDIA_BYTES[:prefix_size])
            old = self._observed("/ssmovie.mp4?signed=old-secret")
            ResumeMetadata(
                url_sha256=_url_digest(old.url),
                validator_sha256=_validator_digest({"ETag": '"fixture-v1"'}),
                total_size=len(MEDIA_BYTES),
            ).save(part.with_name(part.name + ".json"))

            current = self._observed("/ssmovie.mp4?signed=new-secret")
            self.downloader.download(current, target, network_timeout_seconds=5)

            self.assertEqual(_MediaHandler.seen_ranges[-1], f"bytes={prefix_size}-")
            self.assertEqual(target.read_bytes(), MEDIA_BYTES)

    def test_changed_validator_preserves_old_part_before_full_restart(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            part = partial_download_path(target)
            prefix_size = 1024
            part.write_bytes(MEDIA_BYTES[:prefix_size])
            observed = self._observed()
            ResumeMetadata(
                url_sha256=_url_digest(observed.url),
                validator_sha256=_validator_digest({"ETag": '"old-version"'}),
                total_size=len(MEDIA_BYTES),
            ).save(part.with_name(part.name + ".json"))
            _MediaHandler.etag = '"fixture-v1"'

            self.downloader.download(observed, target, network_timeout_seconds=5)

            self.assertEqual(
                _MediaHandler.seen_ranges,
                [f"bytes={prefix_size}-", "bytes=0-"],
            )
            self.assertEqual(target.read_bytes(), MEDIA_BYTES)
            self.assertTrue(list(target.parent.glob("lecture.mp4.part.corrupt-*")))

    def test_validator_free_response_resumes_only_when_full_url_is_unchanged(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            part = partial_download_path(target)
            prefix_size = 1024
            part.write_bytes(MEDIA_BYTES[:prefix_size])
            observed = self._observed("/ssmovie.mp4?signed=stable-token")
            ResumeMetadata(
                url_sha256=_url_digest(observed.url),
                validator_sha256="",
                total_size=len(MEDIA_BYTES),
                full_url_sha256=_full_url_digest(observed.url),
            ).save(part.with_name(part.name + ".json"))
            _MediaHandler.etag = ""

            self.downloader.download(observed, target, network_timeout_seconds=5)

            self.assertEqual(_MediaHandler.seen_ranges[-1], f"bytes={prefix_size}-")
            self.assertEqual(target.read_bytes(), MEDIA_BYTES)

    def test_resume_metadata_persists_hashes_not_url_or_validator(self) -> None:
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "lecture.mp4.part.json"
            url = "https://media.example/ssmovie.mp4?signed=plain-secret"
            validator = '"plain-etag"'
            ResumeMetadata(
                url_sha256=_url_digest(url),
                validator_sha256=_validator_digest({"ETag": validator}),
                total_size=len(MEDIA_BYTES),
                full_url_sha256=_full_url_digest(url),
            ).save(path)

            raw = path.read_text(encoding="utf-8")
            self.assertNotIn("plain-secret", raw)
            self.assertNotIn("plain-etag", raw)
            self.assertEqual(ResumeMetadata.load(path).total_size, len(MEDIA_BYTES))

    def test_existing_verified_file_skips_without_observing_a_request(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            target.write_bytes(MEDIA_BYTES)
            triggered: list[bool] = []

            result = self.downloader.capture_and_download(
                None,  # type: ignore[arg-type] - must return before browser access
                target,
                lambda: triggered.append(True),
                None,
            )

            self.assertTrue(result.skipped)
            self.assertFalse(triggered)

    def test_cross_origin_redirect_is_rejected_without_final_file(self) -> None:
        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "lecture.mp4"
            with self.assertRaises(DownloadIncompleteError):
                self.downloader.download(
                    self._observed("/redirect"),
                    target,
                    network_timeout_seconds=5,
                )
            self.assertFalse(target.exists())

    def test_default_https_port_is_the_same_origin_as_explicit_443(self) -> None:
        self.assertEqual(_origin("https://media.example/x"), _origin("https://media.example:443/y"))


if __name__ == "__main__":
    unittest.main()
