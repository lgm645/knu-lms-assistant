"""Connected reproduction: numbered/extra lessons, dialogs and job restart."""
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.downloader import DownloadResult
from knu_lms_assistant.lms_navigator import LmsNavigator
from knu_lms_assistant.media_preferences import install_media_preferences
from test_controller_playback_failure import _controller_without_worker
from test_playback_resume_integration import silent_wav


COURSE = "신호및시스템 | 006 분반"
ROOT = "https://fixture.test/courses/12001"


def document(url, *, missing_controls=False):
    path = urlsplit(url).path
    menu = f'<h1><a href="{ROOT}">{COURSE}</a></h1><a href="{ROOT}/room">강의실</a>'
    if path.endswith('/room'):
        rows = ''.join(
            f'<tr><td><a href="{ROOT}/modules/items/{i}">6-{"extra" if i == 4 else i} 신호 및 시스템</a></td>'
            f'<td>6주차 | {i}차시</td><td id="status{i}">미결 | 00:03</td></tr>' for i in (1, 2, 3, 4)
        )
        return menu + f'<table>{rows}</table>' + '''<script>
            for (let i=1; i<=4; i++) if (localStorage.getItem('attended'+i))
                document.querySelector('#status'+i).textContent='출석 완료 | 00:03';
        </script>'''
    if '/modules/items/' not in path:
        return menu
    number = int(path.rsplit('/', 1)[1])
    next_link = (f'<a id="fixture-next" href="{ROOT}/modules/items/{number+1}">다음</a>' if number < 4
                 else f'<a href="{ROOT}/room">학습 종료</a>')
    html = menu + f'''
        <h2>6-{"extra" if number == 4 else number} 신호 및 시스템</h2>
        <a id="fixture-return" href="{ROOT}/room">목록으로 이동</a>
        <video id="media" style="width:640px;height:360px"></video>
        <button id="play" class="vc-front-screen-play-btn">재생</button>
        <div id="progress"><span>학습 진행 상태:</span> <span id="value">0초(0%) 미완료 미결</span>
        <button id="check">학습 상태 확인</button></div>{next_link}
        <iframe hidden srcdoc="&lt;div aria-busy='true'&gt;이전 화면 로딩&lt;/div&gt;"></iframe>
    '''
    return html + '<script>' + f'const number={number}; const missingControls={str(missing_controls).lower()};' + '''
        const media=document.querySelector('#media');
        const play=document.querySelector('#play');
        let main=false;
        window.started=false;
        window.addEventListener('beforeunload', event => {
            if (window.started) {event.preventDefault(); event.returnValue='';}
        });
        window.playClicks=0;
        window.muteAtPlaying=[];
        media.addEventListener('playing', () => {
            window.started=true;
            window.muteAtPlaying.push(media.muted);
            localStorage.setItem('muted'+number, JSON.stringify(window.muteAtPlaying));
        });
        const beginMain = () => {
            main=true;
            media.src='/main'+number+'.mp4';
            play.onclick=() => {
                window.playClicks++;
                play.hidden=true;
                media.play();
            };
            if (number === 1) {play.hidden=true; media.play();}
        };
        play.onclick=() => {
            window.playClicks++;
            media.src='/loader.wav';
            media.play();
        };
        media.addEventListener('ended', () => {
            if (!main) {beginMain(); return;}
            document.querySelector('#value').textContent='3초(100%) 완료 미결';
            if (missingControls && number === 1 && !localStorage.getItem('endedOnce')) {
                localStorage.setItem('endedOnce','yes');
                for (const id of ['check', 'fixture-return', 'fixture-next']) document.getElementById(id).remove();
            }
            if (number === 3) {
                const cover=document.createElement('div');
                cover.id='slow-refresh-cover';
                cover.style='position:fixed;inset:0;background:transparent;z-index:100';
                document.body.append(cover);
                setTimeout(() => cover.remove(), 4000);
            }
        });
        document.querySelector('#check').onclick=() => {
            localStorage.setItem('checks'+number, String(Number(localStorage.getItem('checks'+number)||0)+1));
            setTimeout(() => {
                document.querySelector('#value').textContent='3초(100%) 완료 출석';
                localStorage.setItem('attended'+number,'yes');
            }, 100);
        };
        if (number === 2) setTimeout(() => {
            // The prompt happens DURING Next readiness, not after player.start.
            const accepted=confirm('이전에 시청했던 00:01부터 이어서 보시겠습니까?');
            localStorage.setItem('nativeAccepted', String(accepted));
            const handoff=accepted && confirm('본 콘텐츠의 진도체크를 시작합니다. 실행중인 다른 콘텐츠의 진도체크는 중단됩니다.');
            localStorage.setItem('handoffAccepted', String(handoff));
            if (handoff) play.click();
            else {play.hidden=true; media.src='/loader.wav';}
        }, 50);
    </script>'''


@pytest.fixture
def connected_site(request):
    with sync_playwright() as playwright:
        chrome=playwright.chromium.launch(channel='chrome', headless=True)
        context=chrome.new_context()
        install_media_preferences(context)
        loader, main = silent_wav(0.4), silent_wav(2.8)
        def serve(route):
            path=urlsplit(route.request.url).path
            if path == '/loader.wav' or path.startswith('/main'):
                route.fulfill(content_type='audio/wav', body=loader if path == '/loader.wav' else main)
            else:
                route.fulfill(content_type='text/html; charset=utf-8',
                              body=document(route.request.url, missing_controls=getattr(request, 'param', False)))
        context.route('**/*', serve)
        page=context.new_page()
        page.goto(ROOT)
        browser=SimpleNamespace(current_page=lambda: page)
        controller=_controller_without_worker()
        controller.config.navigation_timeout_seconds=8
        controller.config.media_request_timeout_seconds=8
        controller.config.slow_network_grace_seconds=0
        navigator=LmsNavigator(browser, controller._stop, readiness_timeout_seconds=8,
                               log=controller._log)
        yield page, browser, navigator, controller
        context.close()
        chrome.close()


def test_four_lessons_with_extra_resume_handoff_and_leave_reach_attendance(connected_site):
    page, browser, navigator, controller=connected_site
    controller._watch_course(navigator, browser, COURSE)
    assert page.url == ROOT+'/room'
    assert page.evaluate("localStorage.getItem('nativeAccepted')") == 'true'
    assert page.evaluate("localStorage.getItem('handoffAccepted')") == 'true'
    assert page.evaluate("[1,2,3,4].map(i => localStorage.getItem('attended'+i))") == ['yes']*4
    assert page.evaluate("[1,2,3,4].map(i => localStorage.getItem('checks'+i))") == ['1']*4
    assert page.evaluate("[1,2,3,4].every(i => JSON.parse(localStorage.getItem('muted'+i)).every(Boolean))")
    messages=[event.message for event in list(controller.events.queue)]
    assert any('출석 확인 4개, 최종 보류 0개' in line for line in messages)
    assert sum('사이트 이탈 경고' in line for line in messages) == 4
    assert not any('전달 여부가 불확실' in line for line in messages)


@pytest.mark.parametrize('connected_site', [True], indirect=True)
def test_missing_attendance_and_list_controls_do_not_hold_the_following_lessons(connected_site):
    page, browser, navigator, controller = connected_site
    controller.config.navigation_timeout_seconds = 5
    controller._watch_course(navigator, browser, COURSE)
    events = [event.message for event in controller.events.queue]
    assert page.evaluate("[1,2,3,4].map(i => localStorage.getItem('attended'+i))") == ['yes'] * 4
    assert any('6-1' in line and '보류로 기록' in line for line in events)
    assert any('6-2' in line and '확인해 둔 주소' in line for line in events)
    assert not any('6-2' in line and '보류' in line for line in events)
    assert any('출석 확인 4개, 최종 보류 0개' in line for line in events)


def test_download_restart_from_ended_lesson_reads_list_not_dashboard(connected_site, monkeypatch, tmp_path):
    page, browser, navigator, controller=connected_site
    page.goto(ROOT+'/modules/items/3')
    page.evaluate("document.querySelector('#value').textContent='3초(100%) 완료 출석'")
    # The sidebar is visible but not actionable, as during a delayed rerender.
    page.evaluate("""() => {
        const sidebar=document.querySelector('a[href$="/room"]');
        sidebar.onclick=event => event.preventDefault();
    }""")
    captures=[]
    class SkipExisting:
        def __init__(self, *_args): pass
        def capture_and_download(self, _page, target, _trigger, _nudge, **_kwargs):
            assert page.url == ROOT+'/room'
            captures.append(target.name)
            return DownloadResult(target, 100, 100, skipped=True)
    monkeypatch.setattr('knu_lms_assistant.controller.ObservedRequestDownloader', SkipExisting)
    controller._download_course(navigator, browser, COURSE, tmp_path)
    assert len(captures) == 4
