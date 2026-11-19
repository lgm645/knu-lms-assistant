from __future__ import annotations

from playwright.sync_api import BrowserContext, Page


# This changes only the initial sound preference. The site still owns when
# playback begins, its source and its playback position. In particular, no
# browser-wide --mute-audio flag is used: the normal player mute button works.
INITIAL_MUTE_SCRIPT = r"""
(() => {
  const installationKey = '__knuLmsInitialMediaMuteV2';
  if (window[installationKey]) return;
  Object.defineProperty(window, installationKey, { value: true });

  const prepared = new WeakSet();
  const startedSources = new WeakMap();
  const sourceKey = media => media.getAttribute('src') ||
    Array.from(media.querySelectorAll('source[src]'), source => source.src).join('\n') ||
    media.currentSrc || '';
  const prepare = media => {
    if (!(media instanceof HTMLMediaElement) || prepared.has(media)) return;
    prepared.add(media);
    media.defaultMuted = true;
    media.muted = true;
  };
  const beforeFirstPlay = media => {
    if (!(media instanceof HTMLMediaElement)) return;
    const source = sourceKey(media);
    if (startedSources.has(media) && startedSources.get(media) === source) return;
    prepare(media);
    // Some player libraries restore their saved sound setting after insertion.
    // Apply the initial preference before their first native play() call, not
    // after audio has already started. A reused element with a NEW source is
    // a new video; repeated play on the same source preserves manual unmute.
    media.muted = true;
    startedSources.set(media, source);
  };
  const scan = root => {
    if (root instanceof HTMLMediaElement) prepare(root);
    if (root.querySelectorAll) root.querySelectorAll('video,audio').forEach(prepare);
  };

  const descriptor = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'play');
  const nativePlay = descriptor && descriptor.value;
  if (typeof nativePlay === 'function') {
    Object.defineProperty(HTMLMediaElement.prototype, 'play', {
      ...descriptor,
      value: function(...args) {
        beforeFirstPlay(this);
        return Reflect.apply(nativePlay, this, args);
      },
    });
  }

  // Covers parser-created/autoplay media as well as lazy-loaded replacement
  // videos. The capture listener also covers native media-control playback.
  document.addEventListener('play', event => beforeFirstPlay(event.target), true);
  document.addEventListener('loadstart', event => {
    const media = event.target;
    if (media instanceof HTMLMediaElement &&
        (!startedSources.has(media) || startedSources.get(media) !== sourceKey(media))) {
      prepare(media);
      media.muted = true;
    }
  }, true);
  new MutationObserver(records => {
    for (const record of records) record.addedNodes.forEach(scan);
  }).observe(document, { childList: true, subtree: true });
  scan(document);
})();
"""


def ensure_media_preferences(page: Page) -> None:
    """Install the idempotent preference in already-created page/frame realms.

    Navigating frames can disappear during enumeration; their next document
    receives the context initialization script instead. Repeated calls do not
    mute an element again after the user has enabled its sound.
    """
    try:
        frames = list(page.frames)
    except Exception:
        return
    for frame in frames:
        try:
            frame.evaluate(INITIAL_MUTE_SCRIPT)
        except Exception:
            # Detached/loading frames are normal during the intro/main switch.
            continue


def install_media_preferences(context: BrowserContext) -> None:
    """Default every new document (including cross-origin frames) to mute."""
    context.add_init_script(script=INITIAL_MUTE_SCRIPT)
    for page in context.pages:
        if not page.is_closed():
            ensure_media_preferences(page)
