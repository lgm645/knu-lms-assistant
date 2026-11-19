from __future__ import annotations

import re
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator

from playwright.sync_api import Dialog, ElementHandle, Frame, Locator, Page

from .errors import PlaybackStartError


# A resume question must be recognized before a generic Yes/OK is safe to click.
# In particular, do not turn this into a catch-all JavaScript dialog accepter.
_UNRELATED_ACTION = re.compile(
    r"삭제|초기화|결제|구매|제출|수강신청|비밀번호|로그인|로그아웃|"
    r"출석(?:인정|처리)|기록되지|인정되지|진도\s*체크|"
    r"\b(?:delete|remove|purchase|payment|checkout|submit|password|sign\s*in|log\s*in)\b",
    re.IGNORECASE,
)
_PRIOR_PLAYBACK = re.compile(
    r"(?:이전|마지막|최근|지난|종전|기존|저장된|시청한|학습한)"
    r".{0,35}(?:시청|학습|재생|위치|지점|시간|기록|내역|이력)|"
    r"(?:시청|학습|재생).{0,15}(?:기록|내역|이력|중단한위치)|"
    r"(?:previous|last|saved).{0,35}(?:position|time|point|session|playback)|"
    r"where\s*you\s*left\s*off",
    re.IGNORECASE,
)
_KOREAN_CONTINUE = re.compile(
    r"(?:이어(?:서)?|계속(?:해서)?)(?:보기|보시|보겠|보실|보려|재생|시청|학습)"
)
_KOREAN_QUESTION = re.compile(
    r"\?|겠습니까|시겠|할까요|하실|보실|하시겠|선택하|원하|여부|할수있"
)
_ENGLISH_CONTINUE = re.compile(
    r"\bresume(?:\s+(?:the|your))?\s+(?:playback|playing|watching|video|lecture)|"
    r"\bcontinue(?:\s+(?:the|your))?\s+(?:watching|playing|playback|video|lecture)|"
    r"\bresume\b.{0,40}(?:last|previous|saved|left\s+off)",
    re.IGNORECASE,
)

_DIALOG_SELECTOR = ", ".join(
    (
        '[role="dialog"]',
        '[role="alertdialog"]',
        "dialog[open]",
        ".modal",
        ".ui-dialog",
        ".swal2-popup",
        ".sweet-alert",
        '.vc-dialog, [class*="vc-dialog-"], [class*="vc-dialog_"]',
        '.vc-modal, [class*="vc-modal-"]',
        '.vc-popup, [class*="vc-popup-"]',
        '.vc-alert, [class*="vc-alert-"]',
        '.vc-confirm, [class*="vc-confirm-"]',
        ".vc-messagebox, .vc-message-box",
        ".player-dialog, .player-modal, .player-popup",
        ".resume-dialog, .resume-popup",
        # The LMS player sometimes renders its prompt directly in its overlay.
        ".vc-front-screen, .vc-front-mixed, .vc-front-multi",
    )
)
_CONTROL_SELECTOR = ", ".join(
    (
        "button", '[role="button"]', 'input[type="button"]',
        'input[type="submit"]', "a", ".btn", ".vc-btn", ".vc-button",
        '[class*="-btn"]', '[class*="_btn"]', '[class*="-button"]',
    )
)
_RESUME_LABELS = {
    "이어보기", "이어서보기", "이어서재생", "이어서재생하기", "이어재생",
    "이어서시청", "이어서시청하기", "이어서학습", "이어서학습하기",
    "계속보기", "계속재생", "계속시청", "계속학습",
    "resume", "resumeplayback", "resumewatching", "resumevideo",
    "continue", "continuewatching", "continueplayback", "continueplaying",
}
_AFFIRMATIVE_LABELS = {"예", "네", "확인", "yes", "ok", "okay"}
_NO_LABELS = {"아니오", "아니요", "no"}
_START_LABELS = {
    "처음부터", "처음부터보기", "처음부터재생", "처음부터재생하기",
    "처음부터시청", "처음부터시청하기", "startover", "startfrombeginning",
    "playfrombeginning",
}
_NEGATIVE_LABELS = {"취소", "cancel"} | _NO_LABELS | _START_LABELS
_CHOICE_LABELS = _RESUME_LABELS | _AFFIRMATIVE_LABELS | _NEGATIVE_LABELS
_CHOICE_TEXT = re.compile(
    r"^\s*(?:" + "|".join(
        r"\s*".join(map(re.escape, label)) for label in sorted(_CHOICE_LABELS)
    ) + r")\s*$", re.IGNORECASE,
)
_PROGRESS_HANDOFF_TEXT = (
    "본 콘텐츠의 진도체크를 시작합니다. "
    "실행중인 다른 콘텐츠의 진도체크는 중단됩니다."
)
_PROGRESS_HANDOFF_MANUAL = (
    "다른 콘텐츠의 진도 체크를 중단하는 확인창이 열렸습니다. "
    "진도 체크 전환이 허용되지 않은 작업에서는 자동 확인하지 않습니다. "
    "Chrome에서 내용을 직접 확인한 뒤 현재 작업을 다시 시작해 주세요."
)
_PROGRESS_HANDOFF_LOG = (
    "현재 자동 작업을 우선해 콘텐츠의 진도 체크 시작을 확인합니다. "
    "다른 콘텐츠의 진도 체크는 중단될 수 있습니다."
)


def _normalize_prompt(text: str) -> str:
    return "".join(
        char for char in text
        if not char.isspace() and not unicodedata.category(char).startswith("P")
    ).replace("컨텐츠", "콘텐츠")


def is_progress_handoff_prompt(text: str) -> bool:
    """Match only the LMS's exact progress-session handoff notice."""
    return len(text) <= 1000 and _normalize_prompt(text) == _normalize_prompt(
        _PROGRESS_HANDOFF_TEXT
    )


def is_resume_prompt(text: str) -> bool:
    """Recognize a request to resume media, not arbitrary confirmation text."""
    text = " ".join(text.split())
    if not text or len(text) > 1000:
        return False
    compact = re.sub(r"\s+", "", text)
    if _UNRELATED_ACTION.search(text) or _UNRELATED_ACTION.search(compact):
        return False
    prior = bool(_PRIOR_PLAYBACK.search(compact) or _PRIOR_PLAYBACK.search(text))
    korean_request = bool(_KOREAN_QUESTION.search(compact))
    if _KOREAN_CONTINUE.search(compact) and korean_request:
        return True
    if prior and korean_request and re.search(
        r"(?:위치|지점|시간).{0,15}(?:부터|에서|으로|로).{0,15}(?:재생|시청|학습|이동)",
        compact,
    ):
        return True
    english_request = bool(re.search(r"\?|would\s+you|do\s+you|want\s+to", text, re.I))
    if _ENGLISH_CONTINUE.search(text) and (english_request or prior):
        return True
    return bool(
        prior and english_request and re.search(r"\b(?:resume|continue)\b", text, re.I)
    )


@dataclass(slots=True)
class _ClickedPrompt:
    container: ElementHandle
    identity: tuple[str, str]
    clicked_at: float


class ResumePromptHandler:
    """Use normal UI choices for recognized player prompts, never generic OK.

    Attach before navigation/playback. Call handle_pending from polling loops,
    including after the loader has started, because the HTML prompt can appear
    only when the main lecture is about to load. Unknown native dialogs remain
    open for the user and interrupt the operation without making a choice.
    Progress-session handoff is opt-in: authorized watch/download workflows
    can prioritize this session, while standalone handlers fail closed.
    Downloads can choose No/start over on a recognized resume question, while
    the default watch policy continues from the previous position.
    """

    def __init__(
        self, page: Page, log: Callable[[str], None], *,
        allow_progress_handoff: bool = False,
        restart_from_beginning: bool = False,
    ) -> None:
        self.page = page
        self.log = log
        self.allow_progress_handoff = allow_progress_handoff
        self.restart_from_beginning = restart_from_beginning
        self._attached = False
        self._native_handler = self._on_dialog
        self._unknown_native_dialog: Dialog | None = None
        self._unknown_reported = False
        self._native_handled = False
        self._pending_clicks: list[_ClickedPrompt] = []
        self._native_progress_conflict = False
        self._reported_structure: set[str] = set()
        self.handled_prompt_count = 0
        self._expected_page_leave = False

    @property
    def blocked_by_unknown_dialog(self) -> bool:
        return self._unknown_native_dialog is not None

    def attach(self) -> ResumePromptHandler:
        if not self._attached:
            self.page.on("dialog", self._native_handler)
            self._attached = True
        return self

    def close(self) -> None:
        self._expected_page_leave = False
        self._clear_clicked_container()
        if self._attached:
            try:
                self.page.remove_listener("dialog", self._native_handler)
            except Exception:
                pass  # A closed tab must not mask the original operation error.
            self._attached = False

    def _clear_clicked_container(self) -> None:
        for pending in self._pending_clicks:
            try:
                pending.container.dispose()
            except Exception:
                pass
        self._pending_clicks.clear()

    @staticmethod
    def _identity(container: Locator | ElementHandle) -> tuple[str, str] | None:
        # Read message text without button labels; never alter the live dialog.
        text = container.evaluate(r'''(element, {selector, choices}) => {
            const box = element.getBoundingClientRect();
            if (!element.isConnected || !box.width || !box.height ||
                getComputedStyle(element).visibility === 'hidden') return '';
            const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
            const pieces = [];
            let node;
            while ((node = walker.nextNode())) {
                const parent = node.parentElement;
                if (!parent || parent.closest(selector)) continue;
                const label = (parent.innerText || '').replace(/\s+/g, '').toLowerCase();
                if (choices.includes(label)) continue;
                const rect = parent.getBoundingClientRect();
                if (rect.width && rect.height &&
                    getComputedStyle(parent).visibility !== 'hidden') {
                    pieces.push(node.textContent);
                }
            }
            return pieces.join(' ');
        }''', {"selector": _CONTROL_SELECTOR, "choices": sorted(_CHOICE_LABELS)})
        if is_progress_handoff_prompt(str(text)):
            return "progress_handoff", _normalize_prompt(str(text))
        # Keep resume matching compatible with existing custom player controls.
        visible_text = container.evaluate('''element => {
            const box = element.getBoundingClientRect();
            return element.isConnected && box.width && box.height &&
                getComputedStyle(element).visibility !== 'hidden'
                ? element.innerText : '';
        }''')
        if is_resume_prompt(str(visible_text)):
            return "resume", _normalize_prompt(str(visible_text))
        return None

    def _waiting_for_dialog_to_close(self, *, check_timeout: bool = True) -> bool:
        remaining: list[_ClickedPrompt] = []
        expired = False
        for pending in self._pending_clicks:
            try:
                still_open = self._identity(pending.container) == pending.identity
            except Exception:
                still_open = False
            if still_open:
                remaining.append(pending)
                expired = expired or time.monotonic() - pending.clicked_at > 10
            else:
                try:
                    pending.container.dispose()
                except Exception:
                    pass
        self._pending_clicks = remaining
        if check_timeout and expired:
            raise PlaybackStartError(
                "재생 확인을 선택했지만 확인창이 닫히지 않았습니다. "
                "Chrome에서 현재 영상을 확인한 뒤 다시 시작해 주세요."
            )
        return bool(remaining)

    def _already_clicked(self, container: Locator, identity: tuple[str, str]) -> bool:
        for pending in self._pending_clicks:
            if pending.identity != identity:
                continue
            try:
                # Semantic and text fallback locators can describe the same
                # popup at different nesting levels. A NEW popup with a new
                # identity (or in a separate DOM scope) must still be handled.
                if container.evaluate('''(element, previous) =>
                    element === previous || element.contains(previous) ||
                    previous.contains(element)''', pending.container):
                    return True
            except Exception:
                # Handles from another frame cannot be compared in this JS
                # context; they cannot represent the same DOM element either.
                continue
        return False

    def __enter__(self) -> ResumePromptHandler:
        return self.attach()

    def __exit__(self, *_exception: object) -> None:
        self.close()

    @contextmanager
    def allow_page_leave(self) -> Iterator[None]:
        """Allow only native beforeunload during an authorized LMS workflow.

        Watch/download controllers enter this scope for their own course,
        lesson and list navigation. This is NOT permission to accept general
        confirm/alert/prompt dialogs or to discard unsaved files. File transfer
        validation still precedes post-download navigation. Permission ends
        when the workflow fails, is cancelled or completes.
        """
        previous = self._expected_page_leave
        self._expected_page_leave = True
        try:
            yield
        finally:
            self._expected_page_leave = previous

    def _on_dialog(self, dialog: Dialog) -> None:
        if dialog.type == "beforeunload" and self._expected_page_leave:
            try:
                dialog.accept()
            except Exception:
                self._unknown_native_dialog = dialog
                return
            # Chrome supplies a generic/localized message, sometimes empty.
            # Match the API type and narrow navigation scope, never its text.
            # Do not count this as a resume choice or arm playback recovery.
            self.log("자동 작업의 화면 이동 중 Chrome의 사이트 이탈 경고에서 '나가기'를 선택했습니다.")
            return
        if dialog.type == "confirm" and is_progress_handoff_prompt(dialog.message):
            if not self.allow_progress_handoff:
                self._native_progress_conflict = True
                self._unknown_native_dialog = dialog
                self.log(_PROGRESS_HANDOFF_MANUAL)
                return
            self.log(_PROGRESS_HANDOFF_LOG)
            try:
                dialog.accept()
            except Exception:
                self._unknown_native_dialog = dialog
                return
            self._native_handled = True
            self.handled_prompt_count += 1
            return
        if dialog.type == "confirm" and is_resume_prompt(dialog.message):
            try:
                if self.restart_from_beginning:
                    dialog.dismiss()
                else:
                    dialog.accept()
            except Exception:
                self._unknown_native_dialog = dialog
                return
            self._native_handled = True
            self.handled_prompt_count += 1
            if self.restart_from_beginning:
                self.log("다운로드용 이어보기 질문에 '아니오'를 선택했습니다. 처음부터 무음 재생하여 본영상 요청을 확인합니다.")
            else:
                self.log("이전 시청 기록의 이어보기 확인창을 확인하고 계속 재생합니다.")
            return
        self._unknown_native_dialog = dialog
        if not self._unknown_reported:
            self._unknown_reported = True
            self.log("이어보기 질문이 아닌 확인창이 열렸습니다. Chrome에서 직접 확인해 주세요.")

    @staticmethod
    def _control_label(control: Locator) -> str:
        label = control.inner_text(timeout=300).strip()
        if not label:
            label = (
                control.get_attribute("value", timeout=300)
                or control.get_attribute("aria-label", timeout=300)
                or control.get_attribute("title", timeout=300)
                or ""
            )
        return re.sub(r"\s+", "", label).casefold()

    @staticmethod
    def _controls(container: Locator) -> list[Locator]:
        # Player skins can render their choices as plain div/span/table cells,
        # not HTML buttons and not classes containing '-btn'. Text fallback
        # stays INSIDE a positively identified compact dialog; never the page.
        semantic = container.locator(_CONTROL_SELECTOR)
        labelled = container.get_by_text(_CHOICE_TEXT)
        return (
            [semantic.nth(i) for i in range(min(semantic.count(), 24))]
            + [labelled.nth(i) for i in range(min(labelled.count(), 12))]
        )

    def _report_structure(self, container: Locator, labels: set[str]) -> None:
        # Diagnostic metadata only: no page HTML, URLs, cookies or prompt text.
        try:
            tag = container.evaluate('element => element.tagName')
            classes = container.get_attribute('class', timeout=300) or ''
            safe_classes = [c for c in classes.split() if re.fullmatch(r'[A-Za-z0-9_-]{1,60}', c)][:6]
            summary = f"{tag}.{'.'.join(safe_classes)} / 선택지: {', '.join(sorted(labels)) or '없음'}"
            if summary not in self._reported_structure:
                self._reported_structure.add(summary)
                self.log(f"이어보기 질문 인식 — 화면 구조 {summary}")
        except Exception:
            pass

    def _click_continue(self, container: Locator, identity: tuple[str, str]) -> bool:
        controls = self._controls(container)
        candidates: list[tuple[int, Locator]] = []
        for control in controls:
            try:
                if not control.is_visible() or not control.is_enabled():
                    continue
                label = self._control_label(control)
                if identity[0] == "progress_handoff":
                    if label == "확인":
                        candidates.append((0, control))
                elif self.restart_from_beginning:
                    # A generic Cancel may abort the entire player. Use only
                    # explicit start-over or No choices inside this question,
                    # and never fall back to Yes when the choice is missing.
                    if label in _START_LABELS:
                        candidates.append((0, control))
                    elif label in _NO_LABELS:
                        candidates.append((1, control))
                elif label in _RESUME_LABELS:
                    candidates.append((0, control))
                elif label in _AFFIRMATIVE_LABELS:
                    candidates.append((1, control))
            except Exception:
                continue
        for _priority, control in sorted(candidates, key=lambda entry: entry[0]):
            try:
                # Revalidate the same compact dialog before every click.
                if not container.is_visible() or self._identity(container) != identity:
                    return False
                handle = container.element_handle(timeout=300)
                if handle is None:
                    continue
                try:
                    if identity[0] == "progress_handoff":
                        self.log(_PROGRESS_HANDOFF_LOG)
                    # Nested player frames can need their first paint before
                    # Playwright's stable-position check passes. Keep a bounded
                    # real click, without force or bypassing the input handler.
                    control.click(timeout=2_000)
                except Exception:
                    if handle is not None:
                        handle.dispose()
                    raise
            except Exception:
                continue
            self._pending_clicks.append(_ClickedPrompt(handle, identity, time.monotonic()))
            self.handled_prompt_count += 1
            if identity[0] == "resume":
                if self.restart_from_beginning:
                    self.log("다운로드용 이어보기 팝업에서 '아니오/처음부터'를 선택했습니다. 처음부터 무음 재생하여 본영상 요청을 확인합니다.")
                else:
                    self.log("이어보기 팝업에서 이전 시청 기록부터 계속 재생을 선택했습니다.")
            return True
        return False

    def _custom_player_containers(self, frame: Frame) -> list[Locator]:
        """Find an unlabelled player dialog without a page-wide OK search."""
        candidates: list[Locator] = []
        # get_by_text returns the smallest matching text element. Walk only a
        # short ancestry chain, and require both exact scoped choice labels.
        texts = frame.get_by_text(re.compile(
            r"본\s*(?:콘텐츠|컨텐츠)\s*의\s*진도\s*체크|"
            r"이어(?:서)?\s*(?:보|재생|시청|학습)|"
            r"(?:마지막|이전)\s*(?:시청|학습|재생)?\s*(?:위치|지점|시간)"
        ))
        for index in range(min(texts.count(), 12)):
            container = texts.nth(index)
            for _depth in range(10):
                try:
                    tag = container.evaluate("element => element.tagName")
                    if tag in {"HTML", "BODY", "MAIN", "HEADER", "FOOTER", "NAV"}:
                        break
                    identity = self._identity(container)
                    if identity is not None:
                        controls = self._controls(container)
                        labels = {
                            self._control_label(control)
                            for control in controls
                            if control.is_visible()
                        }
                        progress_choices = (
                            identity[0] == "progress_handoff"
                            and labels == {"확인", "취소"}
                        )
                        resume_choices = (
                            identity[0] == "resume" and len(labels) == 2
                            and bool(labels & (_RESUME_LABELS | _AFFIRMATIVE_LABELS))
                            and bool(labels & _NEGATIVE_LABELS)
                        )
                        if progress_choices or resume_choices:
                            candidates.append(container)
                            break
                        if identity[0] == 'resume' and _depth >= 2:
                            self._report_structure(container, labels & _CHOICE_LABELS)
                    container = container.locator("xpath=..")
                except Exception:
                    break
        return candidates

    def handle_pending(self) -> bool:
        """Return True when a known prompt was handled OR is still closing."""
        if self._native_progress_conflict:
            raise PlaybackStartError(_PROGRESS_HANDOFF_MANUAL)
        if self.blocked_by_unknown_dialog:
            raise PlaybackStartError(
                "이어보기 질문이 아닌 확인창이 열렸습니다. Chrome에서 내용을 직접 "
                "확인한 뒤 현재 작업을 다시 시작해 주세요."
            )
        native_handled = self._native_handled
        self._native_handled = False
        # A new handoff popup may cover an already-confirmed resume popup.
        # Retain duplicate suppression, but do not stop scanning the rest of
        # the page while an earlier popup is still closing. Defer the deadline
        # check until a new eligible popup has had a chance to resolve the stack.
        self._waiting_for_dialog_to_close(check_timeout=False)
        candidates: list[tuple[int, Locator, tuple[str, str]]] = []
        for frame in list(self.page.frames):
            try:
                containers = frame.locator(_DIALOG_SELECTOR)
                count = min(containers.count(), 40)
                scoped = [containers.nth(index) for index in range(count)]
                scoped.extend(self._custom_player_containers(frame))
            except Exception:
                continue
            for container in scoped:
                try:
                    if not container.is_visible():
                        continue
                    text = container.inner_text(timeout=300)
                    identity = self._identity(container)
                    if identity is not None:
                        candidates.append((len(text), container, identity))
                except Exception:
                    continue
        # Prefer the smallest matching dialog to an enclosing player overlay.
        for _length, container, identity in sorted(candidates, key=lambda entry: entry[0]):
            if self._already_clicked(container, identity):
                continue
            if identity[0] == "progress_handoff" and not self.allow_progress_handoff:
                raise PlaybackStartError(_PROGRESS_HANDOFF_MANUAL)
            if self._click_continue(container, identity):
                return True
        return self._waiting_for_dialog_to_close() or native_handled
