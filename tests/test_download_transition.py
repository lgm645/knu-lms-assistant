from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import io
import struct
import threading
import wave
from types import SimpleNamespace
from typing import Callable
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.downloader import DownloadResult
from knu_lms_assistant.errors import DownloadIncompleteError, OperationStopped, PlaybackStartError
from knu_lms_assistant.observed_downloader import ObservedRequestDownloader
from knu_lms_assistant.player import VideoPlayer


MAIN_URL = "https://media.example/lecture/ssmovie.mp4?signed=main-secret"
PRELOAD_URL = "https://media.example/next/ssmovie.mp4?signed=other-secret"


@dataclass
class Clock:
    now: float = 0.0

    def monotonic(self) -> float:
        return self.now


class Context:
    def __init__(self) -> None:
        self.listeners: list[Callable] = []

    def on(self, event, callback) -> None:
        assert event == "request"
        self.listeners.append(callback)

    def remove_listener(self, event, callback) -> None:
        assert event == "request"
        self.listeners.remove(callback)

    def emit(self, request) -> None:
        for callback in tuple(self.listeners):
            callback(request)


class Frame:
    def __init__(self, page) -> None:
        self.page = page
        self.sources: list[str] = []

    def media_states(self):
        return [
            {"source": source, "duration": 0.4 if "loading" in source else 1800.0,
             "readyState": 4}
            for source in self.sources
        ]

    def evaluate(self, _script):
        return self.media_states()


@dataclass
class Request:
    frame: Frame
    url: str
    events: list[str]
    method: str = "GET"

    def all_headers(self) -> dict[str, str]:
        self.events.append("headers")
        return {"Cookie": "session=not-logged", "Referer": "https://canvas.example/lesson"}


class Page:
    def __init__(self, clock: Clock, context: Context | None = None) -> None:
        self.clock = clock
        self.context = context or Context()
        self.frames = [Frame(self)]
        self.tasks: list[tuple[float, Callable]] = []

    def later(self, seconds: float, callback: Callable) -> None:
        self.tasks.append((self.clock.now + seconds, callback))

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.clock.now += milliseconds / 1000
        ready = [task for task in self.tasks if task[0] <= self.clock.now]
        self.tasks = [task for task in self.tasks if task not in ready]
        for _, callback in sorted(ready, key=lambda task: task[0]):
            callback()


@dataclass
class Scenario:
    clock: Clock
    page: Page
    stop: threading.Event
    downloader: ObservedRequestDownloader
    events: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    paused: bool = False

    def request(self, url: str, frame: Frame | None = None) -> None:
        self.page.context.emit(Request(frame or self.page.frames[0], url, self.events))

    def show_main(self) -> None:
        if not self.paused:
            self.page.frames[0].sources = [MAIN_URL]
            self.events.append("main-selected")

    def nudge(self) -> None:
        self.events.append("play-intro")
        self.page.frames[0].sources = ["https://media.example/loading.mp4"]
        # Main data can be requested before it is selected by the video.
        self.page.later(0.4, lambda: self.request(MAIN_URL))
        self.page.later(0.8, self.show_main)

    def pause(self) -> None:
        self.paused = True
        self.events.append("pause")


@pytest.fixture
def scenario(monkeypatch) -> Scenario:
    clock = Clock()
    monkeypatch.setattr("knu_lms_assistant.observed_downloader.time.monotonic", clock.monotonic)
    page = Page(clock)
    stop = threading.Event()
    logs: list[str] = []
    downloader = ObservedRequestDownloader(stop, logs.append, lambda *_args: None)
    result = Scenario(clock, page, stop, downloader, logs=logs)

    def download(observed, target):
        assert result.paused, "Downloading must start after playback cleanup"
        result.events.append("download")
        assert observed.url == MAIN_URL
        return DownloadResult(target, 100, 100)

    monkeypatch.setattr(downloader, "download", Mock(side_effect=download))
    return result


def capture(scenario: Scenario, target: Path, trigger: Callable | None = None, **kwargs):
    return scenario.downloader.capture_and_download(
        scenario.page,
        target,
        trigger or (lambda: None),
        scenario.nudge,
        playback_cleanup=scenario.pause,
        request_timeout_seconds=6,
        **kwargs,
    )


def test_intro_finishes_before_pause_and_download(scenario, tmp_path):
    result = capture(scenario, tmp_path / "lecture.mp4")

    assert result.bytes_written == 100
    assert scenario.events == ["play-intro", "main-selected", "headers", "pause", "download"]
    assert scenario.clock.now >= 3.8
    assert not scenario.page.context.listeners
    assert "secret" not in " ".join(scenario.logs)
    assert "session=" not in " ".join(scenario.logs)


def test_other_tab_and_unmatched_preload_do_not_block_main_capture(scenario, tmp_path):
    other_page = Page(scenario.clock, scenario.page.context)

    def trigger():
        scenario.request(MAIN_URL, other_page.frames[0])
        scenario.request(PRELOAD_URL)

    capture(scenario, tmp_path / "lecture.mp4", trigger)

    assert scenario.events.count("headers") == 1
    assert scenario.events.index("main-selected") < scenario.events.index("pause")
    assert scenario.events[-1] == "download"


def test_other_tab_cannot_supply_a_request_for_the_visible_video(scenario, tmp_path):
    other_page = Page(scenario.clock, scenario.page.context)

    def trigger():
        scenario.request(MAIN_URL, other_page.frames[0])
        scenario.show_main()

    with pytest.raises(DownloadIncompleteError):
        scenario.downloader.capture_and_download(
            scenario.page, tmp_path / "lecture.mp4", trigger, None,
            request_timeout_seconds=1, playback_cleanup=scenario.pause,
        )

    assert scenario.events == ["main-selected", "pause"]
    scenario.downloader.download.assert_not_called()


def test_cleanup_failure_after_capture_prevents_download(scenario, tmp_path):
    def trigger():
        scenario.request(MAIN_URL)
        scenario.show_main()

    def cleanup():
        raise RuntimeError("signed=must-not-log")

    with pytest.raises(DownloadIncompleteError, match="일시정지"):
        scenario.downloader.capture_and_download(
            scenario.page, tmp_path / "lecture.mp4", trigger, None,
            playback_cleanup=cleanup,
        )

    assert scenario.events == ["main-selected", "headers"]
    scenario.downloader.download.assert_not_called()
    assert "must-not-log" not in " ".join(scenario.logs)


def test_requests_without_nudge_are_observed_until_the_deadline(scenario, tmp_path):
    def trigger():
        scenario.page.later(4.0, lambda: scenario.request(MAIN_URL))
        scenario.page.later(4.2, scenario.show_main)

    scenario.downloader.capture_and_download(
        scenario.page, tmp_path / "lecture.mp4", trigger, None,
        request_timeout_seconds=6, playback_cleanup=scenario.pause,
    )

    assert scenario.events == ["main-selected", "headers", "pause", "download"]


def test_observed_main_waits_for_resume_popup_to_finish_closing(scenario, tmp_path):
    """An active main URL behind a dialog is not ready for capture cleanup."""
    nudge = Mock()
    pending_checks: list[float] = []

    def trigger():
        scenario.request(MAIN_URL)
        scenario.show_main()

    def on_wait():
        assert scenario.page.frames[0].sources == [MAIN_URL]
        assert not scenario.paused
        if scenario.clock.now < 4.0:
            assert "headers" not in scenario.events
            pending_checks.append(scenario.clock.now)
            return True
        if "popup-closed" not in scenario.events:
            scenario.events.append("popup-closed")
        return False

    result = scenario.downloader.capture_and_download(
        scenario.page, tmp_path / "lecture.mp4", trigger, nudge,
        request_timeout_seconds=6, playback_cleanup=scenario.pause,
        on_wait=on_wait,
    )

    assert result.bytes_written == 100
    assert len(pending_checks) >= 20
    assert scenario.clock.now >= 4.0
    assert scenario.events == [
        "main-selected", "popup-closed", "headers", "pause", "download",
    ]
    nudge.assert_not_called()
    scenario.downloader.download.assert_called_once()
    assert not scenario.page.context.listeners


def _install_capture_boundary_popup(scenario, monkeypatch, appearance, open_popup):
    """Simulate Playwright pumping a new prompt during a synchronous read."""
    frame = scenario.page.frames[0]
    main = Request(frame, MAIN_URL, scenario.events)
    other = Request(frame, PRELOAD_URL, scenario.events)
    opened = False
    source_reads = 0

    def maybe_open():
        nonlocal opened
        if not opened:
            opened = True
            open_popup()

    def headers():
        scenario.events.append("main-headers")
        if appearance == "headers":
            maybe_open()
        return {"Cookie": "session=not-logged"}

    def other_headers():
        # Continuing only the inner request loop could accept this second
        # source while a newly opened dialog still covers the actual player.
        pytest.fail("A second request must not bypass the pending dialog")

    def evaluate(_script):
        nonlocal source_reads
        source_reads += 1
        if appearance == "final-source" and source_reads == 3:
            maybe_open()
        return frame.media_states()

    monkeypatch.setattr(main, "all_headers", Mock(side_effect=headers))
    monkeypatch.setattr(other, "all_headers", Mock(side_effect=other_headers))
    monkeypatch.setattr(frame, "evaluate", evaluate)

    def trigger():
        scenario.page.context.emit(main)
        scenario.page.context.emit(other)
        frame.sources = [MAIN_URL]

    return trigger, main, other


@pytest.mark.parametrize("appearance", ["headers", "final-source"])
def test_popup_at_capture_boundary_restarts_outer_loop_before_download(
    scenario, tmp_path, monkeypatch, appearance,
):
    pending = False
    closed = False

    def open_popup():
        nonlocal pending
        pending = True
        scenario.events.append("popup-opened")

    trigger, main, other = _install_capture_boundary_popup(
        scenario, monkeypatch, appearance, open_popup,
    )

    def on_wait():
        nonlocal pending, closed
        assert not scenario.paused
        if pending:
            if scenario.clock.now < 0.8:
                scenario.events.append("popup-pending")
                return True
            pending = False
            closed = True
            scenario.events.append("popup-closed")
            # Source validation must run again after the popup chain closes.
            scenario.page.frames[0].sources = [MAIN_URL]
        return False

    result = scenario.downloader.capture_and_download(
        scenario.page, tmp_path / "lecture.mp4", trigger, None,
        request_timeout_seconds=2, playback_cleanup=scenario.pause,
        on_wait=on_wait,
    )

    assert result.bytes_written == 100
    assert closed, "A captured request must not bypass a newly opened popup"
    assert scenario.clock.now >= 0.8
    assert main.all_headers.call_count == 2
    other.all_headers.assert_not_called()
    assert scenario.events.count("popup-opened") == 1
    assert scenario.events.count("popup-closed") == 1
    assert scenario.events.index("popup-closed") < len(scenario.events) - 3
    assert scenario.events[-3:] == ["main-headers", "pause", "download"]
    scenario.downloader.download.assert_called_once()
    assert not scenario.page.context.listeners
    assert "not-logged" not in " ".join(scenario.logs)
    assert "secret" not in " ".join(scenario.logs)


def test_source_change_during_final_prompt_scan_rejects_stale_request(scenario, tmp_path):
    """The extra dialog scan can pump a source change even with no popup."""
    checks = 0

    def trigger():
        scenario.request(MAIN_URL)
        scenario.show_main()

    def on_wait():
        nonlocal checks
        checks += 1
        if checks == 2:
            # The old source was checked immediately before this callback.
            # A normal loader/player transition may now select another source.
            scenario.page.frames[0].sources = [PRELOAD_URL]
            scenario.events.append("source-changed")
        return False

    with pytest.raises(DownloadIncompleteError, match="일치하지 않아"):
        scenario.downloader.capture_and_download(
            scenario.page, tmp_path / "lecture.mp4", trigger, None,
            request_timeout_seconds=2, playback_cleanup=scenario.pause,
            on_wait=on_wait,
        )

    assert checks >= 2
    assert scenario.events == ["main-selected", "headers", "source-changed", "pause"]
    scenario.downloader.download.assert_not_called()
    assert not scenario.page.context.listeners
    assert not (tmp_path / "lecture.mp4").exists()


@pytest.mark.parametrize("appearance", ["headers", "final-source"])
def test_unknown_popup_at_capture_boundary_propagates_without_download(
    scenario, tmp_path, monkeypatch, appearance,
):
    unknown_open = False
    expected = PlaybackStartError("Unknown fixture confirmation requires user review")

    def open_popup():
        nonlocal unknown_open
        unknown_open = True
        scenario.events.append("unknown-popup")

    trigger, main, other = _install_capture_boundary_popup(
        scenario, monkeypatch, appearance, open_popup,
    )

    def on_wait():
        if unknown_open:
            raise expected
        return False

    with pytest.raises(PlaybackStartError) as caught:
        scenario.downloader.capture_and_download(
            scenario.page, tmp_path / "lecture.mp4", trigger, None,
            request_timeout_seconds=2, playback_cleanup=scenario.pause,
            on_wait=on_wait,
        )

    assert caught.value is expected
    assert scenario.events == ["main-headers", "unknown-popup", "pause"]
    main.all_headers.assert_called_once()
    other.all_headers.assert_not_called()
    scenario.downloader.download.assert_not_called()
    assert not scenario.page.context.listeners
    assert not (tmp_path / "lecture.mp4").exists()
    assert "not-logged" not in " ".join(scenario.logs)
    assert "secret" not in " ".join(scenario.logs)


def test_delayed_popup_does_not_repeat_nudge_or_pause_before_closure(scenario, tmp_path):
    pending_with_main: list[float] = []

    def on_wait():
        pending = 3.2 <= scenario.clock.now < 4.8
        if pending and scenario.page.frames[0].sources == [MAIN_URL]:
            pending_with_main.append(scenario.clock.now)
            assert "headers" not in scenario.events
            assert not scenario.paused
        return pending

    capture(scenario, tmp_path / "lecture.mp4", on_wait=on_wait)

    assert pending_with_main, "The main request/source must exist while the popup is pending"
    assert scenario.clock.now >= 4.8
    assert scenario.events == ["play-intro", "main-selected", "headers", "pause", "download"]
    scenario.downloader.download.assert_called_once()
    assert not scenario.page.context.listeners


def test_pending_popup_timeout_cleans_up_without_accepting_observed_main(scenario, tmp_path):
    nudge = Mock()
    on_wait = Mock(return_value=True)

    def trigger():
        scenario.request(MAIN_URL)
        scenario.show_main()

    with pytest.raises(DownloadIncompleteError):
        scenario.downloader.capture_and_download(
            scenario.page, tmp_path / "lecture.mp4", trigger, nudge,
            request_timeout_seconds=4, playback_cleanup=scenario.pause,
            on_wait=on_wait,
        )

    assert scenario.clock.now >= 4.0
    assert on_wait.call_count >= 20
    assert scenario.events == ["main-selected", "pause"]
    nudge.assert_not_called()
    scenario.downloader.download.assert_not_called()
    assert not scenario.page.context.listeners


@pytest.mark.parametrize("candidate", [None, PRELOAD_URL, "http://media.example/ssmovie.mp4"])
def test_capture_failure_pauses_without_downloading(scenario, tmp_path, candidate):
    def trigger():
        if candidate:
            scenario.request(candidate)

    with pytest.raises(DownloadIncompleteError):
        scenario.downloader.capture_and_download(
            scenario.page, tmp_path / "lecture.mp4", trigger, None,
            request_timeout_seconds=1, playback_cleanup=scenario.pause,
        )

    assert scenario.events == ["pause"]
    scenario.downloader.download.assert_not_called()
    assert not scenario.page.context.listeners


def test_stop_during_intro_pauses_and_preserves_stop_error(scenario, tmp_path):
    def trigger():
        scenario.page.later(3.5, scenario.stop.set)

    with pytest.raises(OperationStopped):
        capture(scenario, tmp_path / "lecture.mp4", trigger)

    assert scenario.events == ["play-intro", "pause"]
    scenario.downloader.download.assert_not_called()
    assert not scenario.page.context.listeners


def test_trigger_error_is_not_masked_by_cleanup_error(scenario, tmp_path):
    def trigger():
        raise DownloadIncompleteError("fixture capture failure")

    def cleanup():
        raise RuntimeError("signed=must-not-log")

    with pytest.raises(DownloadIncompleteError, match="fixture capture failure"):
        scenario.downloader.capture_and_download(
            scenario.page, tmp_path / "lecture.mp4", trigger, None,
            playback_cleanup=cleanup,
        )

    assert "must-not-log" not in " ".join(scenario.logs)
    assert not scenario.page.context.listeners
    scenario.downloader.download.assert_not_called()


def test_verified_existing_file_never_changes_playback(scenario, tmp_path):
    def box(kind: bytes, payload: bytes = b"") -> bytes:
        return struct.pack(">I4s", len(payload) + 8, kind) + payload

    target = tmp_path / "lecture.mp4"
    target.write_bytes(box(b"ftyp", b"isom") + box(b"moov") + box(b"mdat"))
    trigger = Mock()
    result = capture(scenario, target, trigger)

    assert result.skipped
    trigger.assert_not_called()
    assert scenario.events == []
    scenario.downloader.download.assert_not_called()


def test_visible_sources_use_active_media_not_configured_future_source():
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
        except Exception:
            pytest.skip("System Chrome is unavailable")
        try:
            page = browser.new_page()
            page.set_content('<video style="width:640px;height:360px"></video>')
            page.evaluate("""({main}) => {
                const video = document.querySelector('video');
                Object.defineProperties(video, {
                    src: {get: () => main},
                    currentSrc: {get: () => window.activeSource},
                    readyState: {get: () => 4},
                    duration: {get: () => window.activeSource === main ? 1800 : 0.4},
                });
                window.activeSource = 'https://media.example/loading.mp4';
            }""", {"main": MAIN_URL})
            assert ObservedRequestDownloader._visible_media_sources(page) == set()
            page.evaluate("main => window.activeSource = main", MAIN_URL)
            assert ObservedRequestDownloader._visible_media_sources(page) == {MAIN_URL}
        finally:
            browser.close()


def test_real_chrome_loader_naturally_ends_before_main_capture(tmp_path):
    """Use actual media playback/ended events; no fake media state or clock."""
    def silent_wav(seconds: float) -> bytes:
        stream = io.BytesIO()
        with wave.open(stream, "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(8000)
            output.writeframes(bytes(int(8000 * seconds) * 2))
        return stream.getvalue()

    # An HTMLVideoElement can play audio as well. Synthetic WAV keeps this
    # transition test self-contained; file format validation is tested elsewhere.
    loader = silent_wav(0.45)
    main = silent_wav(4.0)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome", headless=True, chromium_sandbox=True
        )
        try:
            page = browser.new_page()

            def serve(route):
                url = route.request.url
                if url == "https://fixture.test/lesson":
                    route.fulfill(content_type="text/html", body="<html><body></body></html>")
                elif url == "https://fixture.test/loading.wav":
                    route.fulfill(content_type="audio/wav", body=loader)
                elif url == MAIN_URL:
                    route.fulfill(content_type="audio/wav", body=main)
                else:
                    route.abort()

            page.route("**/*", serve)
            page.goto("https://fixture.test/lesson")
            stop = threading.Event()
            player = VideoPlayer(
                SimpleNamespace(current_page=lambda: page),
                stop, lambda _message: None, lambda _state: None,
            )
            downloader = ObservedRequestDownloader(
                stop, lambda _message: None, lambda *_args: None
            )

            def trigger():
                page.set_content("""
                    <video id="media" style="width:640px;height:360px"></video>
                    <button class="vc-front-screen-play-btn">Play</button>
                """)
                page.evaluate("""mainUrl => {
                    const video = document.querySelector('video');
                    video.muted = true;
                    window.loaderEnded = false;
                    window.playClicks = 0;
                    video.addEventListener('ended', () => {
                        if (window.loaderEnded) return;
                        window.loaderEnded = true;
                        video.src = mainUrl;
                        video.play();
                    });
                    document.querySelector('button').onclick = () => {
                        window.playClicks += 1;
                        video.src = '/loading.wav';
                        video.play();
                    };
                }""", MAIN_URL)

            def download(observed, target):
                assert page.evaluate("window.loaderEnded") is True
                assert observed.url == MAIN_URL
                assert page.locator("video").evaluate("v => v.currentSrc") == MAIN_URL
                assert page.locator("video").evaluate("v => v.paused") is True
                return DownloadResult(target, 100, 100)

            downloader.download = Mock(side_effect=download)
            downloader.capture_and_download(
                page, tmp_path / "lecture.mp4", trigger,
                lambda: player.start(timeout_seconds=2),
                request_timeout_seconds=7,
                playback_cleanup=player.pause,
            )
            downloader.download.assert_called_once()
            assert page.evaluate("window.playClicks") == 1
        finally:
            browser.close()
