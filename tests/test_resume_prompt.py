from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import Mock

import pytest
from playwright.sync_api import Page, sync_playwright

from knu_lms_assistant.errors import PlaybackStartError
from knu_lms_assistant.resume_prompt import ResumePromptHandler, is_resume_prompt


@pytest.mark.parametrize(
    "text",
    [
        "이전에 시청한 기록이 있습니다. 이어서 시청하시겠습니까?",
        "마지막 학습 위치부터 재생하시겠습니까?",
        "이전 시청 기록부터 이어서 보시겠습니까?",
        "이어서 재생하시겠습니까?",
        "이전 재생 기록이 있습니다. 이어보기 여부를 선택하세요.",
        "Would you like to resume playback?",
        "Do you want to continue watching from your last position?",
        "Would you like to resume where you left off?",
    ],
)
def test_recognizes_only_resume_questions(text: str) -> None:
    assert is_resume_prompt(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "확인하시겠습니까?",
        "마지막 학습 시간을 수정하시겠습니까?",
        "이전 시청 기록을 조회하시겠습니까?",
        "학습을 종료하시겠습니까?",
        "이어서 보기",
        "이전 시청 기록이 표시됩니다.",
        "다음 강의를 계속 시청 중입니다.",
        "이전 학습 기록을 삭제한 뒤 이어서 재생하시겠습니까?",
        "로그인 후 이전 시청 기록부터 이어서 보시겠습니까?",
        "출석 처리를 위해 이전 학습 기록으로 이어서 학습하시겠습니까?",
        "Continue?",
        "Confirm purchase to continue watching?",
        "Delete previous playback history and resume playback?",
        "Resume playback" + (" unrelated text" * 100),
    ],
)
def test_does_not_recognize_unrelated_confirmations(text: str) -> None:
    assert not is_resume_prompt(text)


@pytest.fixture(scope="module")
def chrome_browser():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome", headless=True, chromium_sandbox=True
        )
        yield browser
        browser.close()


@pytest.fixture
def page(chrome_browser) -> Iterator[Page]:
    context = chrome_browser.new_context()
    # Every fixture is offline, including accidental links.
    context.route("**/*", lambda route: route.abort())
    page = context.new_page()
    yield page
    context.close()


def test_html_resume_prefers_continue_over_generic_confirmation(page: Page) -> None:
    page.set_content(
        """
        <button onclick="window.wrong = true">확인</button>
        <div role="dialog">
          <p>이전에 시청한 기록이 있습니다. 이어서 시청하시겠습니까?</p>
          <button onclick="window.wrong = true">처음부터 보기</button>
          <button onclick="window.wrong = true">확인</button>
          <button onclick="window.resumed = true; this.parentNode.remove()">
            이어서 보기
          </button>
        </div>
        """
    )
    logs: list[str] = []
    with ResumePromptHandler(page, logs.append) as prompts:
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
    assert page.evaluate("window.resumed === true && !window.wrong")
    assert len(logs) == 1


def test_html_prompt_inside_nested_frame_uses_only_its_yes_button(page: Page) -> None:
    page.set_content('<iframe srcdoc="<iframe></iframe>"></iframe>')
    child = page.frames[-1]
    child.set_content(
        """
        <div class="ui-dialog">
          <div>마지막 시청 위치부터 재생하시겠습니까?</div>
          <button onclick="window.wrong = true">아니오</button>
          <input type="button" value="예"
            onclick="window.resumed = true; this.parentNode.remove()">
        </div>
        """
    )
    with ResumePromptHandler(page, lambda _message: None) as prompts:
        assert prompts.handle_pending()
    assert child.evaluate("window.resumed === true && !window.wrong")


def test_delayed_custom_player_prompt_is_detected_after_loader(page: Page) -> None:
    page.set_content('<div class="vc-front-screen" id="player">로딩 중...</div>')
    with ResumePromptHandler(page, lambda _message: None) as prompts:
        assert not prompts.handle_pending()
        page.evaluate(
            """() => setTimeout(() => {
              document.querySelector('#player').innerHTML = `
                <p>이전 학습 기록이 있습니다. 이어서 학습하시겠습니까?</p>
                <div class="vc-front-screen-confirm-btn"
                  onclick="window.resumed = true; this.parentNode.remove()">확인</div>`;
            }, 250)"""
        )
        page.wait_for_timeout(400)
        assert prompts.handle_pending()
    assert page.evaluate("window.resumed === true")


def test_does_not_click_hidden_or_unrelated_dialog_or_global_yes(page: Page) -> None:
    page.set_content(
        """
        <button onclick="window.wrong = true">확인</button>
        <div role="dialog" hidden>
          <p>이어서 재생하시겠습니까?</p>
          <button onclick="window.wrong = true">예</button>
        </div>
        <div role="dialog">
          <p>이전 시청 기록을 삭제한 뒤 이어서 재생하시겠습니까?</p>
          <button onclick="window.wrong = true">확인</button>
        </div>
        <p>이전 시청 기록부터 이어서 보시겠습니까?</p>
        <button onclick="window.wrong = true">예</button>
        """
    )
    with ResumePromptHandler(page, lambda _message: None) as prompts:
        assert not prompts.handle_pending()
    assert page.evaluate("!window.wrong")


def test_native_resume_confirm_is_accepted_once_before_main_load(page: Page) -> None:
    logs: list[str] = []
    with ResumePromptHandler(page, logs.append) as prompts:
        page.evaluate(
            """() => setTimeout(() => {
              window.resumed = confirm('이전에 시청한 기록이 있습니다. 이어서 시청하시겠습니까?');
              if (window.resumed) window.mainLoaded = true;
            }, 0)"""
        )
        page.wait_for_timeout(100)
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
        assert not prompts.blocked_by_unknown_dialog
    assert page.evaluate("window.resumed === true && window.mainLoaded === true")
    assert len(logs) == 1


def test_unknown_native_confirmation_is_left_for_user_without_dom_calls(page: Page) -> None:
    logs: list[str] = []
    captured_dialogs = []
    def collect(dialog):
        captured_dialogs.append(dialog)
    page.on("dialog", collect)
    try:
        with ResumePromptHandler(page, logs.append) as prompts:
            page.evaluate(
                "() => setTimeout(() => {window.confirmed = confirm('기록을 삭제하시겠습니까?');}, 0)"
            )
            page.wait_for_timeout(100)
            assert prompts.blocked_by_unknown_dialog
            with pytest.raises(PlaybackStartError, match="직접"):
                prompts.handle_pending()
            with pytest.raises(PlaybackStartError):
                prompts.handle_pending()
            assert len(logs) == 1
        # The exact same unresolved dialog can still be handled by the user.
        captured_dialogs[0].dismiss()
        assert page.evaluate("window.confirmed === false")
    finally:
        page.remove_listener("dialog", collect)


def test_attach_is_idempotent_and_close_removes_only_own_handler() -> None:
    page = Mock()
    prompts = ResumePromptHandler(page, lambda _message: None)
    assert prompts.attach() is prompts
    prompts.attach()
    callback = page.on.call_args.args[1]
    page.on.assert_called_once_with("dialog", callback)
    prompts.close()
    prompts.close()
    page.remove_listener.assert_called_once_with("dialog", callback)


@pytest.mark.parametrize('message', ['', '사이트에서 나가시겠습니까? 변경사항이 저장되지 않을 수 있습니다.'])
def test_beforeunload_is_accepted_only_with_explicit_navigation_scope(message):
    logs = []
    prompts = ResumePromptHandler(Mock(), logs.append)
    outside = Mock(type='beforeunload', message=message)
    # A new handler for the permitted operation, not an override of an already
    # blocked unknown dialog that should still be handled by the user.
    prompts._on_dialog(outside)
    outside.accept.assert_not_called()
    assert prompts.blocked_by_unknown_dialog
    prompts = ResumePromptHandler(Mock(), logs.append)
    permitted = Mock(type='beforeunload', message=message)
    with prompts.allow_page_leave():
        prompts._on_dialog(permitted)
    permitted.accept.assert_called_once()
    assert not prompts.blocked_by_unknown_dialog
    assert prompts.handled_prompt_count == 0
    later = Mock(type='beforeunload', message=message)
    prompts._on_dialog(later)
    later.accept.assert_not_called()
    assert prompts.blocked_by_unknown_dialog


def test_leave_scope_does_not_accept_regular_confirm_with_same_warning_text():
    prompts = ResumePromptHandler(Mock(), Mock())
    dialog = Mock(type='confirm', message='사이트에서 나가시겠습니까?')
    with prompts.allow_page_leave():
        prompts._on_dialog(dialog)
    dialog.accept.assert_not_called()
    assert prompts.blocked_by_unknown_dialog


def test_leave_permission_is_reset_after_navigation_failure():
    prompts = ResumePromptHandler(Mock(), Mock())
    with pytest.raises(RuntimeError), prompts.allow_page_leave():
        raise RuntimeError('navigation failed')
    dialog = Mock(type='beforeunload', message='')
    prompts._on_dialog(dialog)
    dialog.accept.assert_not_called()


def test_async_resume_confirmation_is_not_clicked_repeatedly(page: Page) -> None:
    page.set_content('''
        <div role="dialog">
          <p>이전에 시청한 위치에서 이어서 보시겠습니까?</p>
          <button onclick="window.clicks=(window.clicks||0)+1">이어보기</button>
        </div>
    ''')
    with ResumePromptHandler(page, lambda _message: None) as prompts:
        assert prompts.handle_pending()
        for _ in range(3):
            assert prompts.handle_pending()  # Still pending, not clicked twice.
        assert page.evaluate('window.clicks') == 1
        page.locator('[role="dialog"]').evaluate('el => el.remove()')
        assert not prompts.handle_pending()
