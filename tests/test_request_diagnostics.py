from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest

from knu_lms_assistant.errors import DownloadIncompleteError, OperationStopped
from knu_lms_assistant.observed_downloader import ObservedRequestDownloader
from knu_lms_assistant.request_diagnostics import RequestCaptureDiagnostics, source_kind
from test_download_transition import Clock, Page, Request


@pytest.mark.parametrize("url, expected", [
    ("https://secret.test/ssmovie.mp4?token=private", ("https", "ssmovie")),
    ("https://secret.test/SSMOVIE.MP4", ("https", "ssmovie")),
    ("https://secret.test/%73smovie.mp4", ("https", "encoded_ssmovie")),
    ("https://secret.test/private-name.mp4", ("https", "other_mp4")),
    ("https://secret.test/private-name.%4D%50%34", ("https", "other_mp4")),
    ("https://secret.test/private-name.m3u8", ("https", "manifest")),
    ("https://secret.test/private-name.mpd", ("https", "manifest")),
    ("http://secret.test/ssmovie.mp4", ("http", "ssmovie")),
    ("blob:https://secret.test/private", ("blob", "other")),
    ("data:video/mp4;base64,private", ("data", "other")),
    ("", ("empty", "empty")),
    ("https://[broken", ("invalid", "other")),
])
def test_classifies_without_exposing_url(url, expected):
    assert source_kind(url) == expected


def test_phase_counters_are_event_delivery_snapshots_not_prompt_predictions():
    page = Page(Clock())
    count = [0]
    diag = RequestCaptureDiagnostics(lambda: count[0])
    for phase in (0, 1, 2, 3):
        count[0] = phase
        request = Request(page.frames[0], f"https://private.test/{phase}/ssmovie.mp4", [])
        received_phase = diag.record(request, page)
        diag.accepted(received_phase)
    assert diag.phases[0]["accepted"] == 1
    assert diag.phases[1]["accepted"] == 1
    assert diag.phases[2]["accepted"] == 2
    text = "\n".join(diag.summary(success=True))
    assert "수집 4개" in text
    assert "2개 이상 처리 후(후보 2, 수집 2)" in text
    assert "private" not in text


def test_records_only_selected_attached_page_and_never_reads_headers():
    page = Page(Clock())
    other = Page(page.clock, page.context)
    diag = RequestCaptureDiagnostics()
    selected = Request(page.frames[0], "https://secret.test/ssmovie.mp4", [])
    selected.all_headers = Mock(side_effect=AssertionError("must not read"))
    diag.record(selected, page)
    diag.record(Request(other.frames[0], selected.url, []), page)
    diag.record(Request(SimpleNamespace(page=page), selected.url, []), page)

    class WorkerRequest:
        @property
        def frame(self):
            raise RuntimeError("private worker URL")

    diag.record(WorkerRequest(), page)
    assert diag.counts["page"] == 1
    assert diag.counts["other_page"] == 1
    assert diag.counts["detached"] == 1
    assert diag.counts["unbound"] == 1
    selected.all_headers.assert_not_called()
    assert len(diag.records) == 1


@pytest.mark.parametrize("method,url,reason", [
    ("GET", "https://secret.test/ssmovie.mp4", "수집 조건 일치"),
    ("POST", "https://secret.test/ssmovie.mp4", "GET 아님"),
    ("GET", "http://secret.test/ssmovie.mp4", "HTTPS 아님"),
    ("GET", "https:/ssmovie.mp4", "호스트 미확인"),
    ("GET", "https://secret.test/%73smovie.mp4", "수집 조건 일치"),
    ("GET", "https://secret.test/private.mp4", "수집 조건 일치"),
    ("GET", "https://secret.test/private.m3u8", "MP4 경로 아님"),
])
def test_correlates_exact_selected_source_with_excluded_requests(method, url, reason):
    diag, page = RequestCaptureDiagnostics(), Page(Clock())
    source = url + "?token=secret-query#private-fragment"
    diag.record(Request(page.frames[0], source, [], method=method), page)
    text = diag.source_line(source, paused=False, ended=False)
    assert "요청=" + reason in text
    assert "재생 중" in text
    for private in ("secret", "private", "https://", "token=", "#"):
        assert private not in text


def test_source_query_mismatch_is_not_reported_as_same_request():
    diag, page = RequestCaptureDiagnostics(), Page(Clock())
    diag.record(Request(page.frames[0], "https://secret.test/ssmovie.mp4?t=1", []), page)
    assert "관측 기록 없음" in diag.source_line(
        "https://secret.test/ssmovie.mp4?t=2", paused=True, ended=True,
    )


def test_records_are_bounded_and_eviction_is_visible_not_claimed_as_no_event():
    diag, page = RequestCaptureDiagnostics(), Page(Clock())
    for index in range(diag.MAX_RECORDS + 1):
        diag.record(Request(page.frames[0], f"https://private.test/{index}/ssmovie.mp4", []), page)
    assert len(diag.records) == diag.MAX_RECORDS
    assert all(len(key) == 64 for key in diag.records)
    text = diag.source_line("https://private.test/0/ssmovie.mp4", paused=True, ended=False)
    assert "최근 256개 기준" in text
    assert "private" not in text


def test_malformed_request_or_broken_prompt_count_does_not_escape():
    def broken_count():
        raise ValueError("private token")
    diag, page = RequestCaptureDiagnostics(broken_count), Page(Clock())
    diag.record(Request(page.frames[0], "https://[private", []), page)
    assert diag.counts["read_error"] == 1
    assert "private" not in "\n".join(diag.summary(success=False))


@pytest.mark.parametrize("source,reason", [
    ("https://private.test/other.m3u8?t=secret", "MP4 경로 아님"),
    ("https://private.test/other.mpd?t=secret", "MP4 경로 아님"),
    ("http://private.test/ssmovie.mp4?t=secret", "HTTPS 아님"),
])
def test_timeout_logs_exclusion_but_does_not_relax_download_rules(monkeypatch, source, reason):
    clock, logs = Clock(), []
    monkeypatch.setattr("knu_lms_assistant.observed_downloader.time.monotonic", clock.monotonic)
    page, stop = Page(clock), threading.Event()
    frame = page.frames[0]
    frame.evaluate = lambda _script: [{"source": source, "paused": False, "ended": False}]
    downloader = ObservedRequestDownloader(stop, logs.append, lambda *_: None)
    request = Request(frame, source, [])
    request.all_headers = Mock(side_effect=AssertionError("no rejected headers"))
    with pytest.raises(DownloadIncompleteError, match="요청을 발견하지 못했습니다"):
        downloader.observe(page, lambda: page.context.emit(request), None, 0.5,
                           prompt_count=lambda: 1)
    text = "\n".join(logs)
    assert "다운로드 요청 진단: 시간 초과" in text
    assert "1개 처리 후(후보 1, 수집 0)" in text
    assert "요청=" + reason in text
    assert "secret" not in text and "private" not in text
    assert not page.context.listeners
    request.all_headers.assert_not_called()


def test_no_event_and_unreadable_source_have_distinct_sanitized_diagnostics(monkeypatch):
    clock, logs = Clock(), []
    monkeypatch.setattr("knu_lms_assistant.observed_downloader.time.monotonic", clock.monotonic)
    page = Page(clock)
    page.frames[0].evaluate = Mock(side_effect=RuntimeError("https://private.test/?secret"))
    downloader = ObservedRequestDownloader(threading.Event(), logs.append, lambda *_: None)
    with pytest.raises(DownloadIncompleteError):
        downloader.observe(page, lambda: None, None, 0.5)
    text = "\n".join(logs)
    assert "영상 후보 0개" in text and "읽기 실패 프레임 1개" in text
    assert "private" not in text and "secret" not in text


def test_stop_does_not_do_extra_diagnostic_browser_reads():
    stop, page = threading.Event(), Page(Clock())
    page.frames[0].evaluate = Mock()
    downloader = ObservedRequestDownloader(stop, lambda _: None, lambda *_: None)
    with pytest.raises(OperationStopped):
        downloader.observe(page, stop.set, None, 1)
    page.frames[0].evaluate.assert_not_called()
    assert not page.context.listeners
