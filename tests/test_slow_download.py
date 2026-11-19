from __future__ import annotations

import http.client
import threading
from types import SimpleNamespace

import pytest

from knu_lms_assistant.errors import DownloadIncompleteError, OperationStopped
from knu_lms_assistant.observed_downloader import ObservedMediaRequest, ObservedRequestDownloader
from knu_lms_assistant.paths import partial_download_path


URL = "https://media.test/lecture.mp4?token=private-test-token"


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now


class Context:
    def __init__(self):
        self.listeners = []

    def on(self, _event, callback):
        self.listeners.append(callback)

    def remove_listener(self, _event, callback):
        self.listeners.remove(callback)


class Page:
    def __init__(self, clock, ready_at):
        self.clock = clock
        self.ready_at = ready_at
        self.context = Context()
        self.frames = [SimpleNamespace(page=self, evaluate=self.media)]

    def media(self, _script):
        if self.clock.now < self.ready_at:
            return []
        return [{"source": URL, "duration": 90, "readyState": 4}]

    def wait_for_timeout(self, milliseconds):
        self.clock.now += milliseconds / 1000

    def emit_request(self):
        request = SimpleNamespace(
            frame=self.frames[0], url=URL, method="GET", resource_type="media",
            all_headers=lambda: {"Referer": "https://canvas.test/lesson"},
        )
        for callback in tuple(self.context.listeners):
            callback(request)


def setup_observation(monkeypatch, ready_at=30):
    clock = Clock()
    monkeypatch.setattr("knu_lms_assistant.observed_downloader.time.monotonic", clock.monotonic)
    stop = threading.Event()
    page = Page(clock, ready_at)
    downloader = ObservedRequestDownloader(stop, lambda _message: None, lambda *_args: None)
    return clock, page, downloader, stop


def test_slow_startup_does_not_consume_media_request_wait(monkeypatch):
    clock, page, downloader, _stop = setup_observation(monkeypatch)
    nudges = []

    def nudge():
        nudges.append(clock.now)
        clock.now += 18  # iframe startup outlasts the original 20-second window
        page.emit_request()

    result = downloader.observe(page, lambda: None, nudge, 20,
                                expected_duration_seconds=90)

    assert result.url == URL
    assert 30 <= clock.now < 40
    assert len(nudges) == 1
    assert not page.context.listeners


def test_popup_activity_cannot_extend_wait_forever(monkeypatch):
    clock, page, downloader, _stop = setup_observation(monkeypatch, ready_at=100)
    nudges = []

    def nudge():
        nudges.append(clock.now)
        clock.now += 18

    with pytest.raises(DownloadIncompleteError):
        downloader.observe(page, lambda: None, nudge, 20,
                           on_wait=lambda: bool(nudges))

    assert 40 <= clock.now < 40.3
    assert len(nudges) == 1
    assert not page.context.listeners


def test_stop_during_extended_wait_remains_immediate(monkeypatch):
    clock, page, downloader, stop = setup_observation(monkeypatch, ready_at=100)

    def nudge():
        clock.now += 18

    def on_wait():
        if clock.now >= 25:
            stop.set()

    with pytest.raises(OperationStopped):
        downloader.observe(page, lambda: None, nudge, 20, on_wait=on_wait)

    assert 25 <= clock.now < 25.5
    assert not page.context.listeners


def test_unknown_popup_error_is_not_retried_or_suppressed(monkeypatch):
    _clock, page, downloader, _stop = setup_observation(monkeypatch)

    def unknown_popup():
        raise RuntimeError("manual confirmation required")

    with pytest.raises(RuntimeError, match="manual confirmation"):
        downloader.observe(page, lambda: None, None, 20, on_wait=unknown_popup)

    assert not page.context.listeners


@pytest.mark.parametrize("failure", [TimeoutError(), ConnectionResetError(),
                                     http.client.IncompleteRead(b"")])
def test_network_read_failure_preserves_partial_and_is_not_disk_error(monkeypatch, tmp_path, failure):
    prefix = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"

    class Response:
        status = 200
        headers = {"Content-Type": "video/mp4", "Content-Length": "1000", "ETag": '"v1"'}
        calls = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def getcode(self):
            return self.status

        def read(self, _size):
            raise AssertionError("read1 must be preferred")

        def read1(self, size):
            self.calls.append(size)
            if len(self.calls) == 1:
                return prefix
            raise failure

    response = Response()
    monkeypatch.setattr("knu_lms_assistant.observed_downloader.urllib.request.build_opener",
                        lambda *_args: SimpleNamespace(open=lambda *_a, **_kw: response))
    downloader = ObservedRequestDownloader(threading.Event(), lambda _: None, lambda *_: None)
    target = tmp_path / "lecture.mp4"

    with pytest.raises(DownloadIncompleteError, match="연결이 지연되거나 끊겼습니다") as caught:
        downloader.download(ObservedMediaRequest(URL, {}), target)

    assert "디스크" not in str(caught.value)
    assert URL not in str(caught.value)
    assert partial_download_path(target).read_bytes() == prefix
    assert partial_download_path(target).with_name(target.name + ".part.json").exists()
    assert not target.exists()
    assert response.calls == [64 * 1024, 64 * 1024]
