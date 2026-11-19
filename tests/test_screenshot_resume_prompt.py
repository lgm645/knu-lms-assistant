from __future__ import annotations

import pytest
from playwright.sync_api import sync_playwright

from knu_lms_assistant.resume_prompt import ResumePromptHandler, is_resume_prompt


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome", headless=True, chromium_sandbox=True
        )
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    context = browser.new_context()
    context.route("**/*", lambda route: route.abort())
    page = context.new_page()
    yield page
    context.close()


@pytest.mark.parametrize("timestamp", ["00:51", "31:43"])
@pytest.mark.parametrize("negative", ["아니오", "아니요"])
@pytest.mark.parametrize("choice_tag", ["div", "span", "td"])
def test_exact_timestamp_question_with_plain_choices_in_nested_frame(
    page, timestamp, negative, choice_tag
):
    question = f"이전에 시청했던 {timestamp}부터 이어서 보시겠습니까?"
    assert is_resume_prompt(question)
    # Unrelated global Yes must never win over the choices inside the iframe.
    page.set_content('<button onclick="window.wrong=true">예</button><iframe></iframe>')
    frame = page.frames[-1]
    frame.set_content('<iframe></iframe>')
    frame = page.frames[-1]
    choices = (
        f'<{choice_tag} onclick="window.confirmed=(window.confirmed||0)+1; '
        f'document.getElementById(\'panel\').remove()">예</{choice_tag}>'
        f'<{choice_tag} onclick="window.wrong=true">{negative}</{choice_tag}>'
    )
    if choice_tag == "td":
        choices = f'<table><tbody><tr>{choices}</tr></tbody></table>'
    frame.set_content(f'<div id="panel"><p>{question}</p>{choices}</div>')
    with ResumePromptHandler(page, lambda _text: None) as prompts:
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
    assert frame.evaluate('window.confirmed === 1 && !window.wrong')
    assert page.evaluate('!window.wrong')


@pytest.mark.parametrize("contents", [
    '<div hidden><p>이전에 시청했던 00:51부터 이어서 보시겠습니까?</p>'
    '<span onclick="window.wrong=true">예</span><span>아니오</span></div>',
    '<main><p>이전에 시청했던 00:51부터 이어서 보시겠습니까?</p></main>'
    '<span onclick="window.wrong=true">예</span><span>아니오</span>',
    '<div><p>이전에 시청했던 00:51부터 이어서 보시겠습니까?</p>'
    '<span onclick="window.wrong=true">예</span><span>아니오</span>'
    '<button>추가 동작</button></div>',
    '<div><p>이전 시청 기록을 삭제한 뒤 이어서 보시겠습니까?</p>'
    '<span onclick="window.wrong=true">예</span><span>아니오</span></div>',
])
def test_text_choices_stay_scoped_to_unambiguous_visible_resume_popup(page, contents):
    page.set_content(contents)
    with ResumePromptHandler(page, lambda _text: None) as prompts:
        assert not prompts.handle_pending()
    assert page.evaluate('!window.wrong')


def test_deeply_nested_message_and_diagnostic_excludes_unrecognized_labels(page):
    question = '이전에 시청했던 00:51부터 이어서 보시겠습니까?'
    nested = '<div>' * 7 + question + '</div>' * 7
    page.set_content(
        f'<section id="panel">{nested}<span onclick="window.confirmed=true; '
        'document.getElementById(\'panel\').remove()">예</span><span>아니오</span></section>'
    )
    logs = []
    with ResumePromptHandler(page, logs.append) as prompts:
        assert prompts.handle_pending()
    assert page.evaluate('window.confirmed === true')
    assert question not in '\n'.join(logs)


def test_same_plain_choices_can_switch_from_progress_notice_to_resume(page):
    page.set_content('''<section id="panel">
      <p>본 콘텐츠의 진도체크를 시작합니다. 실행중인 다른 콘텐츠의 진도체크는 중단됩니다.</p>
      <span id="yes">확인</span> <span id="no">취소</span></section>''')
    page.evaluate('''() => {
        document.querySelector('#yes').onclick = () => {
            window.handoff = true;
            document.querySelector('p').textContent =
                '이전에 시청했던 31:43부터 이어서 보시겠습니까?';
            document.querySelector('#yes').textContent = '예';
            document.querySelector('#no').textContent = '아니오';
            document.querySelector('#yes').onclick = () => {
                window.resumed = true;
                document.querySelector('#panel').remove();
            };
        };
    }''')
    with ResumePromptHandler(page, lambda _text: None, allow_progress_handoff=True) as prompts:
        assert prompts.handle_pending()
        assert prompts.handle_pending()
        assert not prompts.handle_pending()
    assert page.evaluate('window.handoff && window.resumed')
