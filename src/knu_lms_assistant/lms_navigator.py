from __future__ import annotations

import hashlib
import math
import re
import time
import unicodedata
from collections.abc import Callable, Iterable
from typing import Protocol
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page, TimeoutError as PlaywrightTimeoutError

from .browser_session import BrowserSession
from .attendance_status import READ_PROGRESS_REGION, attendance_value
from .dom_scope import scope_is_visible
from .errors import LoginRequiredError, OperationStopped, PlaybackStartError, StructureChangedError
from .models import AttendanceStatus, Lesson
from .lesson_rules import ParsedLessonTitle, lesson_title_without_number, parse_lesson_title
from .player import PLAY_CONTROL_SELECTOR


LESSON_TITLE_RE = re.compile(
    r"^\s*(?P<week>\d{1,2})\s*[-–]\s*(?P<sequence>\d{1,2}|extra)\s*[.)]?\s*(?P<title>.+?)\s*$",
    re.IGNORECASE,
)
COURSE_HINT_RE = re.compile(r"(?:분반|section)", re.IGNORECASE)
SPACE_RE = re.compile(r"\s+")
LESSON_NUMBER_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*[-–—−]\s*(\d{1,2}(?!\d)|extra(?![a-z0-9_]))", re.I,
)
_NAMED_CONTROLS = "button, a, [role='button'], [role='link'], input[type='button'], input[type='submit']"
_COURSE_LINKS = ":is(a, [role='link']):not([aria-hidden='true'], [aria-hidden='true'] *, [inert], [inert] *)"
_COURSE_DRAWER_NAME = re.compile(r"^\s*(?:과목(?:\s*트레이)?|Courses(?:\s+Tray)?)\s*$", re.I)


def _display_number(match: re.Match) -> tuple[int, str]:
    label = match.group(2).casefold()
    return int(match.group(1)), str(int(label)) if label.isdigit() else label


def _lesson_url_identity(url: str) -> tuple | None:
    """Compare observed destinations only; never construct navigation URLs.

    A Canvas module item is identified by both course and item. Only its
    return_url is a navigation hint. Query IDs on other endpoints (and all
    other query parameters) must remain part of the identity.
    """
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
        path = parsed.path.rstrip("/") or "/"
        canvas_item = re.fullmatch(r"/courses/\d+/modules/items/\d+", path)
        query = tuple(sorted(
            (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if not (canvas_item and key == "return_url")
        ))
        return (parsed.scheme, parsed.hostname.lower(),
                parsed.port or (443 if parsed.scheme == "https" else 80),
                path, query, parsed.fragment)
    except ValueError:
        return None


def _title_text(value: str) -> str:
    # Titles are split into spans in some LCMS layouts. Ignore formatting
    # characters and whitespace, not meaningful letters or lesson numbers.
    value = unicodedata.normalize("NFKC", value)
    return "".join(char for char in value if unicodedata.category(char) != "Cf").casefold()


class StopSignal(Protocol):
    def is_set(self) -> bool: ...


def normalize_text(value: str | None) -> str:
    return SPACE_RE.sub(" ", value or "").strip()


def parse_lesson_duration(metadata: str | None) -> float | None:
    """Read duration, never an attendance counter or a date's clock time.

    KNU list rows put the runtime after a pipe at the end of the dates.
    Only known week/status fields may follow that runtime. Explicit playback
    labels also occur on lesson pages; arbitrary standalone clocks are unsafe.
    """
    text = normalize_text(metadata)
    # A counter may use the same words with a qualifying prefix. In particular,
    # whitespace in "남은 재생 시간" must not turn it into a total runtime.
    if re.search(r"(?:남은|잔여|경과|현재|누적|시청|학습|진행)\s*재생\s*시간", text):
        return None

    def clock_seconds(value: str) -> int | None:
        parts = [int(part) for part in value.split(":")]
        if parts[-1] >= 60 or (len(parts) == 3 and parts[1] >= 60):
            return None
        result = parts[0] * 60 + parts[1]
        if len(parts) == 3:
            result = parts[0] * 3600 + parts[1] * 60 + parts[2]
        return result if result > 0 else None

    # An invalid or conflicting explicitly labelled duration must not fall
    # through and accidentally use one of the page's deadline clocks.
    labels = list(re.finditer(r"(?<![가-힣])(?:총\s*)?재생\s*시간\s*[:：]?\s*", text))
    if labels:
        durations: list[int] = []
        for label in labels:
            tail = text[label.end():]
            clock = re.match(r"(\d{1,3}:\d{2}(?::\d{2})?)(?![\d:])", tail)
            if clock:
                value = clock_seconds(clock.group(1))
            else:
                units = re.match(
                    r"(?:(\d+)\s*시간\s*)?(?:(\d+)\s*분\s*)?(?:(\d+)\s*초)?",
                    tail,
                )
                if not units or not any(units.groups()):
                    return None
                hours, minutes, seconds = (int(part or 0) for part in units.groups())
                if seconds >= 60 or (hours and minutes >= 60):
                    return None
                value = hours * 3600 + minutes * 60 + seconds
            if not value:
                return None
            durations.append(value)
        return float(durations[0]) if len(set(durations)) == 1 else None

    suffix_re = re.compile(
        r"(?:[\s|·,✓✔-]|\d+\s*(?:주차|차시)|D\s*-\s*\d+|"
        r"미완료|미출석|미결|완료|출석|예정|진행\s*중|학습\s*중|"
        r"접근\s*불가|열람\s*전|잠김)*",
        re.IGNORECASE,
    )
    clocks = list(re.finditer(r"\|\s*(\d{1,3}:\d{2}(?::\d{2})?)(?![\d:])", text))
    # Multiple unlabelled clocks do not identify a unique runtime.
    if len(clocks) != 1:
        return None
    clock = clocks[0]
    if not suffix_re.fullmatch(text[clock.end():]):
        return None
    prefix = text[:clock.start()]
    if re.search(r"(?:시작|마감|종료|오전|오후)\s*$", prefix):
        return None
    if re.search(
        r"(?:학습\s*진행\s*상태|시청\s*기록|재생\s*위치|"
        r"(?:남은|잔여|경과|누적)\s*(?:(?:시청|학습|재생)\s*)?시간)[^|]*$",
        prefix,
    ):
        return None
    value = clock_seconds(clock.group(1))
    return float(value) if value is not None else None


def without_url_secrets(url: str) -> str:
    """Create an identifier without retaining a URL query or fragment."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port else ""
        return urlunsplit((parsed.scheme, f"{host}{port}", parsed.path, "", ""))
    except ValueError:
        return ""


class LmsNavigator:
    """Text/role based navigation for KNU LMS.

    The LMS is a SPA with an LCMS iframe on some lesson pages. Every method
    therefore re-discovers pages, frames and elements instead of retaining
    stale locators or calculating lesson URLs.
    """

    def __init__(
        self,
        browser: BrowserSession,
        stop_signal: StopSignal,
        *,
        readiness_timeout_seconds: float = 120.0,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.browser = browser
        self.stop_signal = stop_signal
        timeout = float(readiness_timeout_seconds)
        self.readiness_timeout_seconds = min(600.0, max(0.1, timeout)) if math.isfinite(timeout) else 120.0
        self.log = log or (lambda _message: None)
        self.on_wait: Callable[[], object] | None = None
        self._watch_room: tuple[str, str] | None = None
        self._watch_links: set[str] = set()

    def _check_stop(self) -> None:
        if self.stop_signal.is_set():
            raise OperationStopped("사용자가 현재 작업을 중지했습니다.")

    def page(self) -> Page:
        self._check_stop()
        return self.browser.current_page()

    def scopes(self, page: Page | None = None) -> list[Page | Frame]:
        current = page or self.page()
        result: list[Page | Frame] = [current]
        for frame in current.frames:
            try:
                if frame != current.main_frame and scope_is_visible(frame):
                    result.append(frame)
            except PlaywrightError:
                continue  # A replaced/hidden document cannot establish readiness.
        return result

    def _wait_ready(
        self,
        predicate: Callable[[], bool],
        description: str,
        *,
        timeout_seconds: float | None = None,
    ) -> bool:
        """Wait for positive DOM evidence, not a guessed network delay."""
        timeout = self.readiness_timeout_seconds if timeout_seconds is None else max(0.0, timeout_seconds)
        started = time.monotonic()
        deadline = started + timeout
        waiting_logged = False
        while True:
            self._check_stop()
            current = None
            try:
                current = self.page()
                if self.on_wait is not None and self.on_wait():
                    self._wait_tick(current, 200)
                    # Keep one deadline even while a known popup closes.
                    if time.monotonic() >= deadline:
                        return False
                    continue
                self.require_logged_in()
                if predicate():
                    return True
            except (OperationStopped, LoginRequiredError):
                raise
            except PlaywrightError:
                # A frame/document can be replaced between two reads.
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if not waiting_logged and time.monotonic() - started >= 5.0:
                self.log(f"{description} 로딩을 기다리는 중입니다. 준비가 확인되면 자동으로 진행합니다.")
                waiting_logged = True
            self._wait_tick(current, min(250, max(1, int(remaining * 1000))))

    def _loading_visible(self, *, outer_only: bool = False) -> bool:
        """Do not wait for networkidle: a media connection may stay open."""
        for scope in ([self.page()] if outer_only else self.scopes()):
            try:
                if scope.evaluate("() => document.readyState") == "loading":
                    return True
                # A player's seek bar is also a permanent progressbar, not a
                # loading indicator. Course drawers must ignore media frames.
                markers = scope.locator("[aria-busy='true'], .loading-spinner")
                if any(markers.nth(index).is_visible(timeout=100) for index in range(min(markers.count(), 20))):
                    return True
            except PlaywrightError:
                return True
        return False

    @staticmethod
    def _require_course_name(course_name: str) -> str:
        name = normalize_text(course_name)
        if not name:
            raise StructureChangedError(
                "과목명이 없어 강의 목록을 읽을 수 없습니다. 앱에서 과목을 선택한 뒤 다시 실행해 주세요."
            )
        return name

    def _wait_lesson_list(self, course_name: str) -> list[Lesson]:
        # Readiness checks construct real Lesson objects too. Never use an
        # empty placeholder course just to probe whether the list is loaded.
        course_name = self._require_course_name(course_name)
        last_lessons: list[Lesson] = []
        last_keys: tuple[str, ...] = ()
        stable_since: float | None = None
        expanded = False

        def ready() -> bool:
            nonlocal last_lessons, last_keys, stable_since, expanded
            if not expanded:
                expanded = self._click_named(("모두 펼치기",), timeout_ms=1_000)
            lessons = self.collect_lessons(course_name)
            keys = tuple(lesson.lesson_id for lesson in lessons)
            if not lessons or self._loading_visible():
                last_keys, stable_since = (), None
                return False
            if keys != last_keys:
                last_keys, stable_since = keys, time.monotonic()
            last_lessons = lessons
            return stable_since is not None and time.monotonic() - stable_since >= 0.75

        if not self._wait_ready(ready, "강의 목록"):
            raise StructureChangedError(
                "강의 목록 로딩을 기다렸지만 영상 목록을 확인하지 못했습니다. "
                "네트워크 연결과 Chrome의 강의실 화면을 확인해 주세요."
            )
        return last_lessons

    def _click_navigation_target(self, target: Locator) -> None:
        """Dispatch once, then require destination evidence even after timeout."""
        self._check_stop()
        try:
            target.scroll_into_view_if_needed(timeout=2_000)
            target.click(timeout=5_000, no_wait_after=True)
        except PlaywrightTimeoutError:
            # Ambiguous timeout is NOT success. Callers must wait for the
            # destination instead of re-clicking or reloading the lecture.
            pass

    def _wait_named_navigation(
        self, labels: Iterable[str], description: str, *, timeout_seconds: float | None = None,
    ) -> None:
        labels = tuple(labels)
        if not self._wait_ready(
            lambda: self._click_named(labels, timeout_ms=2_000, navigation=True),
            description,
            timeout_seconds=timeout_seconds,
        ):
            raise StructureChangedError(f"{description} 버튼이 준비되지 않았습니다. Chrome 화면과 네트워크를 확인해 주세요.")

    def open_login(self, base_url: str) -> None:
        configure_url = getattr(self.browser, "configure_lms_url", None)
        if callable(configure_url):
            configure_url(base_url)
        page = self.page()
        try:
            page.goto(base_url, wait_until="commit", timeout=5_000)
        except PlaywrightTimeoutError:
            # Navigation remains in flight. Do not reissue goto and restart SSO.
            # The explicit login-confirm action waits for the Canvas shell.
            self.log("로그인 페이지 응답을 기다리고 있습니다. Chrome에서 로딩 후 통합로그인을 완료해 주세요.")
        page.bring_to_front()

    def _has_authenticated_shell(self, current: Page) -> bool:
        """A loaded Canvas global menu is positive evidence of login."""
        try:
            parsed = urlsplit(current.url)
            hosts = getattr(self.browser, "lms_hosts", {"canvas.knu.ac.kr"})
            if (parsed.hostname or "").casefold() not in hosts:
                return False
            if any(token in parsed.path.casefold() for token in ("/login", "/sso/")):
                return False
            # Check only the outer Canvas document. A lesson's unrelated
            # embedded login/help copy must not override this signed-in shell.
            markers = current.locator(
                "#global_nav_courses_link, #global_nav_profile_link, "
                "#global_nav_dashboard_link"
            )
            return any(
                markers.nth(index).is_visible(timeout=150)
                for index in range(min(markers.count(), 5))
            )
        except Exception:
            return False

    def _wait_tick(self, current: Page | None, milliseconds: int = 250) -> None:
        self._check_stop()
        try:
            if current is not None:
                current.wait_for_timeout(milliseconds)
                return
        except Exception:
            pass
        # The page can close during SSO. Reacquire it on the next iteration.
        time.sleep(milliseconds / 1000)

    def wait_until_logged_in(self, timeout_seconds: float = 30.0) -> None:
        """Wait through SSO redirects and Canvas hydration without a retry dialog."""
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        stable_page: Page | None = None
        stable_since: float | None = None
        started = time.monotonic()
        waiting_logged = False
        while True:
            self._check_stop()
            current: Page | None = None
            try:
                select_lms = getattr(self.browser, "current_lms_page", None)
                current = select_lms() if callable(select_lms) else self.page()
                if self._has_authenticated_shell(current):
                    if current is not stable_page:
                        stable_page = current
                        stable_since = time.monotonic()
                    elif stable_since is not None and time.monotonic() - stable_since >= 0.4:
                        return
                else:
                    stable_page = None
                    stable_since = None
            except OperationStopped:
                raise
            except Exception:
                stable_page = None
                stable_since = None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if current is not None and self.is_login_page(current):
                    raise LoginRequiredError(
                        "LMS 로그인 완료 화면을 기다렸지만 로그인 화면에 머물러 있습니다. "
                        "Chrome에서 통합 로그인과 추가 인증을 완료한 뒤 ②를 눌러 주세요."
                    )
                raise StructureChangedError(
                    "LMS 화면 로딩 제한시간을 초과했습니다. 로그인 실패로 판단하지 않습니다. "
                    "네트워크 연결과 Chrome의 로딩 상태를 확인한 뒤 다시 실행해 주세요."
                )
            if not waiting_logged and time.monotonic() - started >= 5.0:
                self.log("로그인 완료 후 LMS 메뉴 로딩을 기다리는 중입니다. 추가로 버튼을 누르지 않아도 됩니다.")
                waiting_logged = True
            self._wait_tick(current, min(250, max(1, int(remaining * 1000))))

    def is_login_page(self, page: Page | None = None) -> bool:
        current = page or self.page()
        if self._has_authenticated_shell(current):
            return False
        url = current.url.lower()
        if any(token in url for token in ("/login", "xn-sso", "/sso/")):
            return True
        # A still-hydrating Canvas shell may contain embedded login/help copy.
        # Only its outer document can establish an actual logged-out screen.
        hosts = getattr(self.browser, "lms_hosts", {"canvas.knu.ac.kr"})
        scopes = [current] if (urlsplit(current.url).hostname or "").casefold() in hosts else self.scopes(current)
        for scope in scopes:
            for label in ("통합 로그인", "일반 로그인"):
                try:
                    if scope.get_by_text(label, exact=True).first.is_visible(timeout=250):
                        return True
                except Exception:
                    continue
        return False

    def require_logged_in(self) -> None:
        if self.is_login_page():
            raise LoginRequiredError(
                "전용 Chrome에서 통합 로그인을 먼저 완료한 뒤 다시 실행해 주세요."
            )

    def _click_named(
        self, labels: Iterable[str], timeout_ms: int = 3_000, *, navigation: bool = False,
        on_click: Callable[[bool], None] | None = None,
    ) -> bool:
        for item in self._visible_named_controls(labels):
            click_attempted = False
            try:
                item.scroll_into_view_if_needed(timeout=timeout_ms)
                item.click(trial=True, timeout=timeout_ms)
                click_attempted = True
                item.click(timeout=timeout_ms, no_wait_after=True)
            except PlaywrightError:
                # Once real input was attempted, check the result before
                # trying another selector or issuing another click.
                if not click_attempted:
                    continue
                if on_click is not None:
                    on_click(False)
                return True
            if on_click is not None:
                on_click(True)
            return True
        return False

    def _visible_named_controls(self, labels: Iterable[str]) -> Iterable[Locator]:
        names = "|".join(r"\s*".join(re.escape(char) for char in label if not char.isspace())
                         for label in labels)
        pattern = re.compile(rf"^\s*(?:[^\w가-힣]\s*){{0,3}}(?:{names})(?:\s*[^\w가-힣]){{0,3}}\s*$", re.I)
        for scope in self.scopes():
            controls = scope.locator(_NAMED_CONTROLS)
            matches = scope.get_by_role("button", name=pattern).or_(
                scope.get_by_role("link", name=pattern)
            ).or_(controls.filter(has_text=pattern)).or_(controls.and_(scope.get_by_title(pattern)))
            try:
                count = min(matches.count(), 20)
            except PlaywrightError:
                continue
            for index in range(count):
                self._check_stop()
                item = matches.nth(index)
                try:
                    if (item.is_visible(timeout=200) and item.is_enabled(timeout=200)
                            and item.evaluate(
                                """node => {
                                  if (node.closest('[hidden], [aria-hidden="true"]')) return false;
                                  for (let current = node; current; current = current.parentElement) {
                                    if (getComputedStyle(current).opacity === '0') return false;
                                  }
                                  return true;
                                }""",
                                    timeout=500,
                            )):
                        yield item
                except PlaywrightError:
                    continue

    def _find_course_link(self, course_name: str) -> Locator | None:
        wanted = normalize_text(course_name).casefold()
        compact_wanted = re.sub(r"\s+", "", wanted)
        important = [
            token
            for token in re.split(r"[|()]", wanted)
            if len(normalize_text(token)) >= 2
        ]
        for scope in self.scopes():
            links = scope.locator(_COURSE_LINKS)
            try:
                count = min(links.count(), 500)
            except Exception:
                continue
            for index in range(count):
                link = links.nth(index)
                try:
                    if not link.is_visible(timeout=100):
                        continue
                    text = normalize_text(link.inner_text(timeout=300))
                except Exception:
                    continue
                if not text:
                    continue
                folded = text.casefold()
                compact = re.sub(r"\s+", "", folded)
                if compact_wanted in compact or compact in compact_wanted:
                    return link
                if important and all(re.sub(r"\s+", "", part) in compact for part in important):
                    return link
        return None

    def _course_drawer_is_open(self) -> bool:
        current = self.page()
        try:
            if urlsplit(current.url).path.rstrip("/") == "/courses":
                return True
            button = current.locator("#global_nav_courses_link").first
            if button.get_attribute("aria-expanded", timeout=150) == "true":
                return True
        except Exception:
            pass
        for scope in self.scopes(current):
            for candidate in (
                scope.get_by_role("link", name=re.compile(r"^\s*(?:모든 과목|All Courses)\s*$", re.I)),
                scope.get_by_role("dialog", name=_COURSE_DRAWER_NAME),
            ):
                try:
                    if candidate.first.is_visible(timeout=150):
                        return True
                except Exception:
                    continue
        return False

    def _open_course_drawer(self) -> bool:
        if self._course_drawer_is_open():
            return True
        try:
            button = self.page().locator("#global_nav_courses_link").first
            if button.is_visible(timeout=200) and button.is_enabled(timeout=200):
                try:
                    button.click(timeout=1_500, no_wait_after=True)
                except PlaywrightTimeoutError:
                    pass  # Wait for the drawer; never toggle it twice.
                return True
        except Exception:
            pass
        return self._click_named(("과목", "Courses"), timeout_ms=1_500)

    def _visible_course_names(self) -> list[str]:
        courses: list[str] = []
        seen: set[str] = set()
        for scope in self.scopes():
            links = scope.locator(_COURSE_LINKS)
            try:
                count = min(links.count(), 500)
            except Exception:
                continue
            for index in range(count):
                self._check_stop()
                link = links.nth(index)
                try:
                    if not link.is_visible(timeout=100):
                        continue
                    text = normalize_text(link.inner_text(timeout=300))
                except Exception:
                    continue
                if not text or len(text) > 180 or not COURSE_HINT_RE.search(text):
                    continue
                key = text.casefold()
                if key not in seen:
                    seen.add(key)
                    courses.append(text)
        return courses

    def list_courses(self, timeout_seconds: float | None = None) -> list[str]:
        timeout_seconds = self.readiness_timeout_seconds if timeout_seconds is None else timeout_seconds
        self.wait_until_logged_in(timeout_seconds=timeout_seconds)
        # Authentication hydration has its own stage budget; it must not use up
        # the drawer's time before the course request has even started.
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        started = time.monotonic()
        waiting_logged = False
        opened = False
        last_courses: list[str] = []
        stable_since: float | None = None
        while True:
            self._check_stop()
            current: Page | None = None
            try:
                current = self.page()
                if not opened:
                    opened = self._open_course_drawer()
                # A click can precede drawer hydration by several seconds.
                # Do not click again while waiting: Canvas toggles it closed.
                if opened and self._course_drawer_is_open():
                    courses = self._visible_course_names()
                    if self._loading_visible(outer_only=True):
                        last_courses, stable_since = [], None
                    elif courses and courses == last_courses:
                        if stable_since is not None and time.monotonic() - stable_since >= 0.75:
                            return courses
                    else:
                        last_courses = courses
                        stable_since = time.monotonic() if courses else None
            except (OperationStopped, LoginRequiredError):
                raise
            except Exception:
                # Detached popup/frame and hydration races are retried within
                # the same action, rather than becoming an unexpected error.
                stable_since = None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StructureChangedError(
                    "로그인은 확인했지만 과목 목록이 아직 표시되지 않았습니다. "
                    "Chrome의 과목 메뉴에서 수강 과목이 보이는지 확인한 뒤 "
                    "'② 로그인 확인 · 과목 불러오기'를 다시 눌러 주세요."
                )
            if not waiting_logged and time.monotonic() - started >= 5.0:
                self.log("과목 목록을 불러오는 중입니다. 느린 네트워크 응답을 기다립니다.")
                waiting_logged = True
            self._wait_tick(current, min(250, max(1, int(remaining * 1000))))

    def open_course(self, course_name: str) -> None:
        course_name = self._require_course_name(course_name)
        self.require_logged_in()
        target = self._find_course_link(course_name)
        if target is None:
            self.list_courses()
            target = self._find_course_link(course_name)
        if target is None:
            raise StructureChangedError(
                f"과목 목록에서 '{course_name}'을(를) 찾지 못했습니다. "
                "브라우저에서 과목 탭을 연 뒤 다시 시도해 주세요."
            )
        destination = ""
        try:
            href = target.get_attribute("href", timeout=500) or ""
            if href and not href.lower().startswith("javascript:"):
                destination = without_url_secrets(urljoin(self.page().url, href)).rstrip("/")
        except PlaywrightError:
            pass
        current_url = without_url_secrets(self.page().url).rstrip("/")
        navigation_target = target
        if destination and (current_url == destination or current_url.startswith(destination + "/")):
            close = self.page().get_by_role("dialog", name=_COURSE_DRAWER_NAME).get_by_role(
                "button", name=re.compile(r"^\s*(?:닫기|Close)\s*$", re.I)
            ).first
            if close.is_visible():
                navigation_target = close
            elif self._has_named(("강의실",)):
                # Already in this course: do not reload its home and then
                # click an old menu while that redundant navigation is pending.
                return
        self._click_navigation_target(navigation_target)

        def ready() -> bool:
            current = without_url_secrets(self.page().url).rstrip("/")
            # Avoid accepting the old course's menu while another course loads.
            return (not destination or current == destination or current.startswith(destination + "/")) and self._has_named(("강의실",))

        if not self._wait_ready(ready, "과목 화면"):
            raise StructureChangedError(
                "과목 화면 로딩을 기다렸지만 강의실 메뉴를 확인하지 못했습니다. "
                "네트워크 연결과 Chrome의 선택 과목을 확인해 주세요."
            )

    def open_lecture_room(self, course_name: str) -> list[Lesson]:
        course_name = self._require_course_name(course_name)
        self.require_logged_in()
        self._wait_named_navigation(("강의실",), "강의실")
        return self._wait_lesson_list(course_name)

    def prepare_lesson_list(self, course_name: str) -> list[Lesson]:
        course_name = self._require_course_name(course_name)
        self.open_course(course_name)
        # open_course has verified the selected course. When restarting from
        # its player, use its observed list control rather than re-entering a
        # sidebar whose route/listener may still be rebuilding.
        if self.collect_lessons(course_name):
            return self._wait_lesson_list(course_name)
        if self._has_named(("목록으로 이동",)):
            try:
                self._wait_named_navigation(("목록으로 이동",), "목록으로 이동",
                                            timeout_seconds=min(8.0, self.readiness_timeout_seconds))
                return self._wait_lesson_list(course_name)
            except StructureChangedError:
                self.log("목록 버튼으로 돌아가지 못해 과목의 강의실 메뉴를 엽니다.")
        return self.open_lecture_room(course_name)

    @staticmethod
    def _row_text(link: Locator) -> str:
        # Raw string is required here: "\\n" must reach JavaScript as a regex
        # escape rather than becoming a literal newline inside /.../.
        script = r"""
        element => {
          let node = element.parentElement;
          let best = element.innerText || element.textContent || '';
          const lessonPattern = /(^|\n)\s*\d{1,2}\s*[-–]\s*(?:\d{1,2}|extra)(?:\s|[.)])/gi;
          for (let depth = 0; node && depth < 7; depth += 1, node = node.parentElement) {
            const text = (node.innerText || node.textContent || '').trim();
            const count = (text.match(lessonPattern) || []).length;
            if (count > 1 || text.length > 1600) break;
            if (count === 1 && text.length >= best.length) best = text;
          }
          return best;
        }
        """
        try:
            return normalize_text(link.evaluate(script))
        except Exception:
            try:
                return normalize_text(link.inner_text(timeout=300))
            except Exception:
                return ""

    def collect_lessons(self, course_name: str) -> list[Lesson]:
        course_name = self._require_course_name(course_name)
        self.require_logged_in()
        read_control = """
        element => {
          const label = element.innerText;
          const row = element.matches('a.xnmb-module_item-left-title')
            && element.closest('.xnmb-module_item-wrapper');
          if (!row || !row.querySelector('.xnmb-module_item-icon.movie')) return { label };
          const field = selector => row.querySelector(selector)?.innerText?.trim() || '';
          return {
            label,
            rowText: row.innerText,
            week: field('.xnmb-module_item-meta_data-lesson_periods-week'),
            sequence: field('.xnmb-module_item-meta_data-lesson_periods-lesson'),
            duration: field('.xnlal-attendance-list-item-meta_data-lecture_periods > span:last-child')
          };
        }
        """
        found: list[Lesson] = []
        seen: set[tuple[int, str, str]] = set()
        source_index = 0
        for scope in self.scopes():
            controls = scope.locator("a, button, [role='link']")
            try:
                count = min(controls.count(), 2_000)
            except Exception:
                continue
            for index in range(count):
                self._check_stop()
                control = controls.nth(index)
                try:
                    if not control.is_visible(timeout=75):
                        continue
                    entry = control.evaluate(read_control, timeout=250)
                except Exception:
                    continue
                label = normalize_text(entry["label"])
                if not label:
                    continue
                parsed = parse_lesson_title(label)
                inferred_number = parsed is None
                if inferred_number:
                    week_match = re.fullmatch(r"(\d+)\s*주차", entry.get("week", ""))
                    sequence_match = re.fullmatch(r"(\d+)\s*차시", entry.get("sequence", ""))
                    if not (week_match and sequence_match):
                        continue
                    parsed = ParsedLessonTitle(int(week_match[1]), int(sequence_match[1]), label)
                if not parsed.title:
                    continue
                week, sequence = parsed.week, parsed.sequence
                title = normalize_text(parsed.title)
                key = (week, parsed.number, title.casefold())
                if key in seen:
                    continue
                href = ""
                try:
                    raw_href = control.get_attribute("href", timeout=250) or ""
                    if raw_href and not raw_href.lower().startswith(("#", "javascript:")):
                        href = urljoin(scope.url, raw_href)
                except Exception:
                    pass
                if inferred_number and _lesson_url_identity(href) is None:
                    continue
                seen.add(key)
                # A lecture title can legitimately contain words such as
                # "미완료", "출석", or "예정". Remove the clicked title once
                # before interpreting the remaining row metadata.
                metadata_text = normalize_text(entry.get("rowText") or self._row_text(control))
                title_at = metadata_text.casefold().find(label.casefold())
                if title_at >= 0:
                    metadata_text = normalize_text(
                        metadata_text[:title_at]
                        + " "
                        + metadata_text[title_at + len(label) :]
                    )
                if parsed.sequence_label is not None:
                    # Extra is a display label, NOT a guessed numeric sequence.
                    # Keep the real row's 4차시 metadata for queue/navigation.
                    positions = set(re.findall(r"(?<!\d)(\d+)\s*차시", metadata_text))
                    sequence = int(next(iter(positions))) if len(positions) == 1 else None
                status = AttendanceStatus.from_lms_text(metadata_text)
                unavailable = bool(
                    re.search(
                        r"(?:예정|학습\s*기간\s*전|접근\s*불가|열람\s*전|잠김)",
                        metadata_text,
                        re.IGNORECASE,
                    )
                )
                stable = f"{parsed.number}|{title}|{without_url_secrets(href)}"
                lesson_id = hashlib.sha256(stable.encode("utf-8")).hexdigest()[:20]
                runtime = parse_lesson_duration(metadata_text)
                if runtime is None and re.fullmatch(r"\d{1,3}:\d{2}(?::\d{2})?", entry.get("duration", "")):
                    runtime = parse_lesson_duration(f"| {entry['duration']}")
                found.append(
                    Lesson(
                        lesson_id=lesson_id,
                        course_name=course_name,
                        title=f"{parsed.number} {title}",
                        url=href,
                        source_index=source_index,
                        week=week,
                        sequence=sequence,
                        sequence_label=parsed.sequence_label,
                        status=status,
                        available=not unavailable,
                        downloadable=not unavailable,
                        duration_seconds=runtime,
                    )
                )
                source_index += 1
        return found

    def open_lesson(self, lesson: Lesson) -> None:
        self.require_logged_in()
        pattern = re.compile(re.escape(normalize_text(lesson.title)), re.IGNORECASE)
        title_without_number = lesson_title_without_number(lesson)
        raw_title = re.compile(rf"^\s*{re.escape(title_without_number)}\s*$", re.I)
        destination = _lesson_url_identity(lesson.url)
        clicked = False
        for scope in self.scopes():
            targets = [
                (scope.get_by_role("link", name=pattern), False),
                (scope.get_by_text(pattern), False),
            ]
            if destination is not None and title_without_number != lesson.title:
                targets.append((scope.get_by_role("link", name=raw_title), True))
            for locator, verify_href in targets:
                try:
                    count = min(locator.count(), 5)
                except Exception:
                    continue
                for index in range(count):
                    candidate = locator.nth(index)
                    try:
                        if candidate.is_visible(timeout=150) and candidate.is_enabled(timeout=150):
                            if verify_href:
                                href = candidate.evaluate("element => element.href || ''", timeout=500)
                                if _lesson_url_identity(href) != destination:
                                    continue
                            self._click_navigation_target(candidate)
                            clicked = True
                            break
                    except OperationStopped:
                        raise
                    except Exception:
                        continue
                if clicked:
                    break
            if clicked:
                break
        if not clicked and lesson.url.startswith(("https://", "http://")):
            try:
                self.page().goto(lesson.url, wait_until="commit", timeout=5_000)
            except PlaywrightTimeoutError:
                pass  # Do not restart an in-flight request with another goto.
            clicked = True
        if not clicked:
            raise PlaybackStartError(
                f"강의 '{lesson.title}' 링크를 찾지 못해 현재 화면에서 중지합니다. "
                "Chrome 화면을 확인한 뒤 다시 시작해 주세요."
            )
        if not self.wait_for_current_lesson(lesson):
            raise PlaybackStartError(
                f"강의 '{lesson.title}' 화면 준비를 기다렸지만 대상 강의와 플레이어를 "
                "확인하지 못했습니다. 다음 차시로 넘기지 않고 현재 화면에서 중지합니다. "
                "Chrome 화면과 네트워크 연결을 확인한 뒤 다시 시작해 주세요."
            )

    def remember_watch_list(self, course_name: str, lessons: list[Lesson]) -> None:
        """Record only same-course module URLs from the list we just read."""
        url = self.page().url
        room = _lesson_url_identity(url)
        course = re.match(r"^/courses/\d+(?:/|$)", room[3]) if room else None
        self._watch_room = None
        self._watch_links.clear()
        if not course:
            return
        prefix = course.group().rstrip("/")
        if re.fullmatch(rf"{re.escape(prefix)}/modules/items/\d+", room[3]):
            return
        self._watch_room = (course_name, url)
        for lesson in lessons:
            target = _lesson_url_identity(lesson.url)
            if (lesson.course_name == course_name and target and target[:3] == room[:3]
                    and re.fullmatch(rf"{re.escape(prefix)}/modules/items/\d+", target[3])
                    and urlsplit(lesson.url).username is None):
                self._watch_links.add(lesson.url)

    def can_open_watch_link(self, lesson: Lesson) -> bool:
        return bool(self._watch_room and lesson.course_name == self._watch_room[0]
                    and lesson.url in self._watch_links)

    def open_watch_link(self, lesson: Lesson) -> None:
        if not self.can_open_watch_link(lesson):
            raise StructureChangedError("현재 과목 목록에서 확인한 강의 주소가 없습니다.")
        self._open_watched_destination(lesson.url)
        if not self.wait_for_current_lesson(lesson):
            raise PlaybackStartError(
                f"목록에서 확인한 '{lesson.title}' 주소를 열었지만 대상 화면을 확인하지 못했습니다."
            )

    def _open_watched_destination(self, url: str) -> None:
        if self.on_wait is not None and not self._wait_ready(lambda: True, "플레이어 안내 닫힘"):
            raise PlaybackStartError("플레이어 안내가 닫히지 않아 화면 이동을 중지합니다.")
        self.require_logged_in()
        if _lesson_url_identity(self.page().url) == _lesson_url_identity(url):
            return
        try:
            self.page().goto(url, wait_until="commit", timeout=5_000)
        except PlaywrightTimeoutError:
            pass  # Destination evidence is required even when the request is slow.

    def go_to_lesson_list(self, course_name: str) -> None:
        course_name = self._require_course_name(course_name)
        if self.collect_lessons(course_name):
            self._wait_lesson_list(course_name)
            return
        if self._watch_room and course_name == self._watch_room[0]:
            self._open_watched_destination(self._watch_room[1])
        else:
            self._wait_named_navigation(("목록으로 이동",), "목록으로 이동")
        self._wait_lesson_list(course_name)

    def _check_attendance_lesson(self, lesson: Lesson | None) -> None:
        expected = _lesson_url_identity(lesson.url) if lesson else None
        if expected is not None and _lesson_url_identity(self.page().url) != expected:
            raise StructureChangedError("출석 확인 도중 다른 강의나 목록으로 이동했습니다.")

    def click_attendance_check(
        self, *, timeout_seconds: float | None = None, lesson: Lesson | None = None,
    ) -> None:
        def report(delivered: bool) -> None:
            self.log(
                "학습 상태 확인 버튼 클릭을 전달했습니다. LMS 출석 결과를 읽습니다."
                if delivered else
                "학습 상태 확인 버튼 클릭 응답이 지연되어 전달 여부가 불확실합니다. "
                "화면의 출석 결과를 먼저 확인합니다."
            )

        def click() -> bool:
            self._check_attendance_lesson(lesson)
            return self._click_named(("학습 상태 확인",), timeout_ms=2_000, on_click=report)

        if not self._wait_ready(
            click,
            "학습 상태 확인",
            timeout_seconds=timeout_seconds,
        ):
            raise StructureChangedError("영상 아래의 '학습 상태 확인' 버튼을 찾지 못했습니다.")

    _scope_is_visible = staticmethod(scope_is_visible)

    def _progress_status_regions(self) -> list[str]:
        marker = re.compile(r"학습\s*진행\s*상태", re.IGNORECASE)
        regions: list[str] = []
        for scope in self.scopes():
            try:
                if not self._scope_is_visible(scope):
                    continue
                markers = scope.get_by_text(marker)
                for index in range(min(markers.count(), 20)):
                    locator = markers.nth(index)
                    if not locator.is_visible(timeout=150):
                        continue
                    text = normalize_text(locator.evaluate(READ_PROGRESS_REGION, timeout=750))
                    if text and text not in regions:
                        regions.append(text)
            except PlaywrightError:
                # Replaced/detached frames are retried by wait_for_attendance.
                continue
        return regions

    def progress_status_text(self) -> str:
        regions = self._progress_status_regions()
        return regions[0] if regions else ""

    def attendance_is_confirmed(self) -> bool:
        return self.attendance_reading() == "출석"

    def attendance_reading(self) -> str:
        try:
            regions = self._progress_status_regions()
        except AttributeError:
            # Keep the text-only adapter contract used by parser tests.
            regions = [self.progress_status_text()]
        values = {attendance_value(text) for text in regions}
        if not values:
            return "상태 영역 미확인"
        if len(values) != 1:
            return "서로 다른 상태 표시가 있어 확인 보류"
        return values.pop()

    def wait_for_attendance(self, timeout_seconds: float, *, lesson: Lesson | None = None) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        last_value: str | None = None
        while True:
            self._check_stop()
            try:
                if self.on_wait is not None and self.on_wait():
                    if time.monotonic() >= deadline:
                        return False
                    self._wait_tick(self.page(), 200)
                    continue
                self.require_logged_in()
                self._check_attendance_lesson(lesson)
                value = self.attendance_reading()
                confirmed = value == "출석" and (lesson is None or self.current_lesson_matches(lesson))
            except PlaywrightError:
                value = "화면 갱신 중(다시 확인)"
                confirmed = False
            if value != last_value:
                self.log(f"출석 상태 판독: {value}")
                last_value = value
            if confirmed:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._wait_tick(self.page(), min(500, max(1, int(remaining * 1000))))

    def has_next(self) -> bool:
        return self._has_named(("다음",))

    def has_finish(self) -> bool:
        return self._has_named(("학습종료", "학습 종료"))

    def _has_named(self, labels: Iterable[str]) -> bool:
        return next(iter(self._visible_named_controls(labels)), None) is not None

    def click_next(self, *, timeout_seconds: float | None = None) -> None:
        # The caller knows the expected next lesson and verifies its page via
        # wait_for_current_lesson. Do not sleep/re-click while it is loading.
        self._wait_named_navigation(("다음",), "다음 영상", timeout_seconds=timeout_seconds)

    def click_finish(self, course_name: str, *, wait_for_list: bool = True) -> None:
        course_name = self._require_course_name(course_name)
        self._wait_named_navigation(("학습 종료",), "학습 종료",
                                    timeout_seconds=None if wait_for_list else 8.0)
        if wait_for_list:
            self._wait_lesson_list(course_name)

    def current_lesson_matches(self, lesson: Lesson) -> bool:
        page = self.page()
        destination = _lesson_url_identity(lesson.url)
        # A title or an old iframe must never override a different destination.
        # This also prevents 5-1 in one course matching 5-1 in another course.
        if destination is not None and _lesson_url_identity(page.url) != destination:
            return False

        title = _title_text(lesson.title)
        prefix = LESSON_NUMBER_RE.match(title.lstrip())
        number = ((lesson.week, lesson.sequence_label.casefold())
                  if lesson.week is not None and lesson.sequence_label is not None
                  else (lesson.week, str(lesson.sequence))
                  if lesson.week is not None and lesson.sequence is not None
                  else _display_number(prefix) if prefix else None)
        body = title.lstrip()[prefix.end():].lstrip(" .)") if prefix else title
        body = re.sub(r"\s+", "", body)
        texts = [_title_text(page.title())]
        visible_player = False
        for scope in self.scopes(page):
            self._check_stop()
            # Locator visibility inside a hidden iframe can still be true.
            # Check every embedding element, including nested LCMS frames.
            if not self._scope_is_visible(scope):
                continue
            candidates = scope.locator(
                "h1, h2, h3, [role='heading'], [aria-current='page'], .breadcrumb, .page-title"
            )
            try:
                count = min(candidates.count(), 100)
            except PlaywrightError:
                continue
            for index in range(count):
                candidate = candidates.nth(index)
                try:
                    if not candidate.is_visible(timeout=100):
                        continue
                    texts.append(_title_text(candidate.inner_text(timeout=250)))
                except PlaywrightError:
                    continue
            controls = scope.locator("video, " + PLAY_CONTROL_SELECTOR)
            try:
                if any(controls.nth(index).is_visible(timeout=100)
                       for index in range(min(controls.count(), 40))):
                    visible_player = True
            except PlaywrightError:
                continue

        title_matches = False
        for text in texts:
            numbers = list(LESSON_NUMBER_RE.finditer(text))
            if number is not None:
                leading = LESSON_NUMBER_RE.match(text.lstrip())
                if leading and _display_number(leading) != number:
                    # A SPA can change its address before replacing old DOM.
                    return False
                if not any(_display_number(match) == number for match in numbers):
                    continue
            if body and body in re.sub(r"\s+", "", text):
                title_matches = True
        # Known destination + player works even when LCMS renders its title in
        # an unlabelled DIV. Without an observed URL, require BOTH title and
        # player so a lesson link/heading on the list cannot pass as the player.
        if destination is not None:
            return title_matches or visible_player
        return title_matches and visible_player

    def wait_for_current_lesson(self, lesson: Lesson, timeout_seconds: float | None = None) -> bool:
        stable_since: float | None = None

        def ready() -> bool:
            nonlocal stable_since
            if not self.current_lesson_matches(lesson):
                stable_since = None
                return False
            if stable_since is None:
                stable_since = time.monotonic()
            return time.monotonic() - stable_since >= 0.5

        return self._wait_ready(
            ready,
            "영상 페이지",
            timeout_seconds=timeout_seconds,
        )
