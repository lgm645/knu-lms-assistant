from __future__ import annotations

from unittest.mock import Mock

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.errors import PlaybackStartError
from knu_lms_assistant.resume_prompt import ResumePromptHandler


QUESTION = "이전에 시청했던 14:54부터 이어서 보시겠습니까?"
HANDOFF = (
    "본 콘텐츠의 진도체크를 시작합니다. "
    "실행중인 다른 콘텐츠의 진도체크는 중단됩니다."
)


@pytest.fixture(scope="module")
def chrome_browser():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome", headless=True, chromium_sandbox=True
        )
        yield browser
        browser.close()


@pytest.fixture
def page(chrome_browser):
    context = chrome_browser.new_context()
    context.route("**/*", lambda route: route.abort())
    page = context.new_page()
    page.set_default_timeout(1500)
    yield page
    context.close()


@pytest.mark.parametrize("no_label", ["아니오", "아니요", "No"])
@pytest.mark.parametrize("restart", [False, True])
def test_exact_completed_resume_in_nested_plain_controls(page, no_label, restart):
    page.set_content('<iframe srcdoc="<iframe></iframe>"></iframe>')
    child = page.frames[-1]
    child.set_content(f'''
        <span onclick="window.wrong=true">아니오</span>
        <div class="confirm-dialog-wrapper">
          <p>{QUESTION}</p>
          <div>
            <span onclick="window.choice='yes'; window.clicks=(window.clicks||0)+1">예</span>
            <span onclick="window.choice='no'; window.clicks=(window.clicks||0)+1">{no_label}</span>
          </div>
        </div>
    ''')
    logs = []
    with ResumePromptHandler(
        page, logs.append, restart_from_beginning=restart
    ) as prompts:
        assert prompts.handle_pending()
        # A slow-closing real player dialog remains pending without more clicks.
        assert prompts.handle_pending()
        assert prompts.handle_pending()
        assert child.evaluate("window.clicks") == 1
        assert child.evaluate("window.choice") == ("no" if restart else "yes")
        assert child.evaluate("!window.wrong")
        child.locator(".confirm-dialog-wrapper").evaluate("el => el.remove()")
        assert not prompts.handle_pending()
    assert any("처음" in line for line in logs) is restart


@pytest.mark.parametrize("label", ["처음부터 보기", "처음부터 재생"])
def test_download_prefers_explicit_restart_over_no_and_yes(page, label):
    page.set_content(f'''
        <div role="dialog">
          <p>{QUESTION}</p>
          <button onclick="window.wrong=true">아니오</button>
          <button onclick="window.wrong=true">예</button>
          <button onclick="window.restart=true; this.parentNode.remove()">{label}</button>
        </div>
    ''')
    with ResumePromptHandler(
        page, lambda _: None, restart_from_beginning=True
    ) as prompts:
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
    assert page.evaluate("window.restart === true && !window.wrong")


@pytest.mark.parametrize("label", ["취소", "Cancel"])
def test_download_never_treats_generic_cancel_as_restart_or_falls_back_to_yes(page, label):
    page.set_content(f'''
        <button onclick="window.wrong=true">아니오</button>
        <div role="dialog">
          <p>{QUESTION}</p>
          <button onclick="window.wrong=true">예</button>
          <button onclick="window.wrong=true">{label}</button>
        </div>
    ''')
    with ResumePromptHandler(
        page, lambda _: None, restart_from_beginning=True
    ) as prompts:
        assert not prompts.handle_pending()
    assert page.evaluate("!window.wrong")


def test_download_does_not_click_unknown_or_hidden_dialog_or_global_no(page):
    page.set_content(f'''
        <button onclick="window.wrong=true">아니오</button>
        <div role="dialog" hidden><p>{QUESTION}</p>
          <button onclick="window.wrong=true">아니오</button></div>
        <div role="dialog"><p>이전 시청 기록을 삭제한 뒤 이어서 재생하시겠습니까?</p>
          <button onclick="window.wrong=true">아니오</button></div>
        <p>{QUESTION}</p>
    ''')
    with ResumePromptHandler(
        page, lambda _: None, restart_from_beginning=True
    ) as prompts:
        assert not prompts.handle_pending()
    assert page.evaluate("!window.wrong")


def test_download_handoff_still_confirms_then_restarts_same_container(page):
    page.set_content('<div role="dialog" id="prompt"></div>')
    page.evaluate('''({question, handoff}) => {
        const dialog = document.querySelector('#prompt');
        dialog.innerHTML = '<p>' + handoff + '</p><button>확인</button><button>취소</button>';
        dialog.querySelector('button').onclick = () => {
            window.handoff = (window.handoff || 0) + 1;
            dialog.innerHTML = '<p>' + question + '</p><button>예</button><button>아니오</button>';
            dialog.querySelectorAll('button')[0].onclick = () => window.wrong = true;
            dialog.querySelectorAll('button')[1].onclick = () => {
                window.restart = (window.restart || 0) + 1;
                dialog.remove();
            };
        };
    }''', {"question": QUESTION, "handoff": HANDOFF})
    with ResumePromptHandler(
        page, lambda _: None, allow_progress_handoff=True, restart_from_beginning=True
    ) as prompts:
        assert prompts.handle_pending()
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
    assert page.evaluate("window.handoff === 1 && window.restart === 1 && !window.wrong")


def _resume_then_handoff(frame, layout, *, unknown=False):
    frame.set_content('<div id="first" class="confirm-dialog-wrapper"></div>')
    frame.evaluate('''({question, handoff, layout, unknown}) => {
        const first = document.querySelector('#first');
        const style = 'position:fixed;inset:50px;background:#333;color:white;z-index:10;padding:20px';
        first.style = style;
        first.innerHTML = '<p>' + question + '</p><span>예</span> <span>아니오</span>';
        const chosen = (restart) => {
            window.resumeClicks = (window.resumeClicks || 0) + 1;
            window.restartSelected = restart;
            const next = layout === 'same' ? first : document.createElement('div');
            if (next !== first) {
                next.id = 'second';
                next.style = style + ';z-index:20';
                document.body.append(next);
            }
            next.innerHTML = '<p>' + (unknown ? '이전 시청 기록을 삭제하시겠습니까?' : handoff) +
                '</p><span>확인</span> <span>취소</span>';
            next.querySelectorAll('span')[0].onclick = () => {
                window.handoffClicks = (window.handoffClicks || 0) + 1;
                if (unknown) window.wrong = true;
                document.querySelectorAll('#first, #second').forEach(node => node.remove());
            };
            next.querySelectorAll('span')[1].onclick = () => window.wrong = true;
        };
        first.querySelectorAll('span')[0].onclick = () => chosen(false);
        first.querySelectorAll('span')[1].onclick = () => chosen(true);
    }''', {"question": QUESTION, "handoff": HANDOFF, "layout": layout, "unknown": unknown})


@pytest.mark.parametrize("layout", ["same", "stacked"])
@pytest.mark.parametrize("nested", [False, True])
def test_download_restart_then_handoff_handles_both_once(page, layout, nested):
    if nested:
        page.set_content('<iframe style="width:700px;height:500px"></iframe>')
    frame = page.frames[-1]
    _resume_then_handoff(frame, layout)
    with ResumePromptHandler(
        page, lambda _: None, allow_progress_handoff=True, restart_from_beginning=True
    ) as prompts:
        assert prompts.handle_pending()
        assert frame.evaluate("window.resumeClicks") == 1
        assert frame.evaluate("window.restartSelected") is True
        assert prompts.handle_pending()
        assert frame.evaluate("window.handoffClicks") == 1
        assert not prompts.handle_pending()
        assert frame.evaluate("window.resumeClicks") == 1
        assert frame.evaluate("!window.wrong")


@pytest.mark.parametrize("layout", ["same", "stacked"])
def test_watch_resume_then_handoff_stays_manual(page, layout):
    _resume_then_handoff(page.main_frame, layout)
    with ResumePromptHandler(page, lambda _: None) as prompts:
        assert prompts.handle_pending()
        assert page.evaluate("window.restartSelected") is False
        with pytest.raises(PlaybackStartError, match="직접"):
            prompts.handle_pending()
        assert page.evaluate("window.resumeClicks === 1 && !window.handoffClicks && !window.wrong")


@pytest.mark.parametrize("layout", ["same", "stacked"])
def test_download_does_not_approve_unknown_followup_overlay(page, layout):
    _resume_then_handoff(page.main_frame, layout, unknown=True)
    with ResumePromptHandler(
        page, lambda _: None, allow_progress_handoff=True, restart_from_beginning=True
    ) as prompts:
        assert prompts.handle_pending()
        prompts.handle_pending()
        prompts.handle_pending()
    assert page.evaluate("window.resumeClicks === 1 && !window.handoffClicks && !window.wrong")


def test_stacked_handoff_does_not_reclick_old_resume_during_slow_close(page):
    _resume_then_handoff(page.main_frame, 'stacked')
    with ResumePromptHandler(
        page, lambda _: None, allow_progress_handoff=True, restart_from_beginning=True
    ) as prompts:
        assert prompts.handle_pending()
        page.locator('#second span').first.evaluate('''el => {
            el.onclick = () => {
                window.handoffClicks = (window.handoffClicks || 0) + 1;
                document.querySelector('#second').remove();
            };
        }''')
        assert prompts.handle_pending()
        assert prompts.handle_pending()
        assert prompts.handle_pending()
        assert page.evaluate('window.resumeClicks === 1 && window.handoffClicks === 1')
        page.locator('#first').evaluate('el => el.remove()')
        assert not prompts.handle_pending()


@pytest.mark.parametrize("restart", [False, True])
def test_real_native_resume_then_handoff_keeps_requested_choices(page, restart):
    with ResumePromptHandler(
        page, lambda _: None, allow_progress_handoff=True, restart_from_beginning=restart
    ) as prompts:
        result = page.evaluate('''({question, handoff}) => {
            const resume = confirm(question);
            const transferred = confirm(handoff);
            return {resume, transferred};
        }''', {"question": QUESTION, "handoff": HANDOFF})
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
    assert result == {"resume": not restart, "transferred": True}


@pytest.mark.parametrize("restart", [False, True])
def test_native_resume_uses_no_only_for_download(restart):
    dialog = Mock(type="confirm", message=QUESTION)
    prompts = ResumePromptHandler(Mock(), lambda _: None, restart_from_beginning=restart)
    prompts._on_dialog(dialog)
    if restart:
        dialog.dismiss.assert_called_once_with()
        dialog.accept.assert_not_called()
    else:
        dialog.accept.assert_called_once_with()
        dialog.dismiss.assert_not_called()
    assert not prompts.blocked_by_unknown_dialog


def test_native_download_handoff_is_yes_even_with_restart_policy():
    dialog = Mock(type="confirm", message=HANDOFF)
    prompts = ResumePromptHandler(
        Mock(), lambda _: None, restart_from_beginning=True, allow_progress_handoff=True
    )
    prompts._on_dialog(dialog)
    dialog.accept.assert_called_once_with()
    dialog.dismiss.assert_not_called()


def test_native_unknown_dialog_is_left_open_under_restart_policy():
    dialog = Mock(type="confirm", message="이전 시청 기록을 삭제하시겠습니까?")
    prompts = ResumePromptHandler(Mock(), lambda _: None, restart_from_beginning=True)
    prompts._on_dialog(dialog)
    dialog.accept.assert_not_called()
    dialog.dismiss.assert_not_called()
    assert prompts.blocked_by_unknown_dialog
    with pytest.raises(PlaybackStartError, match="직접"):
        prompts.handle_pending()
