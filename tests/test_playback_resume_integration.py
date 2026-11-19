from __future__ import annotations

import io
import threading
import time
import wave
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.downloader import DownloadResult
from knu_lms_assistant.download_playback import DownloadPlaybackPreparation
from knu_lms_assistant.media_preferences import install_media_preferences
from knu_lms_assistant.observed_downloader import ObservedRequestDownloader
from knu_lms_assistant.player import VideoPlayer
from knu_lms_assistant.resume_prompt import ResumePromptHandler


MAIN_URL = "https://media.test/course/ssmovie.mp4?token=fixture-only"


def silent_wav(seconds: float) -> bytes:
    stream = io.BytesIO()
    with wave.open(stream, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(bytes(int(8000 * seconds) * 2))
    return stream.getvalue()


@pytest.mark.parametrize(("mode", "prompt_kind"), [
    ("download", "html"), ("download", "native"),
    ("watch", "html"), ("watch", "native"),
    ("watch", "screenshot"), ("download", "screenshot"),
    ("watch", "screenshot_closing"), ("download", "screenshot_closing"),
    ("download", "handoff_html"), ("download", "handoff_native"),
    ("download", "resume_handoff_same"),
    ("download", "resume_handoff_stacked"),
    ("download", "resume_handoff_native"),
])
def test_delayed_resume_after_loader_with_initial_mute(tmp_path, prompt_kind, mode):
    """Real media end, delayed dialog, real request and both production loops."""
    loader, main = silent_wav(0.4), silent_wav(2.2)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context()
        install_media_preferences(context)
        page = context.new_page()
        page.set_default_timeout(1500)
        # Browser startup under concurrent test load is unrelated to the
        # deliberately short player-transition polling deadlines below.
        page.set_default_navigation_timeout(10000)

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
        try:
            page.goto("https://fixture.test/lesson")
        except BaseException:
            browser.close()
            raise
        stop, logs = threading.Event(), []
        player = VideoPlayer(
            SimpleNamespace(current_page=lambda: page), stop, logs.append, lambda _s: None
        )
        downloader = ObservedRequestDownloader(stop, logs.append, lambda *_args: None)

        def trigger():
            page.set_content('''
                <video id="video" style="width:640px;height:360px"></video>
                <button class="vc-front-screen-play-btn">Play</button>
            ''')
            page.evaluate('''({mainUrl, kind, mode}) => {
                const video = document.querySelector('video');
                window.playClicks = 0;
                window.loaderEnded = false;
                window.resumed = false;
                window.handoffConfirmed = 0;
                window.resumeChoiceClicks = 0;
                window.actualResumeChoiceClicks = 0;
                window.stoppedAtSavedEnd = false;
                window.muteAtPlaying = [];
                video.addEventListener('playing', () => {
                    window.muteAtPlaying.push(video.muted);
                });
                const continuePlayback = (restart) => {
                    window.resumed = true;
                    window.restartSelected = restart;
                    window.resumeChoiceClicks += 1;
                    // Reproduce an already completed lecture: choosing Yes
                    // restores its ending and never generates a media request.
                    // No follows the player's normal beginning-from-zero path.
                    if (mode === 'download' && !restart) {
                        window.stoppedAtSavedEnd = true;
                        return;
                    }
                    setTimeout(() => {
                        video.src = mainUrl;
                        video.muted = false; // LMS restores its own saved volume.
                        video.play();
                    }, 1600); // Old loader remains ended after confirmation.
                };
                video.addEventListener('ended', () => {
                    if (window.loaderEnded) return;
                    window.loaderEnded = true;
                    setTimeout(() => {
                        const question = '이전에 시청했던 14:54부터 이어서 보시겠습니까?';
                        const handoff = '본 콘텐츠의 진도체크를 시작합니다. 실행중인 다른 콘텐츠의 진도체크는 중단됩니다.';
                        if (kind === 'resume_handoff_native') {
                            const restart = !confirm(question);
                            window.actualResumeChoiceClicks += 1;
                            setTimeout(() => {
                                if (confirm(handoff)) {
                                    window.handoffConfirmed += 1;
                                    continuePlayback(restart);
                                }
                            }, 500);
                        } else if (kind.startsWith('resume_handoff_')) {
                            const first = document.createElement('div');
                            first.id = 'resume-sequence-question';
                            const style = 'position:fixed;inset:50px;z-index:10;background:#333;color:white;padding:20px';
                            first.style = style;
                            first.innerHTML = '<p>' + question + '</p><span>예</span> <span>아니오</span>';
                            first.querySelectorAll('span').forEach((span, index) => {
                                span.onclick = () => {
                                    window.actualResumeChoiceClicks += 1;
                                    // The first question deliberately stays visible
                                    // while the next popup appears asynchronously.
                                    setTimeout(() => {
                                        const second = kind === 'resume_handoff_same'
                                            ? first : document.createElement('div');
                                        if (second !== first) {
                                            second.id = 'handoff-sequence-question';
                                            second.style = style + ';z-index:20';
                                            document.body.append(second);
                                        }
                                        second.innerHTML = '<p>' + handoff + '</p><span>확인</span> <span>취소</span>';
                                        second.querySelectorAll('span')[0].onclick = () => {
                                            window.handoffConfirmed += 1;
                                            first.remove();
                                            second.remove();
                                            continuePlayback(index === 1);
                                        };
                                        second.querySelectorAll('span')[1].onclick = () => window.wrongChoice = true;
                                    }, 500);
                                };
                            });
                            document.body.append(first);
                        } else if (kind === 'handoff_native') {
                            if (confirm(handoff)) {
                                window.handoffConfirmed += 1;
                                continuePlayback(!confirm(question));
                            }
                        } else if (kind === 'handoff_html') {
                            const dialog = document.createElement('div');
                            // No ARIA role/vendor class: locate by the exact
                            // screenshot message and scoped confirmation pair.
                            const showResume = () => {
                                dialog.innerHTML = '<p>' + question + '</p>' +
                                    '<button>예</button><button>아니오</button>';
                                dialog.querySelectorAll('button').forEach((button, index) => {
                                    button.onclick = () => {
                                        dialog.remove();
                                        continuePlayback(index === 1);
                                    };
                                });
                            };
                            dialog.innerHTML = '<p>' + handoff + '</p>' +
                                '<button>확인</button><button>취소</button>';
                            dialog.querySelector('button').onclick = () => {
                                window.handoffConfirmed += 1;
                                showResume(); // Reuse the SAME visible container.
                            };
                            document.body.append(dialog);
                        } else if (kind === 'native') {
                            continuePlayback(!confirm(question));
                        } else if (kind.startsWith('screenshot')) {
                            const dialog = document.createElement('div');
                            // Unknown player skin, plain clickable spans, and
                            // the exact timestamp question from the screenshot.
                            dialog.innerHTML = '<p>' + question + '</p>' +
                                '<span>예</span> <span>아니오</span>';
                            dialog.id = 'screenshot-question';
                            dialog.querySelectorAll('span').forEach((span, index) => {
                                span.onclick = () => {
                                    window.resumeClicks = (window.resumeClicks || 0) + 1;
                                    if (kind === 'screenshot_closing') {
                                        // The main source loads and even ends
                                        // behind a slow-closing confirmation.
                                        setTimeout(() => dialog.remove(), 6000);
                                    } else {
                                        dialog.remove();
                                    }
                                    continuePlayback(index === 1);
                                };
                            });
                            document.body.append(dialog);
                        } else {
                            const dialog = document.createElement('div');
                            dialog.className = 'resume-dialog';
                            dialog.setAttribute('role', 'dialog');
                            dialog.innerHTML = '<p>' + question + '</p>' +
                                '<button>이어보기</button><button>처음부터 보기</button>';
                            dialog.querySelectorAll('button').forEach((button, index) => {
                                button.onclick = () => {
                                    dialog.remove();
                                    continuePlayback(index === 1);
                                };
                            });
                            document.body.append(dialog);
                        }
                    }, 1250); // The prompt appears after the loader has ended.
                });
                document.querySelector('button').onclick = () => {
                    window.playClicks += 1;
                    video.src = '/loader.wav';
                    video.play();
                };
            }''', {"mainUrl": MAIN_URL, "kind": prompt_kind, "mode": mode})

        try:
            with ResumePromptHandler(
                page, logs.append, allow_progress_handoff=True,
                restart_from_beginning=(mode == "download"),
            ) as prompts, DownloadPlaybackPreparation(player, prompts, logs.append) as preparation:
                if mode == "download":
                    def download(observed, target):
                        assert observed.url == MAIN_URL
                        assert page.evaluate("window.resumed") is True
                        assert page.evaluate("window.restartSelected") is True
                        assert page.evaluate("window.stoppedAtSavedEnd") is False
                        assert page.locator('#screenshot-question').count() == 0
                        assert page.locator('video').evaluate('v => v.paused') is True
                        if prompt_kind.startswith('resume_handoff_'):
                            # No main media request may bypass the second choice.
                            assert page.evaluate('window.handoffConfirmed') == 1
                            assert page.evaluate('window.actualResumeChoiceClicks') == 1
                            assert page.locator('#resume-sequence-question, #handoff-sequence-question').count() == 0
                        return DownloadResult(target, 100, 100)

                    downloader.download = Mock(side_effect=download)
                    downloader.capture_and_download(
                        page, tmp_path / 'lecture.mp4', trigger,
                        lambda: preparation.start(timeout_seconds=10),
                        request_timeout_seconds=14, playback_cleanup=player.pause,
                        on_wait=preparation.handle_pending,
                    )
                    downloader.download.assert_called_once()
                else:
                    trigger()
                    player.start(timeout_seconds=3, on_wait=prompts.handle_pending)
                    # Keep the test bounded even if a regression strands a dialog.
                    deadline = time.monotonic() + 30

                    def handle():
                        # A 6-second slow-close fixture legitimately needs
                        # over 20 polls at 200ms. Bound time, not poll count.
                        assert time.monotonic() < deadline, 'Playback did not finish after resume'
                        return prompts.handle_pending()

                    end = player.wait_until_ended(on_wait=handle)
                    assert end.duration > 2, 'The loader must not count as lecture completion'

                assert page.evaluate("window.resumed") is True
                assert page.evaluate("window.restartSelected") is (mode == "download")
                assert page.evaluate("window.resumeChoiceClicks") == 1
                assert page.evaluate("window.playClicks") == 1
                if prompt_kind.startswith('screenshot'):
                    assert page.evaluate('window.resumeClicks') == 1
                    assert page.locator('#screenshot-question').count() == 0
                if prompt_kind.startswith(('handoff_', 'resume_handoff_')):
                    assert page.evaluate('window.handoffConfirmed') == 1
                    assert any('진도' in line and '중단' in line for line in logs)
                if prompt_kind.startswith('resume_handoff_'):
                    assert page.evaluate('window.actualResumeChoiceClicks') == 1
                    assert page.evaluate('!window.wrongChoice')
                mute_states = page.evaluate("window.muteAtPlaying")
                assert mute_states and all(mute_states)
                assert any('이어보기' in line for line in logs)
                assert 'token=' not in '\n'.join(logs)
        finally:
            browser.close()
