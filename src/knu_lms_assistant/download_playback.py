from __future__ import annotations

import time
from typing import Callable

from playwright.sync_api import ElementHandle

from .player import VideoPlayer
from .resume_prompt import ResumePromptHandler


class DownloadPlaybackPreparation:
    """Bridge loader -> prompts -> main request without replaying the loader.

    Watch mode does not use this helper. Each poll returns to the request
    observer. Both popup and popup-free loader transitions can arm a bounded
    explicit play click, without replaying the original loader.
    """

    SETTLE_SECONDS = 2.0
    INITIAL_RETRY_SECONDS = 8.0
    MAX_ATTEMPTS = 2

    def __init__(
        self, player: VideoPlayer, prompts: ResumePromptHandler,
        log: Callable[[str], None],
    ) -> None:
        self.player = player
        self.prompts = prompts
        self.log = log
        self._initial_controls: list[ElementHandle] = []
        self._baseline_known = False
        # A job-wide handler must not apply the previous lesson's popup count
        # to this player's launch/recovery decisions.
        self._prompt_baseline = prompts.handled_prompt_count
        self._seen_prompts = 0
        self._attempted_prompt = 0
        self._attempts = 0
        self._next_attempt_at = 0.0
        self._initial_retry_at = 0.0
        self._starting = False
        self._last_status = "waiting"
        self._launch_attempted = False
        self._initial_input = False
        self._initial_retried = False
        self._loader_seen = False
        self._loader_reported = False

    def __enter__(self) -> DownloadPlaybackPreparation:
        return self

    def __exit__(self, *_exception: object) -> None:
        for handle in self._initial_controls:
            try:
                handle.dispose()
            except Exception:
                pass
        self._initial_controls.clear()

    def start(self, *, timeout_seconds: float) -> None:
        # Autoplay may have already reached a resume prompt before the first
        # nudge. An ended loader must not be fed back into player.start().
        if self.prompts.handled_prompt_count > self._prompt_baseline:
            self.handle_pending()
            return
        if not self._baseline_known:
            self._initial_controls.extend(self.player.download_launch_controls())
            self._baseline_known = True
        self._starting = True
        try:
            # timeout_seconds belongs to the observer's total budget. A
            # synchronous player.start() here can hide a captured main request
            # behind a 120-second playback wait.
            self._launch_attempted = True
            self._last_status = self.player.launch_download()
            self._record_launch()
        finally:
            self._starting = False

    def handle_pending(self) -> bool:
        pending = self.prompts.handle_pending()
        count = self.prompts.handled_prompt_count - self._prompt_baseline
        now = time.monotonic()
        if not pending and count == 0 and not self._baseline_known:
            # Autoplay can finish its loader before observe() calls nudge().
            # Remember its original controls while still before any choice.
            self._initial_controls.extend(self.player.download_launch_controls())
            self._baseline_known = True
        if count != self._seen_prompts:
            self._seen_prompts = count
            self._next_attempt_at = now + self.SETTLE_SECONDS
        if pending:
            self._last_status = "popup"
            # Count a quiet interval only AFTER the entire visible stack closes.
            self._next_attempt_at = now + self.SETTLE_SECONDS
            return True
        if self._starting:
            return False
        allowed = (
            (count > self._attempted_prompt or (count == 0 and self._launch_attempted))
            and self._attempts < self.MAX_ATTEMPTS
            and now >= self._next_attempt_at
        )
        status = self.player.prepare_download_step(
            self._initial_controls if self._baseline_known else None,
            allow_click=allowed,
        )
        self._last_status = status
        if status in {"loader_playing", "loader_ended", "main_ready"}:
            self._loader_seen = True
        if status == "loader_playing" and not self._loader_reported:
            self._loader_reported = True
            self.log("초기 로딩 영상을 무음으로 재생했습니다. 본영상 전환을 기다립니다.")
        if (status in {"no_video", "paused"} and count == 0
                and self._launch_attempted and not self._initial_input
                and now >= self._next_attempt_at and self._attempts < self.MAX_ATTEMPTS):
            # A lazy player may create its video only after its launch button.
            # Retry discovery until an input or a running player is observed.
            self._last_status = self.player.launch_download()
            self._record_launch()
            return self._last_status == "clicked"
        if (status in {"no_video", "paused"} and count == 0 and self._initial_input
                and not self._loader_seen and not self._initial_retried
                and now >= self._initial_retry_at):
            self._initial_retried = True
            self._last_status = self.player.launch_download(retry_unstarted=True)
            if self._last_status == "clicked":
                self.log("첫 입력 후 영상이 시작되지 않아 재생 버튼을 한 번 더 눌렀습니다.")
                return True
        if status in {"clicked", "blocked"}:
            self._attempted_prompt = count
            self._attempts += 1
            self._next_attempt_at = time.monotonic() + self.SETTLE_SECONDS
            if status == "clicked":
                self.log(
                    "본영상 전환 중 재생 대기 상태여서 "
                    f"명시적 재생 버튼을 눌렀습니다 ({self._attempts}/{self.MAX_ATTEMPTS})."
                )
                return True
        return False

    def _record_launch(self) -> None:
        self._loader_seen = self._last_status in {"loader_playing", "loader_ended", "main_ready"}
        self._initial_input = self._last_status == "clicked" or self._loader_seen
        now = time.monotonic()
        self._next_attempt_at = now + self.SETTLE_SECONDS
        self._initial_retry_at = now + self.INITIAL_RETRY_SECONDS

    def describe(self) -> str:
        # Fixed labels only: no URLs, page HTML, headers, cookies or prompt text.
        labels = {
            "waiting": "준비 중", "popup": "팝업 처리/닫힘 대기",
            "no_video": "영상 요소 없음", "unavailable": "영상 상태 읽기 실패",
            "main_ready": "본영상이 로드됨", "loader_playing": "로딩 영상 재생 중",
            "loader_ended": "로딩 영상 종료, 후속 재생 대기",
            "paused": "영상 일시정지/재생 대기", "clicked": "후속 재생 버튼 클릭 후 대기",
            "blocked": "후속 재생 버튼 클릭이 차단됨",
            "no_control": "초기 재생 버튼 준비 중",
        }
        return (
            "다운로드 준비 진단: " + labels.get(self._last_status, "상태 확인 중")
            + f" / 처리한 팝업 {self._seen_prompts}개 / 후속 재생 시도 {self._attempts}회"
            + (" / 최초 재생 재확인 1회." if self._initial_retried else ".")
        )
