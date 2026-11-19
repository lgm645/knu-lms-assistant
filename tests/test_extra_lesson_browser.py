"""Scrape the screenshot's non-numeric lecture, including its own metadata."""
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.controller import AutomationController
from knu_lms_assistant.lesson_rules import select_downloadable_lessons, select_watchable_lessons
from knu_lms_assistant.lms_navigator import LmsNavigator
from knu_lms_assistant.models import AttendanceStatus, Lesson
from knu_lms_assistant.paths import lesson_filename


@pytest.fixture(scope='module')
def chrome():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=True)
        yield browser
        browser.close()


def test_refresh_uses_extra_display_identity_not_optional_numeric_metadata():
    extra = Lesson('extra', '신호 및 시스템', '7-extra 신호 및 시스템',
                   '/extra', week=7, sequence=4, sequence_label='extra')
    without_metadata = replace(extra, sequence=None)
    legacy = replace(extra, sequence_label=None)
    numeric = replace(extra, title='7-4 신호 및 시스템', sequence_label=None)
    assert AutomationController._same_lesson(extra, without_metadata)
    assert AutomationController._same_lesson(legacy, without_metadata)
    assert not AutomationController._same_lesson(extra, numeric)
    assert not AutomationController._same_lesson(numeric, extra)


@pytest.mark.parametrize('metadata', ['7주차 | 4차시', '7주차'])
def test_extra_is_scraped_selected_named_and_matched_without_guessed_number(chrome, metadata):
    context = chrome.new_context()
    root = 'https://fixture.test/courses/12001'
    title = '7-extra 신호 및 시스템(부분재개발_260417)'
    rows = (
        '<div><a href="/courses/12001/modules/items/3">7-3 신호 및 시스템</a>'
        '<div>시작 10월 10일 오전 00:00 | 29:55</div><div>7주차 | 3차시 출석 완료</div></div>'
        f'<div><a href="/courses/12001/modules/items/4">{title}</a>'
        f'<div>시작 10월 10일 오전 00:00 | 35:39</div><div>{metadata} -</div></div>'
    )
    pages = {root+'/room': rows, root+'/modules/items/4': (
        f'<title>{title}</title><h2>{title}</h2>'
        '<video style="width:640px;height:360px"></video>'
    )}
    context.route('**/*', lambda route: route.fulfill(
        content_type='text/html; charset=utf-8', body=pages.get(route.request.url, '')
    ))
    page = context.new_page()
    navigator = LmsNavigator(SimpleNamespace(current_page=lambda: page), threading.Event(),
                             readiness_timeout_seconds=3)
    try:
        page.goto(root+'/room')
        lessons = navigator.collect_lessons('신호및시스템 | 006 분반')
        assert len(lessons) == 2
        extra = lessons[1]
        assert extra.title == title
        assert extra.number == '7-extra'
        assert extra.sequence == (4 if '4차시' in metadata else None)
        assert extra.source_index == 1
        assert extra.status is AttendanceStatus.UNKNOWN
        assert extra.duration_seconds == 2139
        assert select_watchable_lessons(lessons) == [extra]
        assert select_downloadable_lessons(lessons) == lessons
        assert lesson_filename(extra) == '7-extra. 신호 및 시스템(부분재개발_260417).mp4'
        navigator.open_lesson(extra)
        assert navigator.current_lesson_matches(extra)
        assert navigator.current_lesson_matches(replace(extra, url=''))
        page.locator('h2').evaluate("node => node.textContent='7-3 신호 및 시스템'")
        assert not navigator.current_lesson_matches(extra)  # Old DOM must not pass.
    finally:
        context.close()
