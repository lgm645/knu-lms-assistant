from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Callable

import pytest

from knu_lms_assistant.errors import DownloadIncompleteError
from knu_lms_assistant.observed_downloader import ObservedRequestDownloader


MAIN_URL = "https://media.test/course/lecture-ot.mp4?token=private-secret&version=3"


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
        self.media: list[dict] = []

    def evaluate(self, _script) -> list[dict]:
        return [dict(item) for item in self.media]


class Page:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.context = Context()
        self.frames = [Frame(self)]

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.clock.now += milliseconds / 1000


@dataclass
class Request:
    frame: Frame
    url: str
    method: str = "GET"
    resource_type: str = "media"
    header_reads: int = 0

    def all_headers(self) -> dict[str, str]:
        self.header_reads += 1
        return {"Cookie": "session=private-cookie", "Referer": "https://canvas.test/lesson"}


def media(source=MAIN_URL, *, duration=90.0, ready_state=4) -> dict:
    # Browser-side visibility filtering is independently exercised by real
    # Chrome tests. This fixture represents an already visible selected video.
    return {"source": source, "duration": duration, "readyState": ready_state,
            "paused": False, "ended": False}


@pytest.fixture
def observation(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("knu_lms_assistant.observed_downloader.time.monotonic", clock.monotonic)
    page = Page(clock)
    logs: list[str] = []
    downloader = ObservedRequestDownloader(threading.Event(), logs.append, lambda *_: None)
    return page, downloader, logs


def observe_selected(observation, url=MAIN_URL, *, duration=90.0, ready_state=4,
                     expected=90.0, on_wait=None):
    page, downloader, _logs = observation
    request = Request(page.frames[0], url)

    def trigger():
        page.frames[0].media = [media(url, duration=duration, ready_state=ready_state)]
        page.context.emit(request)

    result = downloader.observe(page, trigger, None, 0.8, on_wait=on_wait,
                                expected_duration_seconds=expected)
    return result, request


@pytest.mark.parametrize("url", [
    MAIN_URL,
    "https://media.test/course/lecture-ot.MP4?token=private-secret",
    "https://media.test/course/lecture-ot%2emp4?token=private-secret",
    "https://media.test/course/%73smovie.mp4?token=private-secret",
])
def test_other_and_encoded_mp4_names_keep_exact_observed_url(observation, url):
    observed, request = observe_selected(observation, url)

    assert observed.url == url
    assert observed.headers["Cookie"] == "session=private-cookie"
    assert request.header_reads == 1
    page, _downloader, logs = observation
    assert not page.context.listeners
    text = "\n".join(logs)
    assert "private-secret" not in text
    assert "private-cookie" not in text
    assert "media.test" not in text


@pytest.mark.parametrize("name,duration", [("loading.mp4", 0.8), ("ssmovie.mp4", 2.969633)])
@pytest.mark.parametrize("expected", [None, 90.0, 0.8])
def test_short_loading_video_is_never_downloaded_by_name(observation, name, duration, expected):
    with pytest.raises(DownloadIncompleteError):
        observe_selected(observation, "https://media.test/" + name,
                         duration=duration, expected=expected)
    assert not observation[0].context.listeners


@pytest.mark.parametrize("duration,ready_state,expected", [
    (90.0, 0, 90.0),
    (math.nan, 4, 90.0),
    (math.inf, 4, 90.0),
    (-90.0, 4, 90.0),
    (0.0, 4, 90.0),
    (2.0, 4, None),
    (3.0, 4, None),
    (20.0, 4, 90.0),
    (90.0, 4, 0.0),
    (90.0, 4, -1.0),
    (90.0, 4, math.nan),
    (90.0, 4, math.inf),
])
def test_unloaded_invalid_or_wrong_length_source_is_rejected(
    observation, duration, ready_state, expected,
):
    with pytest.raises(DownloadIncompleteError):
        observe_selected(observation, duration=duration, ready_state=ready_state,
                         expected=expected)
    assert not observation[0].context.listeners


def test_unknown_lms_length_still_accepts_a_loaded_long_main(observation):
    observed, _request = observe_selected(observation, expected=None)
    assert observed.url == MAIN_URL


def test_waits_for_lecture_after_three_second_loader_without_lms_length(observation):
    page, downloader, _logs = observation
    frame = page.frames[0]
    loader = Request(frame, "https://media.test/loader/ssmovie.mp4")
    lecture = Request(frame, MAIN_URL)

    def trigger():
        frame.media = [media(loader.url, duration=2.969633)]
        page.context.emit(loader)
        page.context.emit(lecture)

    def select_lecture_later():
        if page.clock.now >= 0.4:
            frame.media = [media(lecture.url)]
        return False

    observed = downloader.observe(page, trigger, None, 1.0, on_wait=select_lecture_later)
    assert observed.url == MAIN_URL
    assert loader.header_reads == 0


def test_configured_future_source_without_selected_current_source_is_rejected(observation):
    page, downloader, _logs = observation
    request = Request(page.frames[0], MAIN_URL)

    def trigger():
        state = media("https://media.test/loading.mp4", duration=0.8)
        state["src"] = MAIN_URL
        page.frames[0].media = [state]
        page.context.emit(request)

    with pytest.raises(DownloadIncompleteError):
        downloader.observe(page, trigger, None, 0.8, expected_duration_seconds=90.0)
    assert request.header_reads == 0


def test_same_path_with_different_signed_query_is_not_the_observed_request(observation):
    page, downloader, _logs = observation
    request = Request(page.frames[0], MAIN_URL)

    def trigger():
        page.frames[0].media = [media(MAIN_URL.replace("version=3", "version=4"))]
        page.context.emit(request)

    with pytest.raises(DownloadIncompleteError):
        downloader.observe(page, trigger, None, 0.8, expected_duration_seconds=90.0)
    assert request.header_reads == 0


def test_sibling_frame_request_cannot_authorize_same_url_in_visible_frame(observation):
    page, downloader, _logs = observation
    sibling = Frame(page)
    page.frames.append(sibling)
    request = Request(sibling, MAIN_URL)

    def trigger():
        page.frames[0].media = [media()]
        page.context.emit(request)

    with pytest.raises(DownloadIncompleteError):
        downloader.observe(page, trigger, None, 0.8, expected_duration_seconds=90.0)
    assert request.header_reads == 0


def test_two_distinct_main_sources_are_ambiguous_even_when_both_requested(observation):
    page, downloader, _logs = observation
    first = Request(page.frames[0], MAIN_URL)
    other_url = "https://media.test/course/another-lecture.mp4?token=other-secret"
    second = Request(page.frames[0], other_url)

    def trigger():
        page.frames[0].media = [media(), media(other_url)]
        page.context.emit(first)
        page.context.emit(second)

    with pytest.raises(DownloadIncompleteError):
        downloader.observe(page, trigger, None, 0.8, expected_duration_seconds=90.0)
    assert first.header_reads == 0
    assert second.header_reads == 0


def test_duration_change_during_final_prompt_scan_rejects_stale_main(observation):
    page, _downloader, _logs = observation
    checks = 0

    def on_wait():
        nonlocal checks
        checks += 1
        if checks == 2:
            # Same selected URL, but the browser no longer has matching loaded
            # metadata after the asynchronous prompt scan. URL-only rechecks
            # would incorrectly accept this request.
            page.frames[0].media[0]["duration"] = 0.8
        return False

    with pytest.raises(DownloadIncompleteError):
        observe_selected(observation, on_wait=on_wait)
    assert checks >= 2


@pytest.mark.parametrize("same_frame", [True, False])
def test_new_main_appearing_during_final_prompt_scan_keeps_selection_ambiguous(
    observation, same_frame,
):
    page, _downloader, _logs = observation
    sibling = Frame(page)
    page.frames.append(sibling)
    checks = 0

    def on_wait():
        nonlocal checks
        checks += 1
        if checks == 2:
            destination = page.frames[0] if same_frame else sibling
            destination.media.append(media("https://media.test/second.mp4"))
        return False

    with pytest.raises(DownloadIncompleteError):
        observe_selected(observation, on_wait=on_wait)
    assert checks >= 2


def test_request_frame_detached_during_final_prompt_scan_cannot_authorize_download(observation):
    page, _downloader, _logs = observation
    checks = 0

    def on_wait():
        nonlocal checks
        checks += 1
        if checks == 2:
            page.frames = []
        return False

    with pytest.raises(DownloadIncompleteError):
        observe_selected(observation, on_wait=on_wait)
    assert checks >= 2


@pytest.mark.parametrize("url,method,accepted", [
    ("https://media.test/main.mp4", "GET", True),
    ("https://media.test/main.MP4?format=other", "get", True),
    ("https://media.test/main%2eMP4", "GET", True),
    ("https://media.test/main%252emp4", "GET", False),
    ("https://media.test/main.mp4/segment", "GET", False),
    ("https://media.test/main?file=ssmovie.mp4", "GET", False),
    ("https://media.test/main.m3u8", "GET", False),
    ("https://media.test/main.mp4", "POST", False),
])
def test_mp4_candidate_is_a_get_path_extension_not_query_or_prefix(url, method, accepted):
    from knu_lms_assistant.observed_downloader import is_mp4_request
    page = Page(Clock())
    assert is_mp4_request(Request(page.frames[0], url, method=method)) is accepted
