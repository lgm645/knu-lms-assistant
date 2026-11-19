from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Callable, Protocol
from urllib.parse import urlsplit

from playwright.sync_api import ElementHandle, Frame, Locator, Page

from .browser_session import BrowserSession
from .dom_scope import scope_is_visible
from .errors import OperationStopped, PlaybackStartError, StructureChangedError
from .media_preferences import ensure_media_preferences


PLAY_CONTROL_SELECTOR = ", ".join(
    (
        ".vc-front-screen-play-btn",
        ".vc-front-mixed-play-btn",
        ".vc-front-multi-play-btn",
        ".player-play-btn",
        ".player-restart-btn",
        ".jw-display-icon-container",
        ".jw-icon-display",
        ".jw-icon-playback",
        ".jw-display-icon-rewind",
        ".jw-icon-rewind",
        ".vjs-big-play-button",
        ".plyr__control--overlaid",
        ".mejs__overlay-play",
        ".mejs__overlay-button",
        ".mejs-overlay-play",
        ".mejs-overlay-button",
        ".fp-play",
        ".fp-ui",
    )
)

PLAYER_SURFACE_SELECTOR = ", ".join(
    (
        ".vc-front-screen",
        ".vc-front-mixed",
        ".vc-front-multi",
        ".jwplayer",
        ".video-js",
        ".plyr",
        ".mejs__container",
        ".mejs-container",
        ".flowplayer",
        ".video-player",
        ".player-container",
        "[data-player]",
        "video",
        "canvas",
        "object",
        "embed",
    )
)


# Observe intent, not just `paused`: the LMS can pause on a popup/source change.
# Only trusted input followed by a real pause protects a user-requested pause.
# This never plays, pauses, seeks or replaces the site's media.
PLAYBACK_OBSERVATION_SCRIPT = r"""
(() => {
  const key = '__knuLmsPlaybackObservationV1';
  if (window[key]) return;
  const records = new WeakMap();
  const prepare = video => {
    if (!(video instanceof HTMLVideoElement) || records.has(video)) return;
    records.set(video, { userPaused: video.paused ? null : false, lastPlayingInput: -Infinity });
  };
  const scan = root => {
    prepare(root);
    if (root.querySelectorAll) root.querySelectorAll('video').forEach(prepare);
  };
  Object.defineProperty(window, key, { value: {
    userPaused: video => records.has(video) ? records.get(video).userPaused : null,
  }});
  const input = event => {
    if (!event.isTrusted) return;
    if (event.type === 'keydown' && ![' ', 'Spacebar', 'k', 'K', 'MediaPlayPause'].includes(event.key)) return;
    const target = event.target;
    if (!(target instanceof Element) || target.closest('input,textarea,[contenteditable="true"]')) return;
    const videos = document.querySelectorAll('video');
    const button = target.closest('button,[role="button"]');
    const pauseLabel = button && [button.getAttribute('aria-label'), button.title, button.textContent]
      .some(label => /^(pause|일시\s*정지|재생\s*일시\s*정지)$/i.test((label || '').trim()));
    for (const video of videos) {
      prepare(video);
      const surface = video.closest('.vc-front-screen,.vc-front-mixed,.vc-front-multi,.jwplayer,.video-js,.plyr,.mejs__container,.mejs-container,.flowplayer,.video-player,.player-container,[data-player]');
      const onPlayer = target === video || (surface && surface.contains(target));
      const keyboardOnBody = event.type === 'keydown' &&
        (target === document.body || target === document.documentElement) &&
        videos.length === 1;
      const explicitPause = pauseLabel && videos.length === 1;
      if ((onPlayer || keyboardOnBody || explicitPause) && !video.paused && !video.ended)
        records.get(video).lastPlayingInput = performance.now();
    }
  };
  document.addEventListener('pointerdown', input, true);
  document.addEventListener('keydown', input, true);
  document.addEventListener('pause', event => {
    const video = event.target;
    prepare(video);
    const record = records.get(video);
    if (record && !video.ended)
      record.userPaused = record.userPaused === true ||
        performance.now() - record.lastPlayingInput <= 1000;
  }, true);
  for (const kind of ['play', 'loadstart']) document.addEventListener(kind, event => {
    prepare(event.target);
    const record = records.get(event.target);
    if (record) {
      if (kind === 'play' || record.userPaused !== true) record.userPaused = false;
      record.lastPlayingInput = -Infinity;
    }
  }, true);
  new MutationObserver(records => {
    for (const record of records) record.addedNodes.forEach(scan);
  }).observe(document, { childList: true, subtree: true });
  scan(document);
})();
"""


class StopSignal(Protocol):
    def is_set(self) -> bool: ...


@dataclass(slots=True)
class VideoState:
    current_time: float
    duration: float
    paused: bool
    ended: bool
    playback_rate: float
    ready_state: int
    current_src: str = ""
    visible: bool = True
    # None means intent instrumentation is unavailable: preserve the pause.
    user_paused: bool | None = None

    @property
    def progress_percent(self) -> float:
        if (
            not math.isfinite(self.duration)
            or self.duration <= 0
            or not math.isfinite(self.current_time)
        ):
            return 0.0
        return max(0.0, min(100.0, self.current_time / self.duration * 100.0))


class VideoPlayer:
    """Operate only the visible player and observe natural HTML media state."""

    def __init__(
        self,
        browser: BrowserSession,
        stop_signal: StopSignal,
        log: Callable[[str], None],
        progress: Callable[[VideoState], None],
        *,
        expected_duration_seconds: float | None = None,
        startup_timeout_seconds: float = 120.0,
        main_transition_timeout_seconds: float = 45.0,
        stall_timeout_seconds: float = 300.0,
    ) -> None:
        self.browser = browser
        self.stop_signal = stop_signal
        self.log = log
        self.progress = progress
        self.expected_duration_seconds = (
            expected_duration_seconds
            if expected_duration_seconds is not None
            and math.isfinite(expected_duration_seconds)
            and expected_duration_seconds > 0
            else None
        )
        self.startup_timeout_seconds = self._bounded_timeout(startup_timeout_seconds, 120.0)
        self.main_transition_timeout_seconds = self._bounded_timeout(
            main_transition_timeout_seconds, 45.0,
        )
        self.stall_timeout_seconds = self._bounded_timeout(stall_timeout_seconds, 300.0)
        # Standalone wait_until_ended is observation-only. start() arms initial
        # recovery; monitoring an already playing/paused lecture must not.
        self._main_playback_observed = True
        self._initial_controls: list[ElementHandle] | None = None
        self._main_recovery_attempts = 0
        self._next_recovery_at = 0.0
        self._interruption_recovery_attempts = 0
        self._next_interruption_recovery_at = 0.0

    @staticmethod
    def _bounded_timeout(value: float, fallback: float) -> float:
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return fallback
        return max(0.1, min(600.0, seconds)) if math.isfinite(seconds) else fallback

    def _wait_poll(self, milliseconds: int) -> None:
        try:
            self.browser.current_page().wait_for_timeout(milliseconds)
        except Exception:
            # Navigation can replace a frame/page during a wait. Reacquire
            # it next iteration instead of turning that into a loading error.
            time.sleep(milliseconds / 1000.0)

    def _is_main_video_state(self, state: VideoState) -> bool:
        """Require actual loaded main-media evidence, not an ended intro clip."""
        if (
            not state.visible
            or state.ready_state < 1
            or not math.isfinite(state.duration)
            or state.duration <= 0
        ):
            return False
        # Read currentSrc only: a configured src can already refer to the main
        # lecture while the short loader is still the currently selected media.
        named_main = False
        try:
            named_main = urlsplit(state.current_src).path.rsplit("/", 1)[-1].lower() == "ssmovie.mp4"
        except ValueError:
            pass
        if self.expected_duration_seconds is not None:
            short_lecture = self.expected_duration_seconds <= 2.0
            tolerance = max(0.25 if short_lecture else 2.0,
                            self.expected_duration_seconds * 0.05)
            # A familiar filename cannot override conflicting LMS metadata:
            # a one-second resource is not a listed 34-minute lecture.
            if abs(state.duration - self.expected_duration_seconds) > tolerance:
                return False
            return named_main if short_lecture else state.duration > 2.0
        # Legacy/unknown-length players still must not treat a one-second
        # introduction as completion. The controller supplies the LMS length
        # whenever available, making the normal path stricter than this fallback.
        return named_main or state.duration > 2.0

    def _check_stop(self, *, pause: bool = True) -> None:
        if self.stop_signal.is_set():
            if pause:
                self.pause()
            raise OperationStopped("사용자가 현재 작업을 중지했습니다.")

    def _scopes(self) -> list[Page | Frame]:
        page = self.browser.current_page()
        result: list[Page | Frame] = [page]
        for frame in page.frames:
            try:
                if frame != page.main_frame and scope_is_visible(frame):
                    result.append(frame)
            except Exception:
                continue
        return result

    def _ensure_playback_observation(self) -> None:
        try:
            scopes = self._scopes()
        except Exception:
            return
        for scope in scopes:
            try:
                scope.evaluate(PLAYBACK_OBSERVATION_SCRIPT)
            except Exception:
                # A navigating frame is retried on the next polling iteration.
                continue

    def _video(self) -> Locator | None:
        best: Locator | None = None
        best_area = -1.0
        best_is_main = False
        hidden_fallback: Locator | None = None
        hidden_score = (-1, -1)
        for scope in self._scopes():
            videos = scope.locator("video")
            try:
                count = min(videos.count(), 10)
            except Exception:
                continue
            for index in range(count):
                candidate = videos.nth(index)
                try:
                    media = candidate.evaluate(
                        """
                        element => ({
                          connected: Boolean(element.isConnected),
                          hasSource: Boolean(
                            element.currentSrc || element.src ||
                            element.querySelector('source[src]')
                          ),
                          readyState: Number(element.readyState || 0),
                        })
                        """
                    )
                    if not media["connected"]:
                        continue
                    if candidate.is_visible(timeout=100):
                        box = candidate.bounding_box(timeout=300)
                        if box is not None:
                            area = max(0.0, float(box["width"])) * max(
                                0.0,
                                float(box["height"]),
                            )
                            is_main = self._is_main_video_state(self._read(candidate))
                            if (is_main, area) > (best_is_main, best_area):
                                best = candidate
                                best_area = area
                                best_is_main = is_main
                    elif media["hasSource"] or int(media["readyState"]) > 0:
                        score = (int(bool(media["hasSource"])), int(media["readyState"]))
                        if score > hidden_score:
                            hidden_fallback = candidate
                            hidden_score = score
                except Exception:
                    continue
        return best or hidden_fallback

    @staticmethod
    def _read(video: Locator) -> VideoState:
        raw = video.evaluate(
            """
            element => ({
              currentTime: Number(element.currentTime || 0),
              duration: Number(element.duration || 0),
              paused: Boolean(element.paused),
              ended: Boolean(element.ended),
              playbackRate: Number(element.playbackRate || 1),
              readyState: Number(element.readyState || 0),
              currentSrc: String(element.currentSrc || ''),
              userPaused: window.__knuLmsPlaybackObservationV1?.userPaused(element) ?? null,
              visible: (() => {
                const rect = element.getBoundingClientRect();
                const style = getComputedStyle(element);
                return element.isConnected && rect.width > 0 && rect.height > 0 &&
                  style.display !== 'none' && style.visibility !== 'hidden';
              })(),
            })
            """
        )
        return VideoState(
            current_time=float(raw["currentTime"]),
            duration=float(raw["duration"]),
            paused=bool(raw["paused"]),
            ended=bool(raw["ended"]),
            playback_rate=float(raw["playbackRate"]),
            ready_state=int(raw["readyState"]),
            current_src=str(raw.get("currentSrc") or ""),
            visible=bool(raw.get("visible", True)),
            user_paused=(bool(raw["userPaused"]) if raw.get("userPaused") is not None else None),
        )

    def wait_until_available(self, timeout_seconds: float | None = None) -> Locator:
        timeout = self.startup_timeout_seconds if timeout_seconds is None else self._bounded_timeout(
            timeout_seconds, self.startup_timeout_seconds,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._check_stop()
            video = self._video()
            if video is not None:
                return video
            self._wait_poll(500)
        raise StructureChangedError(
            "강의 페이지 또는 내부 프레임에서 영상 플레이어를 찾지 못했습니다."
        )

    def _click_play_control(self) -> bool:
        name_pattern = re.compile(
            r"^\s*(?:동영상\s*)?(?:재생(?:하기)?|다시\s*재생|재시작|play|replay)"
            r"(?:\s*(?:버튼|video))?\s*$",
            re.IGNORECASE,
        )
        for scope in self._scopes():
            candidates = [
                scope.get_by_role("button", name=name_pattern),
                scope.locator(PLAY_CONTROL_SELECTOR),
            ]
            for candidates_for_scope in candidates:
                try:
                    count = min(candidates_for_scope.count(), 10)
                except Exception:
                    continue
                for index in range(count):
                    button = candidates_for_scope.nth(index)
                    try:
                        if button.is_visible(timeout=150):
                            button.scroll_into_view_if_needed(timeout=1_000)
                            button.click(timeout=3_000)
                            return True
                    except Exception:
                        continue
        return False

    def _click_player_surface(self) -> bool:
        """Click the center of a known player surface with real browser input."""

        page = self.browser.current_page()
        best_box: dict[str, float] | None = None
        best_area = -1.0
        for scope in self._scopes():
            surfaces = scope.locator(PLAYER_SURFACE_SELECTOR)
            try:
                count = min(surfaces.count(), 20)
            except Exception:
                continue
            for index in range(count):
                surface = surfaces.nth(index)
                try:
                    if not surface.is_visible(timeout=100):
                        continue
                    surface.scroll_into_view_if_needed(timeout=1_000)
                    box = surface.bounding_box(timeout=300)
                    if box is None:
                        continue
                    width = max(0.0, float(box["width"]))
                    height = max(0.0, float(box["height"]))
                    # Do not turn small icons or unrelated page canvases into
                    # generic click targets. Real lecture players are larger.
                    if width < 240 or height < 135:
                        continue
                    area = width * height
                    if area > best_area:
                        best_box = {
                            "x": float(box["x"]),
                            "y": float(box["y"]),
                            "width": width,
                            "height": height,
                        }
                        best_area = area
                except Exception:
                    continue
        if best_box is None:
            return False
        try:
            page.mouse.click(
                best_box["x"] + best_box["width"] / 2,
                best_box["y"] + best_box["height"] / 2,
            )
            return True
        except Exception:
            return False

    @staticmethod
    def _force_one_x(video: Locator) -> None:
        # This changes only playback speed. It never advances the media time
        # and deliberately does not call HTMLMediaElement.play().
        video.evaluate(
            "element => { element.defaultPlaybackRate = 1; element.playbackRate = 1; }"
        )

    def _download_play_controls(self) -> list[Locator]:
        # Download recovery uses explicit controls only, never a coordinate
        # click on a player surface or a rewind/seek control.
        selector = ", ".join(
            part.strip() for part in PLAY_CONTROL_SELECTOR.split(",")
            if part.strip() not in {
                ".fp-ui", ".jw-icon-rewind", ".jw-display-icon-rewind",
                ".player-restart-btn",
            }
        )
        name = re.compile(r"^\s*(?:동영상\s*)?(?:재생(?:하기)?|play)(?:\s*(?:버튼|video))?\s*$", re.I)
        controls: list[Locator] = []
        try:
            scopes = self._scopes()
        except Exception:
            return controls
        for scope in scopes:
            try:
                groups = (scope.get_by_role("button", name=name), scope.locator(selector))
            except Exception:
                continue  # The document can be replaced during discovery.
            for matches in groups:
                try:
                    controls.extend(matches.nth(i) for i in range(min(matches.count(), 12)))
                except Exception:
                    continue
        return controls

    def download_launch_controls(self) -> list[ElementHandle]:
        """Remember visible loader controls so recovery cannot replay them."""
        handles: list[ElementHandle] = []
        for control in self._download_play_controls():
            try:
                if control.is_visible():
                    handle = control.element_handle(timeout=300)
                    if handle is not None:
                        handles.append(handle)
            except Exception:
                continue
        return handles

    def launch_download(self) -> str:
        """One initial UI action, then return to request/popup observation.

        Downloading needs an observed, selected main request, not a playing
        video. Never block the network observer waiting for natural playback.
        This is deliberately separate from watch-mode start().
        """
        self._check_stop(pause=False)
        ensure_media_preferences(self.browser.current_page())
        self._ensure_playback_observation()
        video = self._video()
        if video is not None:
            state = self._read(video)
            if self._is_main_video_state(state):
                return "main_ready"
            if state.ended:
                return "loader_ended"
            if not state.paused:
                return "loader_playing"
        if self._click_play_control() or self._click_player_surface():
            return "clicked"
        return "no_control"

    def prepare_download_step(
        self, initial_controls: list[ElementHandle] | None, *, allow_click: bool,
        start_paused_main: bool = False,
    ) -> str:
        """One bounded main-transition step through explicit play controls.

        A configured source is only evidence for a UI click, NEVER authority
        to download it. The downloader still requires an observed request and
        a matching selected currentSrc before it can save any bytes.
        Watching can opt into starting a loaded-but-paused main source, but
        never overrides a pause attributed to trusted user input.
        """
        self._check_stop(pause=False)
        video = self._video()
        if video is None:
            return "no_video"
        try:
            state = self._read(video)
            if start_paused_main and state.user_paused is True:
                return "manual_pause"
            main_waiting = (start_paused_main and self._is_main_video_state(state)
                            and state.paused and not state.ended)
            if self._is_main_video_state(state) and not main_waiting:
                return "main_ready"
            if not state.paused and not state.ended:
                return "loader_playing"
            waiting = "loader_ended" if state.ended else "paused"
            if not allow_click:
                return waiting
            queued_main_script = '''element => {
                const sources = [element.src, ...Array.from(
                    element.querySelectorAll('source[src]'), item => item.src)];
                return sources.some(source => {
                    if (!source) return false;
                    try {
                        const url = new URL(source, document.baseURI);
                        return url.protocol === 'https:' &&
                            decodeURIComponent(url.pathname).toLowerCase().endsWith('.mp4') &&
                            (source !== element.currentSrc ||
                             (element.readyState === 0 && !element.ended));
                    } catch (_) { return false; }
                });
            }'''
            queued_main = video.evaluate(queued_main_script)
        except Exception:
            return "unavailable"
        for control in self._download_play_controls():
            try:
                if not control.is_visible() or not control.is_enabled():
                    continue
                needs_main_evidence = initial_controls is None
                for handle in initial_controls or []:
                    try:
                        if control.evaluate('(element, previous) => element === previous', handle):
                            needs_main_evidence = True
                            break
                    except Exception:
                        continue  # A detached/other-frame handle is not this control.
                if needs_main_evidence and not queued_main and not main_waiting:
                    continue
                # Discovery/visibility checks pump browser events. Never toggle
                # media which started naturally while the control was found.
                state = self._read(video)
                if start_paused_main and state.user_paused is True:
                    return "manual_pause"
                main_waiting = (start_paused_main and self._is_main_video_state(state)
                                and state.paused and not state.ended)
                if self._is_main_video_state(state) and not main_waiting:
                    return "main_ready"
                if not state.paused and not state.ended:
                    return "loader_playing"
                ensure_media_preferences(self.browser.current_page())
                self._force_one_x(video)
                self._check_stop(pause=False)
                if needs_main_evidence and not main_waiting and not video.evaluate(queued_main_script):
                    return waiting
                # Preference initialization may also let natural playback start.
                state = self._read(video)
                if start_paused_main and state.user_paused is True:
                    return "manual_pause"
                main_waiting = (start_paused_main and self._is_main_video_state(state)
                                and state.paused and not state.ended)
                if self._is_main_video_state(state) and not main_waiting:
                    return "main_ready"
                if not state.paused and not state.ended:
                    return "loader_playing"
                control.click(trial=True, timeout=750)
                # Trial input also pumps autoplay events. Recheck before the
                # actual click so recovery never pauses a naturally started clip.
                state = self._read(video)
                if start_paused_main and state.user_paused is True:
                    return "manual_pause"
                if not state.paused and not state.ended:
                    return "main_ready" if self._is_main_video_state(state) else "loader_playing"
                if self._is_main_video_state(state) and (state.ended or not start_paused_main):
                    return "main_ready"
                if needs_main_evidence and not self._is_main_video_state(state) and not video.evaluate(queued_main_script):
                    return waiting
                control.click(timeout=1_000)
                return "clicked"
            except OperationStopped:
                raise
            except Exception:
                # A newly opened overlay must not be clicked through. Let the
                # outer prompt loop see it; never fall back to a surface click.
                return "blocked"
        return waiting

    def start(
        self,
        *,
        replay_if_ended: bool = True,
        timeout_seconds: float | None = None,
        on_wait: Callable[[], object] | None = None,
    ) -> VideoState:
        """Start natural playback through visible controls or player surfaces.

        Some KNU players do not create their video element until the
        front-screen play overlay is clicked. Therefore this method polls for
        both the media element and the visible launch controls. All clicks use
        Playwright's real input path; this method never invokes video.play()
        or changes currentTime.
        """

        # With a dialog handler, the caller owns stop cleanup so an unknown
        # native confirmation cannot block pause()/DOM calls on cancellation.
        self._check_stop(pause=on_wait is None)
        if on_wait is not None:
            on_wait()
        ensure_media_preferences(self.browser.current_page())
        self._ensure_playback_observation()
        self._main_playback_observed = False
        self._main_recovery_attempts = 0
        self._next_recovery_at = 0.0
        self._interruption_recovery_attempts = 0
        self._next_interruption_recovery_at = 0.0
        self.release_transition_controls()
        try:
            self._initial_controls = self.download_launch_controls()
        except Exception:
            self._initial_controls = None
        timeout = self.startup_timeout_seconds if timeout_seconds is None else self._bounded_timeout(
            timeout_seconds, self.startup_timeout_seconds,
        )
        deadline = time.monotonic() + timeout
        next_click_at = 0.0
        launch_clicked = False
        last_state: VideoState | None = None
        stopped_since: float | None = None

        while time.monotonic() < deadline:
            self._check_stop(pause=on_wait is None)
            if on_wait is not None and on_wait():
                # An already confirmed popup can still cover the controls.
                # Let it close before trying any play/surface click.
                self._wait_poll(200)
                stopped_since = None
                continue
            self._ensure_playback_observation()
            video = self._video()
            loading_ended = False
            if video is not None:
                try:
                    self._force_one_x(video)
                    state = self._read(video)
                    last_state = state
                    is_main = self._is_main_video_state(state)
                    loading_ended = state.ended and not is_main
                    if state.ended and not replay_if_ended and is_main:
                        return state
                    if not state.paused and not state.ended:
                        if is_main:
                            self._main_playback_observed = True
                            self.log("1배속 재생을 시작했습니다. 기본은 무음이며 소리는 플레이어에서 켤 수 있습니다.")
                        else:
                            self.log("초기 로딩 영상을 무음으로 재생했습니다. 본영상 전환을 기다립니다.")
                        return state
                except Exception:
                    # Lazy players can replace the element while their launch
                    # animation runs. Reacquire it on the next poll.
                    pass

            now = time.monotonic()
            if (launch_clicked or loading_ended) and last_state is not None and last_state.paused:
                if stopped_since is None:
                    stopped_since = now
                if now - stopped_since >= 1.0 and self._recover_main_launch():
                    self._wait_poll(250)
                    continue
            else:
                stopped_since = None
            # Replaying an ended loader restarts the site's initialization and
            # can recreate the same popup indefinitely. Keep handling prompts
            # while waiting for the site's normal main-source transition.
            if not launch_clicked and not loading_ended and now >= next_click_at:
                clicked = self._click_play_control()
                if not clicked:
                    clicked = self._click_player_surface()
                if clicked:
                    # Successful input can start asynchronous loading while
                    # paused/readyState=0 remains visible. Repeating it can
                    # toggle pause or restart initialization on a slow link.
                    launch_clicked = True
                else:
                    next_click_at = now + 0.75

            self._wait_poll(200)

        detail = "영상 요소를 찾지 못했습니다."
        if last_state is not None:
            detail = (
                "초기 로딩 이후 본영상으로 전환되지 않았습니다."
                if not self._is_main_video_state(last_state)
                else "영상이 계속 일시정지 상태입니다."
            )
        raise PlaybackStartError(
            f"재생 준비 제한시간({timeout:g}초) 동안 기다렸지만 재생을 확인하지 못했습니다. {detail}"
        )

    def wait_until_ended(
        self, *, on_wait: Callable[[], object] | None = None
    ) -> VideoState:
        try:
            return self._wait_until_ended(on_wait=on_wait)
        finally:
            self.release_transition_controls()

    def release_transition_controls(self) -> None:
        for handle in self._initial_controls or []:
            try:
                handle.dispose()
            except Exception:
                pass
        self._initial_controls = None

    def _wait_until_ended(
        self, *, on_wait: Callable[[], object] | None = None
    ) -> VideoState:
        last_report = 0.0
        pause_reported = False
        ended_since: float | None = None
        ended_signature: tuple[str, float, float] | None = None
        main_wait_since: float | None = time.monotonic()
        main_wait_reported = False
        stopped_since: float | None = None
        interruption_stopped_since: float | None = None
        stalled_since: float | None = None
        stalled_reported = False
        previous_position: tuple[str, float] | None = None

        def wait_for_ready(detail: str, milliseconds: int = 500) -> None:
            nonlocal main_wait_since, main_wait_reported, ended_since, ended_signature
            now = time.monotonic()
            if main_wait_since is None:
                main_wait_since = now
            ended_since = None
            ended_signature = None
            if not main_wait_reported:
                self.log("플레이어 준비와 본영상 전환을 기다립니다. 로딩 중에는 완료로 처리하지 않습니다.")
                main_wait_reported = True
            # Missing frames, loaders and stacked prompts share one budget.
            # Alternating between transient states cannot renew the deadline.
            if now - main_wait_since >= self.main_transition_timeout_seconds:
                raise PlaybackStartError(
                    f"재생 준비 제한시간({self.main_transition_timeout_seconds:g}초)을 초과했습니다. "
                    f"{detail} 현재 차시에 머무릅니다. 네트워크와 플레이어 안내를 확인해 주세요."
                )
            self._wait_poll(milliseconds)

        while True:
            self._check_stop(pause=on_wait is None)
            if on_wait is not None and on_wait():
                # A pending popup can cover a stale, ended loader or lecture.
                # Do not accept that underlying state as natural completion.
                wait_for_ready("플레이어의 팝업 처리가 끝나지 않았습니다.", 200)
                stopped_since = None
                interruption_stopped_since = None
                continue
            self._ensure_playback_observation()
            video = self._video()
            if video is None:
                wait_for_ready("영상 플레이어가 아직 준비되지 않았습니다.")
                continue
            try:
                state = self._read(video)
            except Exception:
                wait_for_ready("본영상 재생 정보를 아직 읽지 못했습니다.")
                continue

            if state.playback_rate > 1.001:
                video.evaluate("element => { element.playbackRate = 1; }")
                self.log("출석 인정 조건에 맞게 재생속도를 1배속으로 되돌렸습니다.")
                state.playback_rate = 1.0

            now = time.monotonic()
            is_main = self._is_main_video_state(state)
            if is_main and not state.paused and not state.ended:
                self._main_playback_observed = True
            # The launch button may start only the short intro. A second,
            # explicit main control is sometimes required after the prompt or
            # source replacement. Recover ONLY before main playback has ever
            # been observed. A later site pause uses its own timer and is
            # recovered only when observed input rules out a user's pause.
            if not self._main_playback_observed and state.paused and not (is_main and state.ended):
                if stopped_since is None:
                    stopped_since = now
                if now - stopped_since >= 1.0 and self._recover_main_launch():
                    self._wait_poll(250)
                    continue
            else:
                stopped_since = None
            if (self._main_playback_observed and is_main and state.paused and not state.ended
                    and state.user_paused is False):
                if interruption_stopped_since is None:
                    interruption_stopped_since = now
                if now - interruption_stopped_since >= 2.0 and self._recover_interrupted_playback():
                    self._wait_poll(250)
                    continue
            else:
                interruption_stopped_since = None
            if not is_main:
                wait_for_ready("초기 로딩 이후 본영상으로 전환되지 않았습니다.")
                continue
            if state.paused and not state.ended and not self._main_playback_observed:
                wait_for_ready("본영상 재생 버튼 처리 후 실제 재생 시작을 확인하지 못했습니다.")
                continue
            if main_wait_reported:
                self.log("본영상 재생 정보를 확인했습니다.")
                main_wait_reported = False
            main_wait_since = None
            # No data is ever advanced to escape a stall. User-requested (or
            # uninstrumented) pauses remain observation-only with no deadline.
            manual_pause = state.paused and state.user_paused is not False
            position = (state.current_src, state.current_time)
            progressing = (previous_position is None or position[0] != previous_position[0]
                           or abs(position[1] - previous_position[1]) > 0.05)
            if state.ended or manual_pause or progressing:
                stalled_since = None
                stalled_reported = False
                previous_position = position
            elif stalled_since is None:
                stalled_since = now
            if stalled_since is not None:
                if not stalled_reported and now - stalled_since >= 15.0:
                    self.log("본영상 재생 위치가 진행되지 않습니다. 네트워크 로딩과 플레이어 상태를 기다립니다.")
                    stalled_reported = True
                if now - stalled_since >= self.stall_timeout_seconds:
                    raise PlaybackStartError(
                        f"본영상 재생 위치가 {self.stall_timeout_seconds:g}초 동안 진행되지 않았습니다. "
                        "완료로 처리하거나 다음 차시로 건너뛰지 않고 현재 화면에서 중지합니다. "
                        "네트워크와 플레이어 상태를 확인해 주세요."
                    )
            if now - last_report >= 2.0:
                self.progress(state)
                last_report = now

            if state.ended:
                # The loader can end just before a resume dialog or a new
                # media source appears. Continue polling through that boundary.
                signature = (state.current_src, state.current_time, state.duration)
                if ended_signature != signature:
                    ended_signature = signature
                    ended_since = now
                elif ended_since is not None and now - ended_since >= 1.0:
                    self.progress(state)
                    self.log("영상의 자연 재생 종료를 확인했습니다.")
                    return state
            else:
                ended_signature = None
                ended_since = None

            if state.paused and not state.ended and state.current_time > 0:
                if not pause_reported:
                    self.log(
                        "영상이 일시정지되었습니다. 사용자가 다시 재생할 때까지 기다립니다."
                        if state.user_paused is not False else
                        "플레이어가 일시정지 상태입니다. 사용자 일시정지 입력 없이 멈춘 본영상의 재생을 확인합니다."
                    )
                    pause_reported = True
            else:
                pause_reported = False
            self._wait_poll(750)

    def _recover_main_launch(self) -> bool:
        # start() and monitoring share one attempt budget. Never replay an
        # ended main/old loader or apply a coordinate click during recovery.
        now = time.monotonic()
        if (self._main_playback_observed or self._main_recovery_attempts >= 2
                or now < self._next_recovery_at):
            return False
        outcome = self.prepare_download_step(
            self._initial_controls, allow_click=True, start_paused_main=True,
        )
        if outcome != "clicked":
            return False
        self._main_recovery_attempts += 1
        self._next_recovery_at = time.monotonic() + 2.0
        self.log("초기 로딩 뒤 본영상 재생 버튼을 눌렀습니다. 실제 재생 시작을 확인합니다.")
        return True

    def _recover_interrupted_playback(self) -> bool:
        now = time.monotonic()
        if (self._interruption_recovery_attempts >= 2 or
                now < self._next_interruption_recovery_at):
            return False
        outcome = self.prepare_download_step(
            self._initial_controls, allow_click=True, start_paused_main=True,
        )
        if outcome != "clicked":
            return False
        self._interruption_recovery_attempts += 1
        self._next_interruption_recovery_at = time.monotonic() + 10.0
        self.log("사용자 일시정지 입력 없이 멈춘 본영상의 재생 버튼을 눌렀습니다. 실제 재생을 확인합니다.")
        return True

    def pause(self) -> None:
        video = self._video()
        if video is None:
            return
        try:
            video.evaluate("element => element.pause()")
        except Exception:
            pass
