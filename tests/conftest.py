from __future__ import annotations

import os

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Keep the real Chrome/CDP probe opt-in because Chrome is nondeterministic.

    ``Network.streamResourceContent`` occasionally omits the final
    ``dataReceived`` chunk in headless system Chrome even though the browser's
    fetch consumed the complete local response.  The downloader correctly
    fails closed and preserves a partial file in that case, but a default test
    run must not randomly alternate between pass and fail.
    """

    if os.environ.get("KNU_RUN_CDP_INTEGRATION") == "1":
        return
    marker = pytest.mark.skip(
        reason=(
            "opt-in real Chrome CDP probe: streamResourceContent can omit its "
            "final dataReceived chunk nondeterministically; set "
            "KNU_RUN_CDP_INTEGRATION=1 to run"
        )
    )
    for item in items:
        if item.nodeid.endswith(
            "test_downloader_chrome_integration.py::"
            "PassiveDownloaderChromeIntegrationTests::"
            "test_capture_streams_a_natural_200_response_from_local_chrome"
        ):
            item.add_marker(marker)
