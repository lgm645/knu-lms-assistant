from __future__ import annotations

import io
import wave

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.media_preferences import (
    ensure_media_preferences,
    install_media_preferences,
)


@pytest.fixture(scope="module")
def chrome():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome", headless=True, chromium_sandbox=True
        )
        yield browser
        browser.close()


@pytest.fixture
def page(chrome):
    context = chrome.new_context()
    page = context.new_page()
    yield page
    context.close()


def test_first_native_play_is_muted_before_call_and_never_started_by_helper(page):
    page.evaluate("""() => {
        window.playCalls = [];
        HTMLMediaElement.prototype.play = function() {
            window.playCalls.push(this.muted);
            return Promise.resolve('site-started');
        };
    }""")
    ensure_media_preferences(page)
    page.set_content('<video id="lecture"></video>')
    assert page.evaluate('window.playCalls') == []
    assert page.locator('video').evaluate('(video) => video.muted') is True
    result = page.locator('video').evaluate("""async video => {
        video.muted = false; // The site's saved preference must not cause a burst.
        return await video.play();
    }""")
    assert result == 'site-started'
    assert page.evaluate('window.playCalls') == [True]


def test_manual_unmute_survives_repeated_play_and_helper_calls(page):
    page.evaluate("""() => {
        window.playCalls = [];
        HTMLMediaElement.prototype.play = function() {
            window.playCalls.push(this.muted);
            return Promise.resolve();
        };
    }""")
    ensure_media_preferences(page)
    page.set_content('<video id="lecture"></video>')
    page.locator('video').evaluate('(video) => video.play()')
    page.locator('video').evaluate('(video) => { video.muted = false; }')
    ensure_media_preferences(page)
    page.locator('video').evaluate('(video) => video.play()')
    assert page.evaluate('window.playCalls') == [True, False]
    assert page.locator('video').evaluate('(video) => video.muted') is False


def test_dynamic_main_media_and_detached_media_are_muted(page):
    page.evaluate("""() => {
        window.playCalls = [];
        HTMLMediaElement.prototype.play = function() {
            window.playCalls.push(this.muted);
            return Promise.resolve();
        };
    }""")
    ensure_media_preferences(page)
    page.set_content('<video id="intro"></video>')
    page.locator('video').evaluate('(video) => video.play()')
    page.evaluate("""async () => {
        const main = document.createElement('video');
        main.id = 'main';
        document.body.replaceChildren(main);
        // Playback can start immediately, before a MutationObserver callback.
        await main.play();
        const detached = new Audio();
        await detached.play();
    }""")
    assert page.evaluate('window.playCalls') == [True, True, True]
    assert page.locator('#main').evaluate('(video) => video.defaultMuted') is True


def test_reused_element_main_source_starts_muted_then_preserves_unmute(page):
    page.route('**/*', lambda route: route.abort())
    page.evaluate('''() => {
        window.playCalls = [];
        HTMLMediaElement.prototype.play = function() {
            window.playCalls.push(this.muted);
            return Promise.resolve();
        };
    }''')
    ensure_media_preferences(page)
    page.set_content('<video id="lecture"></video>')
    page.locator('video').evaluate('''async video => {
        video.src = 'https://fixture.test/loader.mp4';
        await video.play();
        video.muted = false;
        await video.play();
        video.src = 'https://fixture.test/ssmovie.mp4';
        video.muted = false;
        await video.play();
        video.muted = false;
        await video.play();
    }''')
    assert page.evaluate('window.playCalls') == [True, False, True, False]
    ensure_media_preferences(page)
    assert page.locator('video').evaluate('v => v.muted') is False


def test_init_script_applies_to_new_page_and_cross_origin_iframe(chrome):
    context = chrome.new_context()
    try:
        install_media_preferences(context)
        context.route('**/*', lambda route: route.fulfill(
            status=200, content_type='text/html',
            body='<video id="lecture"></video>',
        ))
        page = context.new_page()
        page.goto('https://fixture.test/lesson')
        assert page.locator('video').evaluate('(video) => video.muted') is True
        page.evaluate("""() => {
            const frame = document.createElement('iframe');
            frame.src = 'https://media.test/player';
            document.body.append(frame);
        }""")
        frame = page.frame_locator('iframe')
        frame.locator('video').wait_for()
        assert frame.locator('video').evaluate('(video) => video.muted') is True
    finally:
        context.close()


def test_native_video_is_muted_at_start_and_user_can_unmute_without_reset(chrome):
    payload = io.BytesIO()
    with wave.open(payload, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b'\x00\x00' * 8000 * 3)
    context = chrome.new_context()
    try:
        install_media_preferences(context)
        def serve(route):
            if route.request.url.endswith('/lecture.wav'):
                route.fulfill(status=200, content_type='audio/wav', body=payload.getvalue())
            else:
                route.fulfill(status=200, content_type='text/html', body='''
                    <video id="lecture" src="/lecture.wav"></video>
                    <button onclick="lecture.muted=false; lecture.play()">Play</button>
                    <script>
                    window.initialPlayingMuted = null;
                    lecture.addEventListener('playing', () => {
                        if (window.initialPlayingMuted === null)
                            window.initialPlayingMuted = lecture.muted;
                    });
                    </script>
                ''')
        context.route('**/*', serve)
        page = context.new_page()
        page.goto('https://fixture.test/lesson')
        page.get_by_role('button', name='Play').click()
        page.wait_for_function('window.initialPlayingMuted !== null')
        assert page.evaluate('window.initialPlayingMuted') is True
        page.locator('video').evaluate('(video) => { video.pause(); video.muted = false; }')
        ensure_media_preferences(page)
        page.locator('video').evaluate('(video) => video.play()')
        assert page.locator('video').evaluate('(video) => video.muted') is False
    finally:
        context.close()
