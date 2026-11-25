from __future__ import annotations

import io
import threading
import wave
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

import knu_lms_assistant.player as player_module
from knu_lms_assistant.errors import PlaybackStartError
from knu_lms_assistant.player import VideoPlayer, VideoState


MAIN = "https://media.test/lecture/ssmovie.mp4?token=fixture-only"


def state(duration=0.8, *, ended=True, src="https://fixture.test/loader.wav", visible=True):
    return VideoState(duration if ended else 0.1, duration, ended, ended, 1, 4, src, visible)


def fake_player(monkeypatch, *, expected=2088, timeout=4):
    clock = SimpleNamespace(now=10.0)
    page = SimpleNamespace(wait_for_timeout=lambda milliseconds: setattr(
        clock, "now", clock.now + milliseconds / 1000
    ))
    logs, progress = [], []
    player = VideoPlayer(
        SimpleNamespace(current_page=lambda: page), threading.Event(),
        logs.append, progress.append, expected_duration_seconds=expected,
        main_transition_timeout_seconds=timeout,
    )
    monkeypatch.setattr(player_module.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(player_module, "ensure_media_preferences", lambda _page: None)
    player._video = Mock(return_value=Mock())
    player._force_one_x = Mock()
    player._click_play_control = Mock(return_value=True)
    player._click_player_surface = Mock(return_value=True)
    return player, clock, logs, progress


@pytest.mark.parametrize("expected", [None, 2088])
def test_unrecognized_delayed_prompt_never_completes_loader(monkeypatch, expected):
    player, clock, logs, progress = fake_player(monkeypatch, expected=expected)
    player._read = Mock(return_value=state())
    polls = Mock(return_value=False)  # A missed popup must not make ended safe.
    with pytest.raises(PlaybackStartError, match="본영상"):
        player.wait_until_ended(on_wait=polls)
    assert clock.now >= 14
    assert polls.call_count >= 5
    assert not progress
    assert not any("자연 재생 종료" in line for line in logs)


def test_expected_length_rejects_longer_intro_and_waits_for_main(monkeypatch):
    player, clock, logs, progress = fake_player(monkeypatch, timeout=10)
    def read(_video):
        if clock.now < 14:
            return state(5)
        return state(2088, ended=clock.now >= 16, src="blob:main")
    player._read = Mock(side_effect=read)
    prompts = Mock(side_effect=lambda: 12 <= clock.now < 12.5)
    end = player.wait_until_ended(on_wait=prompts)
    assert clock.now >= 17
    assert end.duration == 2088
    assert all(item.duration == 2088 for item in progress)
    assert sum("자연 재생 종료" in line for line in logs) == 1


def test_known_short_main_resumed_at_end_is_valid(monkeypatch):
    player, _clock, _logs, progress = fake_player(monkeypatch, expected=0.7)
    player._read = Mock(return_value=state(0.7, src=MAIN))
    end = player.wait_until_ended(on_wait=Mock(return_value=False))
    assert end.current_src == MAIN
    assert progress and all(item.current_src == MAIN for item in progress)


def test_pending_prompt_prevents_stable_main_end_until_it_closes(monkeypatch):
    player, clock, logs, _progress = fake_player(monkeypatch)
    player._read = Mock(return_value=state(2088, src=MAIN))
    polls = Mock(side_effect=lambda: clock.now < 13.0)
    end = player.wait_until_ended(on_wait=polls)
    assert end.current_src == MAIN
    assert clock.now >= 13.0
    assert polls.call_count >= 5
    assert sum("자연 재생 종료" in line for line in logs) == 1


def test_start_does_not_click_player_behind_pending_prompt(monkeypatch):
    player, clock, _logs, _progress = fake_player(monkeypatch, expected=2088)
    player._read = Mock(return_value=state(2088, ended=False, src=MAIN))
    result = player.start(timeout_seconds=5, on_wait=lambda: clock.now < 12)
    assert clock.now >= 12
    assert result.current_src == MAIN
    player._click_play_control.assert_not_called()
    player._click_player_surface.assert_not_called()


def test_start_stays_bounded_if_confirmed_prompt_never_closes(monkeypatch):
    player, clock, _logs, _progress = fake_player(monkeypatch)
    with pytest.raises(PlaybackStartError):
        player.start(timeout_seconds=2, on_wait=lambda: True)
    assert clock.now >= 12
    player._video.assert_not_called()
    player._click_play_control.assert_not_called()
    player._click_player_surface.assert_not_called()


def test_hidden_main_is_not_completion_evidence(monkeypatch):
    player, _clock, _logs, progress = fake_player(monkeypatch)
    player._read = Mock(return_value=state(2088, src=MAIN, visible=False))
    with pytest.raises(PlaybackStartError):
        player.wait_until_ended()
    assert not progress


def test_start_does_not_replay_already_ended_loader(monkeypatch):
    player, _clock, logs, _progress = fake_player(monkeypatch)
    player._read = Mock(return_value=state())
    with pytest.raises(PlaybackStartError, match="본영상"):
        player.start(timeout_seconds=2, on_wait=Mock(return_value=False))
    player._click_play_control.assert_not_called()
    player._click_player_surface.assert_not_called()
    assert not any("1배속 재생을 시작" in line for line in logs)


def test_start_reports_loader_without_claiming_main_playback(monkeypatch):
    player, _clock, logs, progress = fake_player(monkeypatch)
    player._read = Mock(return_value=state(ended=False))
    initial = player.start(timeout_seconds=2)
    assert initial.duration == 0.8
    assert any("초기 로딩" in line for line in logs)
    assert not any("1배속 재생을 시작" in line for line in logs)
    assert not progress


@pytest.mark.parametrize(("duration", "src", "expected", "accepted"), [
    (0.8, "", None, False), (2, "", None, False),
    (60, "", None, True), (5, "blob:intro", 2088, False),
    (2088, "blob:main", 2088, True), (2089, "blob:main", 2088, True),
    (1800, "blob:other", 2088, False), (0.7, MAIN, 2088, False),
    (0.7, MAIN, 0.7, True), (0.7, MAIN, None, False),
    (2.969633, MAIN, None, False), (2.969633, "", None, False),
    (0.7, "blob:main", 0.7, False), (1.8, MAIN, 0.7, False),
    (0.8, "https://media.test/ssmovie.mp4.bak", 2088, False),
    (0.8, "https://media.test/loader.wav?next=/ssmovie.mp4", 2088, False),
])
def test_loaded_media_evidence(monkeypatch, duration, src, expected, accepted):
    player, *_rest = fake_player(monkeypatch, expected=expected)
    assert player._is_main_video_state(state(duration, src=src)) is accepted


def silent_wav(seconds):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(bytes(int(8000 * seconds) * 2))
    return stream.getvalue()


def test_real_chrome_late_prompt_then_replaced_main_ignores_hidden_loader():
    loader, main = silent_wav(0.35), silent_wav(0.7)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        page.set_default_timeout(1500)
        page.set_default_navigation_timeout(10000)
        def serve(route):
            if route.request.url == MAIN:
                route.fulfill(content_type="audio/wav", body=main)
            elif route.request.url.endswith("loader.wav"):
                route.fulfill(content_type="audio/wav", body=loader)
            elif route.request.url == "https://fixture.test/lesson":
                route.fulfill(content_type="text/html", body="<body></body>")
            else:
                route.abort()
        page.route("**/*", serve)
        try:
            page.goto("https://fixture.test/lesson")
            page.set_content('''
                <video id="loader" style="width:900px;height:500px"></video>
                <button id="play" class="vc-front-screen-play-btn">Play</button>
            ''')
            page.evaluate('''mainUrl => {
                const loader = document.querySelector('video');
                window.playClicks = 0;
                window.promptClicks = 0;
                loader.addEventListener('ended', () => {
                    setTimeout(() => {
                        const yes = document.createElement('button');
                        yes.id = 'continue'; yes.textContent = '예';
                        yes.onclick = () => {
                            window.promptClicks++;
                            yes.remove();
                            setTimeout(() => {
                                loader.style.display = 'none';
                                const main = document.createElement('video');
                                main.id = 'main'; main.src = mainUrl;
                                main.style.cssText = 'width:640px;height:360px';
                                main.muted = true;
                                document.body.append(main);
                                main.play();
                            }, 900);
                        };
                        document.body.append(yes);
                    }, 1800); // The old one-second stability guard failed here.
                }, {once:true});
                document.querySelector('#play').onclick = () => {
                    window.playClicks++;
                    loader.src = '/loader.wav'; loader.muted = true; loader.play();
                };
            }''', MAIN)
            logs, progress = [], []
            player = VideoPlayer(
                SimpleNamespace(current_page=lambda: page), threading.Event(),
                logs.append, progress.append, expected_duration_seconds=0.7,
                main_transition_timeout_seconds=10,
            )
            def on_wait():
                button = page.locator('#continue')
                if button.count() and button.is_visible():
                    button.click()
                    return True
                return False
            player.start(timeout_seconds=3, on_wait=on_wait)
            end = player.wait_until_ended(on_wait=on_wait)
            assert end.current_src == MAIN
            assert 0.6 < end.duration < 1
            assert progress and all(item.current_src == MAIN for item in progress)
            assert page.evaluate('window.playClicks') == 1
            assert page.evaluate('window.promptClicks') == 1
            assert page.locator('#loader').evaluate('v => v.ended')
            assert player._video().get_attribute('id') == 'main'
            assert sum('자연 재생 종료' in line for line in logs) == 1
        finally:
            browser.close()
