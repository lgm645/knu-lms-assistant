"""Exercise lesson identity against real DOMs without contacting the LMS."""
from dataclasses import replace
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.errors import PlaybackStartError
from knu_lms_assistant.lms_navigator import LmsNavigator
from knu_lms_assistant.models import AttendanceStatus, Lesson
from knu_lms_assistant.player import VideoPlayer
from test_controller_playback_failure import _controller_without_worker
from test_download_entry_order import download_flow
from test_player_browser import FAKE_VIDEO_SCRIPT


ORIGIN = "https://canvas.fixture.test"
ITEM_URL = ORIGIN + "/courses/12001/modules/items/20001"
VIDEO = '<video style="display:block;width:640px;height:360px"></video>'
LESSON = Lesson(
    lesson_id="five-one", course_name="신호 및 시스템", title="5-1 신호 및 시스템",
    url=ITEM_URL, week=5, sequence=1, source_index=0,
    status=AttendanceStatus.INCOMPLETE,
)


@pytest.fixture(scope="module")
def chrome():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        yield browser
        browser.close()


@pytest.fixture
def site(chrome):
    context = chrome.new_context()
    documents = {}

    def serve(route):
        route.fulfill(
            content_type="text/html; charset=utf-8",
            body=documents.get(route.request.url, "<title>Canvas</title>"),
        )

    # Includes external-frame and media URLs: every request stays in memory.
    context.route("**/*", serve)
    page = context.new_page()
    browser = SimpleNamespace(current_page=lambda: page)
    navigator = LmsNavigator(browser, threading.Event(), readiness_timeout_seconds=2)

    def load(body, url=ITEM_URL, frames=None):
        documents.clear()
        documents[url] = body
        documents.update(frames or {})
        page.goto(url)
        return navigator

    yield page, navigator, load
    context.close()


def test_observed_canvas_item_with_split_title_and_nested_player_is_ready(site):
    _page, navigator, load = site
    wrapper = "https://media.fixture.test/wrapper"
    player = "https://media.fixture.test/player"
    load(
        '<title>Canvas</title><div class="custom-title"><span>5 - </span>'
        '<span>1</span><span> 신호 및 시스템</span></div>'
        f'<iframe src="{wrapper}" width="800" height="500"></iframe>',
        ITEM_URL + "?return_url=%2Fnew-list",
        {
            wrapper: f'<iframe src="{player}" width="700" height="400"></iframe>',
            player: '<button class="vc-front-screen-play-btn" '
                    'style="width:80px;height:80px">재생</button>',
        },
    )
    wanted = replace(LESSON, url=ITEM_URL + "?return_url=%2Fold-list")
    assert navigator.current_lesson_matches(wanted)


def test_real_navigation_reaches_single_muted_play_click_in_nested_frame(site):
    page, navigator, load = site
    wrapper = "https://media.fixture.test/launch-wrapper"
    player_url = "https://media.fixture.test/launch-player"
    player_html = (
        '<div id="player" style="width:640px;height:360px">'
        '<button class="vc-front-screen-play-btn" '
        'style="width:100px;height:100px">재생</button></div><script>'
        + FAKE_VIDEO_SCRIPT
        + """
        window.overlayClicks = 0;
        document.querySelector('.vc-front-screen-play-btn').addEventListener('click', () => {
            window.overlayClicks += 1;
            installPlayingVideo(document.querySelector('#player'));
            document.querySelector('video').playbackRate = 2;
        });
        </script>
        """
    )
    load(
        f'<a href="{ITEM_URL}">5-1 신호 및 시스템</a>',
        ORIGIN + "/courses/12001/room",
        {
            ITEM_URL: '<title>Canvas</title><div class="custom-title">'
                      '<span>5 - </span><span>1 신호 및 시스템</span></div>'
                      f'<iframe src="{wrapper}" width="850" height="550"></iframe>',
            wrapper: f'<iframe src="{player_url}" width="750" height="450"></iframe>',
            player_url: player_html,
        },
    )

    navigator.open_lesson(LESSON)
    player = VideoPlayer(navigator.browser, threading.Event(), lambda _: None, lambda _: None,
                         expected_duration_seconds=60, startup_timeout_seconds=3)
    state = player.start()

    frame = next(frame for frame in page.frames if frame.url == player_url)
    assert frame.evaluate("window.overlayClicks") == 1
    assert frame.locator("video").evaluate("video => video.muted")
    assert not state.paused
    assert state.playback_rate == 1


@pytest.mark.parametrize("title_markup", [
    '<div role="heading">５ − １　신호 및\u200b 시스템</div>',
    '<title>５ — １　신호및시스템</title>',
])
def test_normalized_heading_or_tab_title_matches_exact_number(site, title_markup):
    _page, navigator, load = site
    load(title_markup + VIDEO)
    # Without a link identity, the normalized title AND visible player are needed.
    assert navigator.current_lesson_matches(replace(LESSON, url=""))


@pytest.mark.parametrize("url", [
    ORIGIN + "/courses/12001/modules/items/20002",
    ORIGIN + "/courses/99999/modules/items/20001",
    "https://other.fixture.test/courses/12001/modules/items/20001",
])
def test_wrong_canvas_identity_cannot_pass_with_matching_heading_and_player(site, url):
    _page, navigator, load = site
    load("<h2>5-1 신호 및 시스템</h2>" + VIDEO, url)
    assert not navigator.current_lesson_matches(LESSON)


def test_canvas_non_return_query_is_not_discarded(site):
    _page, navigator, load = site
    load("<h2>5-1 신호 및 시스템</h2>" + VIDEO, ITEM_URL + "?version=2")
    assert not navigator.current_lesson_matches(replace(LESSON, url=ITEM_URL + "?version=1"))


def test_generic_query_routed_lessons_keep_distinct_identity(site):
    _page, navigator, load = site
    url = ORIGIN + "/player?lesson=two"
    load("<h2>5-1 신호 및 시스템</h2>" + VIDEO, url)
    wanted = replace(LESSON, url=ORIGIN + "/player?lesson=one")
    assert not navigator.current_lesson_matches(wanted)


@pytest.mark.parametrize("stale_title", [
    "<title>15-1 신호 및 시스템</title>",
    "<h2>5-10 신호 및 시스템</h2>",
])
def test_explicit_other_number_vetoes_same_url_and_visible_player(site, stale_title):
    _page, navigator, load = site
    load(stale_title + VIDEO)
    assert not navigator.current_lesson_matches(LESSON)


def test_loading_waits_for_late_visible_player_without_heading(site):
    page, navigator, load = site
    load("<title>Canvas</title><main>로딩 중</main>")
    assert not navigator.current_lesson_matches(LESSON)
    page.evaluate("""() => setTimeout(() => {
        const player = document.createElement('video');
        player.style.cssText = 'display:block;width:640px;height:360px';
        document.body.append(player);
    }, 200)""")
    assert navigator.wait_for_current_lesson(LESSON, timeout_seconds=2)


def test_video_in_hidden_parent_frame_is_not_ready(site):
    _page, navigator, load = site
    wrapper = "https://media.fixture.test/hidden-wrapper"
    child = "https://media.fixture.test/hidden-player"
    load(
        f'<title>Canvas</title><iframe src="{wrapper}" style="display:none"></iframe>',
        frames={
            wrapper: f'<iframe src="{child}" width="700" height="400"></iframe>',
            child: VIDEO,
        },
    )
    assert not navigator.current_lesson_matches(LESSON)


def test_open_lesson_readiness_timeout_is_safe_playback_failure(site):
    _page, navigator, load = site
    load("<title>Canvas</title><main>로딩 중</main>")
    navigator.readiness_timeout_seconds = 0.15
    with pytest.raises(PlaybackStartError):
        navigator.open_lesson(LESSON)


def test_watch_readiness_failure_does_not_hold_and_advance():
    controller = _controller_without_worker()
    navigator = MagicMock()
    next_lesson = replace(LESSON, lesson_id="five-two", title="5-2 신호 및 시스템",
                          sequence=2, source_index=1)
    lessons = [LESSON, next_lesson]
    navigator.prepare_lesson_list.return_value = lessons
    navigator.open_lesson.side_effect = PlaybackStartError("강의 화면 준비를 확인하지 못했습니다.")
    controller._fresh_lesson = lambda _navigator, _course, wanted: (wanted, lessons)
    controller._video_player = MagicMock()

    with pytest.raises(PlaybackStartError):
        controller._watch_course(navigator, MagicMock(), LESSON.course_name)

    navigator.open_lesson.assert_called_once_with(LESSON)
    navigator.has_next.assert_not_called()
    navigator.click_next.assert_not_called()
    navigator.go_to_lesson_list.assert_not_called()
    controller._video_player.assert_not_called()


def test_download_readiness_failure_does_not_advance(monkeypatch, tmp_path):
    flow = download_flow(monkeypatch, count=2)
    flow.navigator.open_lesson.side_effect = PlaybackStartError("강의 화면 준비를 확인하지 못했습니다.")

    with pytest.raises(PlaybackStartError):
        flow.controller._download_course(flow.navigator, flow.browser, "신호및시스템", tmp_path)

    flow.navigator.open_lesson.assert_called_once_with(flow.lessons[0])
    flow.navigator.go_to_lesson_list.assert_not_called()
    flow.players[0].start.assert_not_called()
    assert not any(step.startswith("download:") for step in flow.sequence)
