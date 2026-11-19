"""Real Chrome leave warnings after saving consecutive lecture downloads."""
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import Mock

from playwright.sync_api import sync_playwright

from knu_lms_assistant.downloader import DownloadResult
from knu_lms_assistant.lms_navigator import LmsNavigator
from knu_lms_assistant.media_preferences import install_media_preferences
from knu_lms_assistant.observed_downloader import ObservedRequestDownloader
from test_controller_playback_failure import _controller_without_worker
from test_playback_resume_integration import silent_wav


COURSE = '신호및시스템 | 006 분반'
ROOT = 'https://fixture.test/courses/12001'


def html(url):
    path = urlsplit(url).path
    menu = f'<h1><a href="{ROOT}">{COURSE}</a></h1><a href="{ROOT}/room">강의실</a>'
    if path.endswith('/room'):
        return menu + '<table>' + ''.join(
            f'<tr><td><a href="{ROOT}/modules/items/{n}">6-{n} 신호 및 시스템</a></td>'
            '<td>출석 완료 | 00:03</td></tr>' for n in (1, 2)
        ) + '</table>'
    if '/modules/items/' not in path:
        return menu
    number = int(path.rsplit('/', 1)[1])
    return menu + f'''
        <h2>6-{number} 신호 및 시스템</h2>
        <a href="{ROOT}/room">목록으로 이동</a>
        <video style="width:640px;height:360px" preload="none" src="/main{number}.mp4"></video>
        <button class="vc-front-screen-play-btn" onclick="document.querySelector('video').play()">재생</button>
        <script>
            window.mediaStarted=false;
            document.querySelector('video').addEventListener('playing', () => window.mediaStarted=true);
            window.addEventListener('beforeunload', event => {{
                if (window.mediaStarted) {{event.preventDefault(); event.returnValue='';}}
            }});
        </script>
    '''


def test_verified_downloads_continue_after_native_leave_warning(monkeypatch, tmp_path):
    controller = _controller_without_worker()
    controller.config.navigation_timeout_seconds = 6
    controller.config.media_request_timeout_seconds = 6
    controller.config.slow_network_grace_seconds = 0
    saved, dialog_types = [], []
    with sync_playwright() as playwright:
        chrome = playwright.chromium.launch(channel='chrome', headless=True)
        context = chrome.new_context()
        install_media_preferences(context)
        main = silent_wav(2.8)
        def serve(route):
            if urlsplit(route.request.url).path.startswith('/main'):
                route.fulfill(content_type='audio/wav', body=main)
            else:
                route.fulfill(content_type='text/html; charset=utf-8', body=html(route.request.url))
        context.route('**/*', serve)
        page = context.new_page()
        page.on('dialog', lambda dialog: dialog_types.append(dialog.type))
        page.goto(ROOT)
        browser = SimpleNamespace(current_page=lambda: page)
        navigator = LmsNavigator(browser, controller._stop, readiness_timeout_seconds=6,
                                 log=controller._log)
        def factory(*args):
            downloader = ObservedRequestDownloader(*args)
            def saved_file(observed, target):
                # Only the transfer is simulated. Navigation, play, request
                # capture, currentSrc matching, pause and leave dialog are real.
                assert page.locator('video').evaluate('v => v.paused')
                assert '/main' in observed.url
                saved.append(target.name)
                return DownloadResult(target, 100, 100)
            downloader.download = Mock(side_effect=saved_file)
            return downloader
        monkeypatch.setattr('knu_lms_assistant.controller.ObservedRequestDownloader', factory)
        try:
            controller._download_course(navigator, browser, COURSE, tmp_path)
            assert len(saved) == 2
            assert dialog_types == ['beforeunload', 'beforeunload']
            assert page.url == ROOT + '/room'
            messages = [event.message for event in list(controller.events.queue)]
            assert any('새 파일 2개' in message and '보류 0개' in message for message in messages)
            assert not any('이어보기 질문이 아닌' in message for message in messages)
        finally:
            context.close()
            chrome.close()
