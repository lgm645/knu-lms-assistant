from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from playwright.sync_api import BrowserContext, Page, Playwright, sync_playwright

from .errors import LmsAssistantError
from .media_preferences import ensure_media_preferences, install_media_preferences


class BrowserSession:
    """Own a Playwright persistent context on exactly one worker thread."""

    def __init__(
        self,
        profile_dir: Path,
        logger: logging.Logger,
        on_page: Callable[[Page], None] | None = None,
    ) -> None:
        self.profile_dir = profile_dir
        self.logger = logger
        self._on_page_callback = on_page
        self._playwright: Playwright | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.lms_hosts: set[str] = {"canvas.knu.ac.kr"}
        self._pending_pages: list[Page] = []

    @property
    def started(self) -> bool:
        return self.context is not None

    def start(self) -> Page:
        if self.context is not None:
            try:
                return self.current_page()
            except Exception:
                self.context = None
                self.page = None

        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = sync_playwright().start()
        try:
            self.context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                channel="chrome",
                headless=False,
                chromium_sandbox=True,
                no_viewport=True,
                args=["--start-maximized"],
                ignore_default_args=["--mute-audio"],
                accept_downloads=True,
            )
        except Exception as exc:
            self._playwright.stop()
            self._playwright = None
            message = str(exc).lower()
            if "processsingleton" in message or "profile" in message or "lock" in message:
                raise LmsAssistantError(
                    "KNU 강의 도우미용 Chrome이 이미 실행 중입니다. 그 창을 닫고 다시 시도해 주세요."
                ) from exc
            raise LmsAssistantError(
                "Chrome을 시작하지 못했습니다. Chrome 설치 상태를 확인해 주세요."
            ) from exc

        context = self.context
        context.set_default_timeout(5_000)
        context.set_default_navigation_timeout(30_000)
        install_media_preferences(context)
        context.on("page", self._handle_page)
        context.on(
            "close",
            lambda closed_context=context: self._handle_context_close(closed_context),
        )
        pages = [item for item in context.pages if not item.is_closed()]
        self.page = pages[-1] if pages else context.new_page()
        self._handle_page(self.page)
        self.logger.info("Dedicated Chrome profile started")
        return self.page

    def _handle_page(self, page: Page) -> None:
        ensure_media_preferences(page)
        # SSO popups first report about:blank. Keep the current useful tab
        # until a new page has navigated; actual media popups remain supported.
        self._pending_pages.append(page)
        if not self._is_auxiliary_page(page):
            self.page = page
            self._pending_pages.remove(page)
        if self._on_page_callback:
            self._on_page_callback(page)

    def configure_lms_url(self, base_url: str) -> None:
        host = urlsplit(base_url).hostname
        if host:
            self.lms_hosts.add(host.casefold())

    @staticmethod
    def _is_auxiliary_page(page: Page) -> bool:
        try:
            url = str(page.url).casefold()
            parsed = urlsplit(url)
            auth_host = any(
                part in {"sso", "login", "auth", "signin"}
                for part in (parsed.hostname or "").split(".")
            )
            return (
                url in ("", "about:blank")
                or parsed.scheme not in ("http", "https")
                or any(token in url for token in ("/login", "xn-sso", "/sso/"))
                or auth_host
            )
        except Exception:
            return True

    def current_lms_page(self) -> Page:
        """Select Canvas for a new course operation, not an SSO/media popup."""
        current = self.current_page()
        try:
            pages = list(self.context.pages) if self.context is not None else [current]
        except Exception:
            return current
        for candidate in reversed(pages):
            try:
                if candidate.is_closed() or self._is_auxiliary_page(candidate):
                    continue
                if (urlsplit(candidate.url).hostname or "").casefold() in self.lms_hosts:
                    self.page = candidate
                    return candidate
            except Exception:
                continue
        return current

    def _handle_context_close(self, closed_context: BrowserContext | None) -> None:
        if closed_context is self.context:
            self.context = None
            self.page = None
            self._pending_pages.clear()
            self.logger.info("Dedicated Chrome profile was closed by the user")

    def current_page(self) -> Page:
        if self.context is None:
            return self.start()
        try:
            available = []
            for page in self.context.pages:
                try:
                    if not page.is_closed():
                        available.append(page)
                except Exception:
                    continue
        except Exception:
            self.context = None
            self.page = None
            return self.start()
        remaining_pending = []
        for page in self._pending_pages:
            if page not in available:
                continue
            if self._is_auxiliary_page(page):
                remaining_pending.append(page)
            else:
                self.page = page
        self._pending_pages = remaining_pending
        if self.page in available and not self._is_auxiliary_page(self.page):
            return self.page  # type: ignore[return-value]
        useful = [page for page in available if not self._is_auxiliary_page(page)]
        if useful:
            self.page = useful[-1]
            return self.page
        if self.page in available:
            return self.page  # type: ignore[return-value]
        if available:
            self.page = available[-1]
            return self.page
        self.page = self.context.new_page()
        return self.page

    def close(self) -> None:
        context, playwright = self.context, self._playwright
        self.context = None
        self.page = None
        self._playwright = None
        self._pending_pages.clear()
        try:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
        finally:
            if playwright is not None:
                playwright.stop()
        self.logger.info("Dedicated Chrome profile stopped")
