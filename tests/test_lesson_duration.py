from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.lms_navigator import LmsNavigator, parse_lesson_duration
from knu_lms_assistant.models import AttendanceStatus


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ("시작 9월 1일 오전 00:00 - 마감 9월 18일 오후 11:59 종료 12월 20일 오후 11:59 | 14:55 1주차 | 1차시 | 출석 D-12 완료", 895),
        ("시작 9월 1일 오전 00:00 - 마감 9월 18일 오후 11:59 | 33:37 1주차 1차시 - D-12 -", 2017),
        ("시작 9월 1일 오전 00:00 | 01:34:48 2주차 3차시 미완료", 5688),
        ("| 34:48", 2088),
        ("| 100:01", 6001),
        ("재생 시간 34분 48초", 2088),
        ("재생시간: 1시간 34분 48초", 5688),
        ("총 재생 시간 : 33:37 학습 진행 상태: 51초(2.45%) 미완료", 2017),
        ("재생 시간 34분", 2040),
        ("재생 시간 51초", 51),
        ("재생 시간 01:34:48", 5688),
        ("재생 시간 34분 48초 재생 시간 34분 48초", 2088),
    ],
)
def test_duration_is_taken_only_from_runtime_metadata(metadata, expected):
    assert parse_lesson_duration(metadata) == expected


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        "",
        "1주차 1차시 미완료",
        "시작 9월 1일 오전 00:00 - 마감 9월 18일 오후 11:59 종료 12월 20일 오후 11:59",
        "시작 09:00 | 마감 11:59",
        "마감 | 11:59",
        "| 09:00 | 11:59",
        "학습 진행 상태: 51초(2.45%) 미완료",
        "학습 진행 상태: 31분 43초(100%) 완료 출석",
        "| 11:59 마감",
        "| 11:59 9월 18일 오후",
        "| 33:60",
        "| 1:65:10",
        "| 0:00",
        "| 1:02:03:04",
        "재생 시간 34분 60초",
        "재생 시간 1시간 60분 0초",
        "재생 시간 33:60 | 10:00",
        "재생 시간 34분 48초 재생 시간 10분",
        "남은재생시간 34분 48초",
        "남은 재생 시간 34분 48초",
        "현재 재생 시간: 00:51",
        "누적 재생 시간 51초",
        "학습 진행 상태 | 00:51",
        "학습 진행 상태: 2.45% | 00:51 미완료",
        "시청 기록 | 31:43 완료 출석",
        "남은 시간 | 34:48",
        "재생 위치 | 00:51",
    ],
)
def test_deadline_progress_invalid_and_ambiguous_values_are_not_runtime(metadata):
    assert parse_lesson_duration(metadata) is None


def test_collect_lessons_assigns_each_rows_own_duration():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = browser.new_page()
            page.set_content("""<!doctype html><html lang="ko"><body>
              <div>
                <div><a href="https://fixture.test/one">1-0 오티</a>
                  <p>시작 9월 1일 오전 00:00 - 마감 9월 18일 오후 11:59 | 14:55</p>
                  <span>1주차 1차시 출석 완료</span></div>
                <div><a href="https://fixture.test/two">1-1 신호의 소개</a>
                  <p>시작 9월 1일 오전 00:00 - 마감 9월 18일 오후 11:59 | 33:37</p>
                  <span>1주차 1차시 미완료</span></div>
                <div><a href="https://fixture.test/three">1-2 재생 시간 99분</a>
                  <p>시작 9월 1일 오전 00:00 - 마감 9월 18일 오후 11:59</p>
                  <span>1주차 2차시 예정</span></div>
              </div></body></html>""")
            navigator = LmsNavigator(SimpleNamespace(current_page=lambda: page), threading.Event())
            lessons = navigator.collect_lessons("신호 및 시스템")
            assert [lesson.duration_seconds for lesson in lessons] == [895, 2017, None]
            assert [lesson.status for lesson in lessons] == [
                AttendanceStatus.ATTENDED, AttendanceStatus.INCOMPLETE, AttendanceStatus.SCHEDULED
            ]
            assert [lesson.source_index for lesson in lessons] == [0, 1, 2]
            assert [lesson.available for lesson in lessons] == [True, True, False]
        finally:
            browser.close()
