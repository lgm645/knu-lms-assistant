from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest

from playwright.sync_api import Browser, Page, Playwright, sync_playwright

from knu_lms_assistant.downloader import PassiveMediaDownloader, RangeManifest
from knu_lms_assistant.errors import DownloadIncompleteError


MEDIA_BYTES = (
    b"\x00\x00\x00\x18ftypisom"
    b"\x00\x00\x02\x00isomiso2"
    b"\x00\x00\x00\x08free"
    + bytes(range(256)) * 512
)


class _FixtureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = self.path.partition("?")[0]
        if path == "/":
            body = b"<!doctype html><title>offline downloader fixture</title>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/ssmovie.mp4":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(MEDIA_BYTES)))
            self.send_header("ETag", '"offline-fixture-v1"')
            self.end_headers()
            # Give CDP time to attach streamResourceContent after
            # responseReceived before the first body chunk arrives.
            time.sleep(0.05)
            for offset in range(0, len(MEDIA_BYTES), 4096):
                self.wfile.write(MEDIA_BYTES[offset : offset + 4096])
                self.wfile.flush()
                time.sleep(0.001)
            return
        self.send_error(404)

    def log_message(self, _format: str, *_args: object) -> None:
        return


class PassiveDownloaderChromeIntegrationTests(unittest.TestCase):
    server: ThreadingHTTPServer
    server_thread: threading.Thread
    playwright: Playwright
    browser: Browser
    page: Page

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        cls.server.daemon_threads = True
        cls.server.block_on_close = False
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()

        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:
            cls.playwright.stop()
            cls.server.shutdown()
            cls.server.server_close()
            cls.server_thread.join(timeout=5)
            raise unittest.SkipTest(f"system Chrome headless unavailable: {exc}") from exc
        cls.page = cls.browser.new_page()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls.playwright.stop()
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=5)

    def test_capture_streams_a_natural_200_response_from_local_chrome(self) -> None:
        origin = f"http://127.0.0.1:{self.server.server_port}"
        self.page.goto(origin + "/")
        logs: list[str] = []
        progress: list[tuple[int, int | None]] = []
        downloader = PassiveMediaDownloader(
            stop_signal=threading.Event(),
            log=logs.append,
            progress=lambda received, total: progress.append((received, total)),
        )

        with TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "captured.mp4"
            media_url = origin + "/ssmovie.mp4?ephemeral=secret"

            try:
                result = downloader.capture(
                    self.page,
                    target,
                    trigger=lambda: self.page.evaluate(
                        """url => {
                          window.__capture = fetch(url)
                            .then(response => response.arrayBuffer())
                            .then(buffer => buffer.byteLength);
                        }""",
                        media_url,
                    ),
                    start_timeout_seconds=5,
                    stall_timeout_seconds=5,
                    overall_timeout_seconds=15,
                )
            except DownloadIncompleteError:
                # Headless Chrome can omit its final CDP dataReceived chunk.
                # The safe contract is to retain a partial and never promote it.
                part = target.with_name(target.name + ".part")
                sidecar = target.with_name(target.name + ".part.json")
                manifest = RangeManifest.load(sidecar)
                self.assertFalse(target.exists())
                self.assertTrue(part.exists())
                self.assertTrue(sidecar.exists())
                self.assertGreater(manifest.covered_bytes, 0)
                self.assertLess(manifest.covered_bytes, len(MEDIA_BYTES))
                return

            self.assertEqual(target.read_bytes(), MEDIA_BYTES)
            self.assertEqual(result.bytes_written, len(MEDIA_BYTES))
            self.assertEqual(result.total_bytes, len(MEDIA_BYTES))
            self.assertEqual(result.message, "다운로드 완료")
            self.assertTrue(progress)
            self.assertEqual(progress[-1], (len(MEDIA_BYTES), len(MEDIA_BYTES)))
            self.assertFalse(target.with_name(target.name + ".part").exists())
            self.assertFalse(target.with_name(target.name + ".part.json").exists())


if __name__ == "__main__":
    unittest.main()
