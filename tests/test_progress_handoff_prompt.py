from __future__ import annotations

from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, sync_playwright

from knu_lms_assistant.errors import PlaybackStartError
from knu_lms_assistant.resume_prompt import (
    ResumePromptHandler, is_progress_handoff_prompt,
)


NOTICE = (
    "본 콘텐츠의 진도체크를 시작합니다. "
    "실행중인 다른 콘텐츠의 진도체크는 중단됩니다."
)


@pytest.mark.parametrize("text", [
    NOTICE,
    "본 컨텐츠의 진도 체크를 시작합니다! 실행 중인 다른 컨텐츠의 진도 체크는 중단됩니다!",
    "본 콘텐츠의 진도체크를 시작합니다\n실행중인 다른 콘텐츠의 진도체크는 중단됩니다",
    "『본 콘텐츠의 진도체크를 시작합니다。실행중인 다른 콘텐츠의 진도체크는 중단됩니다。』",
    " ".join(NOTICE),
])
def test_recognizes_exact_progress_handoff_only(text: str) -> None:
    assert is_progress_handoff_prompt(text)


@pytest.mark.parametrize("text", [
    "", "확인", "다른 콘텐츠의 진도체크는 중단됩니다.",
    "본 콘텐츠의 진도체크를 시작합니다.",
    NOTICE + " 모든 출석 기록을 삭제합니다.",
    "경고 " + NOTICE,
    NOTICE.replace("중단됩니다", "중단되지 않습니다"),
    NOTICE.replace("시작합니다", "초기화합니다"),
    NOTICE.replace("다른", "모든"),
    NOTICE.replace("진도체크", "출석인정"),
    NOTICE + " 확인 취소",
    "이전 기록에서 이어서 재생하시겠습니까?",
])
def test_rejects_different_or_expanded_progress_handoff(text: str) -> None:
    assert not is_progress_handoff_prompt(text)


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
    context.route("**/*", lambda route: route.abort())
    page = context.new_page()
    yield page
    context.close()


def dialog_html(*, attributes: str = 'role="dialog"', suffix: str = "") -> str:
    return f'''<div {attributes}>
      <p>본 콘텐츠의 진도체크를 시작합니다.</p>
      <p>실행중인 다른 콘텐츠의 진도체크는 중단됩니다.</p>{suffix}
      <button onclick="window.confirmed=(window.confirmed||0)+1; this.parentNode.remove()">확인</button>
      <button onclick="window.wrong=true">취소</button>
    </div>'''


def test_download_confirms_exact_scoped_html_notice(page: Page) -> None:
    page.set_content('<button onclick="window.wrong=true">확인</button>' + dialog_html())
    logs: list[str] = []
    with ResumePromptHandler(page, logs.append, allow_progress_handoff=True) as prompts:
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
    assert page.evaluate("window.confirmed === 1 && !window.wrong")
    assert len(logs) == 1
    assert "다른 콘텐츠의 진도 체크는 중단" in logs[0]


def test_custom_dialog_without_aria_or_known_classes_in_nested_frame(page: Page) -> None:
    page.set_content('<iframe srcdoc="<iframe></iframe>"></iframe>')
    frame = page.frames[-1]
    frame.set_content(dialog_html(attributes='id="random-message-panel"'))
    with ResumePromptHandler(page, lambda _text: None, allow_progress_handoff=True) as prompts:
        assert prompts.handle_pending()
    assert frame.evaluate("window.confirmed === 1 && !window.wrong")


def test_default_handler_requires_opt_in_and_does_not_confirm(page: Page) -> None:
    page.set_content(dialog_html(attributes='id="random-message-panel"'))
    with ResumePromptHandler(page, lambda _text: None) as prompts:
        with pytest.raises(PlaybackStartError, match="허용되지.*자동 확인하지"):
            prompts.handle_pending()
    assert page.evaluate("!window.confirmed && !window.wrong")
    assert page.get_by_role("button", name="확인", exact=True).is_visible()


@pytest.mark.parametrize("contents", [
    dialog_html(suffix='<p>모든 학습 기록을 삭제합니다.</p>'),
    dialog_html(suffix='<p>이전 시청 기록에서 이어서 재생하시겠습니까?</p>'),
    dialog_html().replace("중단됩니다", "중단되지 않습니다"),
    dialog_html().replace("시작합니다", "초기화합니다"),
    dialog_html(attributes='role="dialog" hidden'),
    f'<p>{NOTICE}</p><button onclick="window.wrong=true">확인</button>',
    '<main>' + dialog_html(attributes='id="message"').replace(
        '<button onclick="window.confirmed=(window.confirmed||0)+1; this.parentNode.remove()">확인</button>',
        '',
    ) + '<button onclick="window.wrong=true">확인</button></main>',
    dialog_html().replace('>확인</button>', '>예</button>'),
])
def test_does_not_accept_other_message_or_unscoped_controls(page: Page, contents: str) -> None:
    page.set_content(contents)
    with ResumePromptHandler(page, lambda _text: None, allow_progress_handoff=True) as prompts:
        assert not prompts.handle_pending()
    assert page.evaluate("!window.confirmed && !window.wrong")


def test_progress_confirmation_is_not_repeated_while_same_dialog_stays_open(page: Page) -> None:
    page.set_content(dialog_html().replace('; this.parentNode.remove()', ''))
    with ResumePromptHandler(page, lambda _text: None, allow_progress_handoff=True) as prompts:
        assert prompts.handle_pending()
        for _ in range(3):
            assert prompts.handle_pending()  # Still pending, not clicked twice.
        assert page.evaluate("window.confirmed") == 1


def test_same_container_can_change_from_handoff_to_resume_prompt(page: Page) -> None:
    page.set_content(dialog_html(attributes='id="panel"').replace(
        '; this.parentNode.remove()',
        "; this.parentNode.querySelectorAll('p')[0].textContent='이전 시청 기록에서 이어서 보시겠습니까?'; this.parentNode.querySelectorAll('p')[1].remove(); this.onclick=() => {window.resumed=true; this.parentNode.remove()}",
    ))
    with ResumePromptHandler(page, lambda _text: None, allow_progress_handoff=True) as prompts:
        assert prompts.handle_pending()
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
    assert page.evaluate("window.confirmed === 1 && window.resumed && !window.wrong")


def test_download_accepts_native_progress_confirmation(page: Page) -> None:
    logs: list[str] = []
    with ResumePromptHandler(page, logs.append, allow_progress_handoff=True) as prompts:
        page.evaluate("text => setTimeout(() => {window.confirmed=confirm(text)}, 0)", NOTICE)
        page.wait_for_timeout(100)
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
        assert not prompts.blocked_by_unknown_dialog
    assert page.evaluate("window.confirmed === true")
    assert len(logs) == 1


def test_default_handler_leaves_native_progress_confirmation_for_user(page: Page) -> None:
    dialogs = []
    page.on("dialog", lambda dialog: dialogs.append(dialog))
    with ResumePromptHandler(page, lambda _text: None) as prompts:
        page.evaluate("text => setTimeout(() => {window.confirmed=confirm(text)}, 0)", NOTICE)
        page.wait_for_timeout(100)
        assert prompts.blocked_by_unknown_dialog
        with pytest.raises(PlaybackStartError, match="진도 체크 전환이 허용되지"):
            prompts.handle_pending()
    dialogs[0].dismiss()
    assert page.evaluate("window.confirmed === false")


def test_changed_native_notice_is_not_accepted_even_in_download(page: Page) -> None:
    dialogs = []
    page.on("dialog", lambda dialog: dialogs.append(dialog))
    with ResumePromptHandler(page, lambda _text: None, allow_progress_handoff=True) as prompts:
        page.evaluate("text => setTimeout(() => {window.confirmed=confirm(text)}, 0)", NOTICE + "기록을 삭제합니다.")
        page.wait_for_timeout(100)
        assert prompts.blocked_by_unknown_dialog
        with pytest.raises(PlaybackStartError, match="직접"):
            prompts.handle_pending()
    dialogs[0].dismiss()
    assert page.evaluate("window.confirmed === false")
