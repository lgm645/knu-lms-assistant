"""Short regressions for automatic interruption recovery and user intent."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.errors import OperationStopped, PlaybackStartError
from knu_lms_assistant.media_preferences import install_media_preferences
from knu_lms_assistant.player import VideoPlayer, VideoState
from test_playback_resume_integration import silent_wav


@pytest.fixture
def rig(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    def wait(milliseconds):
        clock.now += milliseconds / 1000
    page = SimpleNamespace(wait_for_timeout=wait)
    stop = SimpleNamespace(is_set=lambda: False)
    monkeypatch.setattr('knu_lms_assistant.player.time.monotonic', lambda: clock.now)
    player = VideoPlayer(SimpleNamespace(current_page=lambda: page), stop, Mock(), Mock(),
                         expected_duration_seconds=60, stall_timeout_seconds=20)
    player._ensure_playback_observation = Mock()
    player._video = Mock(return_value=object())
    player.pause = Mock()
    return clock, player, stop


def media(*, paused=True, ended=False, user_paused=False, position=10):
    return VideoState(position, 60, paused, ended, 1, 4,
                      'https://fixture.test/main.mp4', user_paused=user_paused)


def test_observed_site_pause_recovers_after_two_seconds(rig):
    clock, player, _ = rig
    resumed = []
    def click(*args, **kwargs):
        resumed.append(clock.now)
        return 'clicked'
    player.prepare_download_step = Mock(side_effect=click)
    player._read = lambda _: media() if not resumed else media(
        paused=clock.now >= 5, ended=clock.now >= 5,
        position=60 if clock.now >= 5 else 10 + clock.now)
    assert player.wait_until_ended().ended
    assert 2 <= resumed[0] < 3
    assert len(resumed) == 1
    assert player._interruption_recovery_attempts == 1
    player.prepare_download_step.assert_called_once_with(None, allow_click=True, start_paused_main=True)


@pytest.mark.parametrize('intent', [True, None])
def test_user_or_unknown_pause_is_not_overridden_or_timed_out(rig, intent):
    clock, player, stop = rig
    player.stall_timeout_seconds = 2
    player._read = lambda _: media(user_paused=intent)
    player.prepare_download_step = Mock(return_value='clicked')
    stop.is_set = lambda: clock.now >= 6
    with pytest.raises(OperationStopped):
        player.wait_until_ended()
    player.prepare_download_step.assert_not_called()


def test_site_pause_retries_are_bounded_and_never_mark_completion(rig):
    clock, player, _ = rig
    clicks = []
    player._read = lambda _: media()
    player.prepare_download_step = Mock(side_effect=lambda *a, **kw: clicks.append(clock.now) or 'clicked')
    with pytest.raises(PlaybackStartError, match='현재 화면에서 중지'):
        player.wait_until_ended()
    assert len(clicks) == 2
    assert clicks[1] - clicks[0] >= 10
    assert all(not call.args[0].ended for call in player.progress.call_args_list)


def test_playing_but_buffered_position_waits_then_stops_without_click(rig):
    _, player, _ = rig
    player._read = lambda _: media(paused=False)
    player.prepare_download_step = Mock(return_value='clicked')
    with pytest.raises(PlaybackStartError, match='20초'):
        player.wait_until_ended()
    player.prepare_download_step.assert_not_called()
    assert any('네트워크 로딩' in call.args[0] for call in player.log.call_args_list)


@pytest.fixture
def real_media():
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel='chrome', headless=True)
        context = chrome.new_context()
        install_media_preferences(context)
        wav = silent_wav(5)
        def serve(route):
            if route.request.url.endswith('main.wav'):
                route.fulfill(content_type='audio/wav', body=wav)
            else:
                route.fulfill(content_type='text/html; charset=utf-8', body='''
                    <video id="video" src="/main.wav" style="width:640px;height:360px"></video>
                    <button id="play" onclick="video.play()">재생</button>
                    <button id="pause" onclick="video.pause()"><span>일시정지</span></button>
                ''')
        context.route('**/*', serve)
        page = context.new_page()
        page.goto('https://fixture.test/lesson')
        player = VideoPlayer(SimpleNamespace(current_page=lambda: page),
                             SimpleNamespace(is_set=lambda: False), Mock(), Mock(),
                             expected_duration_seconds=5, main_transition_timeout_seconds=10,
                             stall_timeout_seconds=10)
        yield page, player
        context.close()
        chrome.close()


def test_real_pause_input_outside_known_wrapper_is_preserved(real_media):
    page, player = real_media
    player.start()
    page.locator('#pause span').click()
    page.wait_for_function('video.paused')
    assert player._read(page.locator('video')).user_paused is True
    page.wait_for_timeout(1100)
    # A duplicate site event must not erase an already observed manual pause.
    page.evaluate("video.dispatchEvent(new Event('pause'))")
    assert player._read(page.locator('video')).user_paused is True
    page.locator('#play').click()
    page.wait_for_function('!video.paused')
    page.evaluate('video.pause()')
    page.wait_for_function('video.paused')
    assert player._read(page.locator('video')).user_paused is False


def test_real_site_pause_recovers_through_visible_ui_and_ends(real_media):
    page, player = real_media
    page.evaluate('''() => {
        let scheduled=false;
        video.addEventListener('playing', () => {
            if (!scheduled) {scheduled=true; setTimeout(() => video.pause(), 400);}
        });
        window.clicks=0;
        document.querySelector('#play').addEventListener('click', () => window.clicks++);
    }''')
    player.start()
    assert player.wait_until_ended().ended
    assert player._interruption_recovery_attempts == 1
    assert page.evaluate('window.clicks') == 2  # Initial launch and one recovery.
    assert page.evaluate('video.muted') is True
