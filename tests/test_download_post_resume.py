from __future__ import annotations

import io
import threading
import wave
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.downloader import DownloadResult
from knu_lms_assistant.errors import DownloadIncompleteError
from knu_lms_assistant.media_preferences import install_media_preferences
from knu_lms_assistant.observed_downloader import ObservedRequestDownloader
from knu_lms_assistant.player import VideoPlayer
from knu_lms_assistant.resume_prompt import ResumePromptHandler


MAIN_URL = "https://media.test/post-resume/ssmovie.mp4?token=never-log-this"


def _wav(seconds):
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(bytes(int(8000 * seconds) * 2))
    return output.getvalue()


@contextmanager
def _lesson(scenario):
    """Every network request is intercepted; no LMS/account is accessed."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context()
        install_media_preferences(context)
        page = context.new_page()
        page.set_default_timeout(1500)
        page.set_default_navigation_timeout(10000)
        loader, main = _wav(0.4), _wav(3.4)

        def serve(route):
            if route.request.url == "https://fixture.test/lesson":
                route.fulfill(content_type="text/html", body="<html><body></body></html>")
            elif route.request.url == "https://fixture.test/loader.wav":
                route.fulfill(content_type="audio/wav", body=loader)
            elif route.request.url == MAIN_URL:
                route.fulfill(content_type="audio/wav", body=main)
            else:
                route.abort()

        page.route("**/*", serve)
        page.goto("https://fixture.test/lesson")
        stop, logs = threading.Event(), []
        player = VideoPlayer(SimpleNamespace(current_page=lambda: page), stop,
                             logs.append, lambda _state: None)
        downloader = ObservedRequestDownloader(stop, logs.append, lambda *_args: None)

        def trigger():
            page.set_content('''
                <video id="video" preload="none" style="width:640px;height:360px"></video>
                <button id="initial-play" class="vc-front-screen-play-btn">Play</button>
            ''')
            page.evaluate('''({mainUrl, scenario}) => {
                const video = document.querySelector('video');
                const initial = document.querySelector('#initial-play');
                window.initialClicks = 0;
                window.nextClicks = 0;
                window.afterHandoffClicks = 0;
                window.noClicks = 0;
                window.handoffClicks = 0;
                window.loaderEnded = 0;
                window.mutedWhilePlaying = [];
                window.wrongChoice = 0;
                video.addEventListener('playing', () => {
                    window.mutedWhilePlaying.push(video.muted);
                });
                const mainPlayback = () => {
                    video.src = mainUrl;
                    video.muted = false; // Emulate the site's remembered volume.
                    video.play();
                };
                const addPlay = (afterHandoff = false) => {
                    const button = document.createElement('button');
                    button.id = afterHandoff ? 'after-handoff-play' : 'main-play';
                    button.className = 'vc-front-screen-play-btn';
                    button.textContent = 'Play';
                    button.onclick = () => {
                        if (afterHandoff) window.afterHandoffClicks += 1;
                        else window.nextClicks += 1;
                        button.remove();
                        if (scenario === 'handoff_then_new_control' && !afterHandoff) {
                            const popup = document.createElement('div');
                            popup.className = 'confirm-dialog-wrapper';
                            popup.innerHTML = '<p>본 콘텐츠의 진도체크를 시작합니다. ' +
                                '실행중인 다른 콘텐츠의 진도체크는 중단됩니다.</p>' +
                                '<button>확인</button><button>취소</button>';
                            popup.querySelector('button').onclick = () => {
                                window.handoffClicks += 1;
                                popup.remove();
                                setTimeout(() => addPlay(true), 300);
                            };
                            popup.querySelectorAll('button')[1].onclick = () => window.wrongChoice++;
                            document.body.append(popup);
                        } else {
                            mainPlayback();
                        }
                    };
                    document.body.append(button);
                };
                video.addEventListener('ended', () => {
                    if (window.loaderEnded) return;
                    window.loaderEnded += 1;
                    if (scenario === 'no_history') {
                        mainPlayback();
                        return;
                    }
                    if (scenario === 'no_history_new_control') {
                        addPlay();
                        return;
                    }
                    setTimeout(() => {
                        const popup = document.createElement('div');
                        popup.className = 'confirm-dialog-wrapper';
                        popup.innerHTML = '<p>이전에 시청했던 14:54부터 이어서 보시겠습니까?</p>' +
                            '<button>예</button><button>아니오</button>';
                        popup.querySelector('button').onclick = () => window.wrongChoice++;
                        popup.querySelectorAll('button')[1].onclick = () => {
                            window.noClicks += 1;
                            popup.remove();
                            if (scenario === 'queued_main') {
                                initial.remove();
                                video.src = mainUrl;
                                video.preload = 'none';
                                // Merely setting src does not generate a request.
                                addPlay();
                            } else if (scenario === 'ended_loader_new_control' ||
                                       scenario === 'handoff_then_new_control') {
                                // The ended loader and its original control stay
                                // visible. Only the NEW control starts the lecture.
                                addPlay();
                            } else if (scenario === 'normal_auto_play') {
                                setTimeout(mainPlayback, 400);
                            } else if (scenario === 'slow_auto_transition' ||
                                       scenario === 'autoplay_before_nudge') {
                                setTimeout(mainPlayback, 3200);
                            }
                        };
                        document.body.append(popup);
                    }, 300);
                });
                initial.onclick = () => {
                    window.initialClicks += 1;
                    if (scenario === 'paused_main_load') {
                        // Request/metadata arrive, but no playing event ever
                        // follows. The download must not wait for playback.
                        video.src = mainUrl;
                        video.load();
                        return;
                    }
                    video.src = '/loader.wav';
                    video.play();
                };
                if (scenario === 'autoplay_before_nudge') {
                    // Some LMS skins start the loader as the page loads, so
                    // the resume prompt can arrive before observe() nudges it.
                    video.src = '/loader.wav';
                    video.play();
                }
            }''', {"mainUrl": MAIN_URL, "scenario": scenario})

        try:
            yield page, player, downloader, logs, trigger
        finally:
            browser.close()


def test_captured_paused_main_does_not_block_inside_playback_start(tmp_path):
    from knu_lms_assistant.download_playback import DownloadPlaybackPreparation
    with _lesson('paused_main_load') as (page, player, downloader, logs, trigger):
        downloader.download = Mock(side_effect=lambda observed, target: DownloadResult(target, 100, 100))
        with ResumePromptHandler(page, logs.append, allow_progress_handoff=True,
                                 restart_from_beginning=True) as prompts:
            with DownloadPlaybackPreparation(player, prompts, logs.append) as preparation:
                downloader.capture_and_download(page, tmp_path/'paused.mp4', trigger,
                    lambda: preparation.start(timeout_seconds=.4), request_timeout_seconds=5,
                    playback_cleanup=player.pause, on_wait=preparation.handle_pending)
        downloader.download.assert_called_once()
        assert page.evaluate('window.initialClicks') == 1
        assert page.locator('video').evaluate('video => video.paused')


@pytest.mark.parametrize("scenario", [
    "queued_main", "ended_loader_new_control", "handoff_then_new_control",
    "normal_auto_play", "slow_auto_transition", "autoplay_before_nudge", "no_history",
    "no_history_new_control",
])
def test_download_preparation_continues_after_restart_choice(tmp_path, scenario):
    from knu_lms_assistant.download_playback import DownloadPlaybackPreparation

    with _lesson(scenario) as (page, player, downloader, logs, trigger):
        def save(observed, target):
            assert observed.url == MAIN_URL
            assert page.locator('video').evaluate('video => video.paused') is True
            assert page.evaluate('window.noClicks') == int(scenario not in {'no_history', 'no_history_new_control'})
            assert page.evaluate('window.wrongChoice') == 0
            assert page.locator('.confirm-dialog-wrapper').count() == 0
            return DownloadResult(target, 100, 100)

        downloader.download = Mock(side_effect=save)
        with ResumePromptHandler(page, logs.append, allow_progress_handoff=True,
                                 restart_from_beginning=True) as prompts:
            with DownloadPlaybackPreparation(player, prompts, logs.append) as preparation:
                downloader.capture_and_download(
                    page, tmp_path / 'lecture.mp4', trigger,
                    nudge=lambda: preparation.start(timeout_seconds=3),
                    request_timeout_seconds=14,
                    playback_cleanup=player.pause,
                    on_wait=preparation.handle_pending,
                    prompt_count=lambda: prompts.handled_prompt_count,
                )
                diagnostic = preparation.describe()
                expected_prompts = int(scenario not in {'no_history', 'no_history_new_control'}) + int(
                    scenario == 'handoff_then_new_control'
                )
                assert prompts.handled_prompt_count == expected_prompts

        downloader.download.assert_called_once()
        expected_initial_clicks = int(scenario != 'autoplay_before_nudge')
        assert page.evaluate('window.initialClicks') == expected_initial_clicks, 'Never restart the old loader'
        needs_control = scenario in {'queued_main', 'ended_loader_new_control',
                                     'handoff_then_new_control', 'no_history_new_control'}
        assert page.evaluate('window.nextClicks') == int(needs_control)
        handoff = int(scenario == 'handoff_then_new_control')
        assert page.evaluate('window.handoffClicks') == handoff
        assert page.evaluate('window.afterHandoffClicks') == handoff
        mute_states = page.evaluate('window.mutedWhilePlaying')
        assert mute_states and all(mute_states)
        diagnostic_text = '\n'.join(logs) + str(diagnostic)
        assert 'https://' not in diagnostic_text
        assert 'never-log-this' not in diagnostic_text
        assert 'token=' not in diagnostic_text
        assert '다운로드 요청 진단: 요청 확인' in diagnostic_text
        assert '수집 1개' in diagnostic_text
        if scenario in {'no_history', 'normal_auto_play'}:
            # Same MAIN_URL, loader, observer and preparation; only history
            # presence differs. Both must capture without replaying the loader.
            phase_label = '처리 확인 전' if scenario == 'no_history' else '1개 처리 후'
            candidates = 2 if scenario == 'no_history' else 1  # Includes loader.
            assert f'{phase_label}(후보 {candidates}, 수집 1)' in diagnostic_text


@pytest.mark.parametrize("scenario", [
    "no_history", "normal_auto_play", "queued_main", "handoff_then_new_control",
])
def test_other_mp4_name_downloads_with_or_without_resume_chain(monkeypatch, tmp_path, scenario):
    """Regression for the actual diagnostic: a loaded other-name main MP4."""
    from knu_lms_assistant.download_playback import DownloadPlaybackPreparation
    monkeypatch.setitem(globals(), 'MAIN_URL',
                        'https://media.test/private-title/other.mp4?token=private-secret')
    with _lesson(scenario) as (page, player, downloader, logs, trigger):
        def save(observed, target):
            assert observed.url == MAIN_URL
            assert page.locator('video').evaluate('v => v.currentSrc') == MAIN_URL
            assert page.locator('video').evaluate('v => v.paused') is True
            assert page.locator('.confirm-dialog-wrapper').count() == 0
            return DownloadResult(target, 100, 100)
        downloader.download = Mock(side_effect=save)
        with ResumePromptHandler(page, logs.append, allow_progress_handoff=True,
                                 restart_from_beginning=True) as prompts:
            with DownloadPlaybackPreparation(player, prompts, logs.append) as preparation:
                downloader.capture_and_download(
                    page, tmp_path / 'lecture.mp4', trigger,
                    nudge=lambda: preparation.start(timeout_seconds=3),
                    request_timeout_seconds=14,
                    playback_cleanup=player.pause,
                    on_wait=preparation.handle_pending,
                    prompt_count=lambda: prompts.handled_prompt_count,
                    expected_duration_seconds=3.4,
                )
        text = '\n'.join(logs)
        assert page.evaluate('window.noClicks') == int(scenario != 'no_history')
        assert page.locator('video').evaluate('v => v.currentSrc') == MAIN_URL
        assert '다운로드 요청 진단: 요청 확인' in text
        assert '다운로드 본영상 확인: 현재 영상 요청과 강의 길이를 대조했습니다.' in text
        assert page.evaluate('window.handoffClicks') == int(scenario == 'handoff_then_new_control')
        assert 'private-title' not in text and 'private-secret' not in text
        downloader.download.assert_called_once()
        assert all(page.evaluate('window.mutedWhilePlaying'))


def test_old_one_shot_download_callbacks_leave_queued_main_stopped(tmp_path):
    """Control experiment: the previous callbacks reproduce the reported miss."""
    with _lesson('queued_main') as (page, player, downloader, logs, trigger):
        downloader.download = Mock()
        with ResumePromptHandler(page, logs.append, allow_progress_handoff=True,
                                 restart_from_beginning=True) as prompts:
            with pytest.raises(DownloadIncompleteError, match='MP4 요청을 발견하지 못했습니다'):
                downloader.capture_and_download(
                    page, tmp_path / 'lecture.mp4', trigger,
                    nudge=lambda: player.start(timeout_seconds=3, on_wait=prompts.handle_pending),
                    request_timeout_seconds=7,
                    playback_cleanup=player.pause,
                    on_wait=prompts.handle_pending,
                )
        assert page.evaluate('window.noClicks') == 1
        assert page.evaluate('window.initialClicks') == 1
        assert page.evaluate('window.nextClicks') == 0
        assert page.locator('#main-play').is_visible()
        assert page.locator('video').evaluate('video => video.paused') is True
        downloader.download.assert_not_called()
