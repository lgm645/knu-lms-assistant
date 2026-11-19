from __future__ import annotations

import threading
import unittest

from playwright.sync_api import Browser, Page, Playwright, sync_playwright

from knu_lms_assistant.errors import PlaybackStartError
from knu_lms_assistant.player import VideoPlayer


FAKE_VIDEO_SCRIPT = r"""
function installPlayingVideo(parent) {
  const video = document.createElement('video');
  video.id = 'lecture-video';
  video.style.cssText =
    'display:block;width:640px;height:360px;background:black';
  Object.defineProperties(video, {
    paused: { get: () => false, configurable: true },
    ended: { get: () => false, configurable: true },
    currentTime: { get: () => 1, configurable: true },
    duration: { get: () => 60, configurable: true },
    readyState: { get: () => 4, configurable: true },
  });
  parent.replaceChildren(video);
}
"""


class _StaticBrowser:
    def __init__(self, page: Page) -> None:
        self._page = page

    def current_page(self) -> Page:
        return self._page


class PlayerStartBrowserTests(unittest.TestCase):
    playwright: Playwright
    browser: Browser
    page: Page

    @classmethod
    def setUpClass(cls) -> None:
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(
                channel="chrome",
                headless=True,
            )
        except Exception as exc:
            cls.playwright.stop()
            raise unittest.SkipTest(
                f"system Chrome headless unavailable: {exc}"
            ) from exc
        cls.page = cls.browser.new_page(viewport={"width": 1000, "height": 700})

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls.playwright.stop()

    def player(self) -> VideoPlayer:
        return VideoPlayer(  # type: ignore[arg-type]
            _StaticBrowser(self.page),
            threading.Event(),
            lambda _message: None,
            lambda _state: None,
        )

    def test_knu_front_overlay_is_clicked_before_video_exists(self) -> None:
        html = (
            """
        <div id="player"
             style="position:relative;width:640px;height:360px;background:#111">
          <div class="vc-front-screen-play-btn"
               style="position:absolute;left:270px;top:130px;
                      width:100px;height:100px"></div>
        </div>
        <script>
        """
            + FAKE_VIDEO_SCRIPT
            + """
        window.overlayClicks = 0;
        document.querySelector('.vc-front-screen-play-btn')
          .addEventListener('click', () => {
            window.overlayClicks += 1;
            setTimeout(
              () => installPlayingVideo(document.querySelector('#player')),
              1200
            );
          });
        </script>
        """
        )
        self.page.set_content(html)

        state = self.player().start(timeout_seconds=6)

        self.assertFalse(state.paused)
        self.assertEqual(self.page.evaluate("window.overlayClicks"), 1)
        self.assertEqual(self.page.locator("#lecture-video").count(), 1)

    def test_generic_canvas_surface_is_clicked_at_its_center(self) -> None:
        html = """
        <div id="shell" style="width:640px;height:360px;background:#111">
          <canvas id="poster" width="640" height="360"
                  style="display:block;width:640px;height:360px"></canvas>
        </div>
        <script>
        __FAKE_VIDEO_SCRIPT__
        window.surfaceClicks = 0;
        document.querySelector('#poster').addEventListener('click', event => {
          const rect = event.currentTarget.getBoundingClientRect();
          const x = event.clientX - rect.left;
          const y = event.clientY - rect.top;
          if (Math.abs(x - rect.width / 2) <= 5 &&
              Math.abs(y - rect.height / 2) <= 5) {
            window.surfaceClicks += 1;
            installPlayingVideo(document.querySelector('#shell'));
          }
        });
        </script>
        """.replace("__FAKE_VIDEO_SCRIPT__", FAKE_VIDEO_SCRIPT)
        self.page.set_content(html)

        state = self.player().start(timeout_seconds=4)

        self.assertFalse(state.paused)
        self.assertEqual(self.page.evaluate("window.surfaceClicks"), 1)
        self.assertEqual(self.page.locator("#lecture-video").count(), 1)

    def test_missing_player_raises_playback_start_error(self) -> None:
        self.page.set_content("<main>강의 플레이어가 아직 없습니다.</main>")

        with self.assertRaises(PlaybackStartError):
            self.player().start(timeout_seconds=0.4)


if __name__ == "__main__":
    unittest.main()
