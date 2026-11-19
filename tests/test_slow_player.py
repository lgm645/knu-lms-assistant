from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from knu_lms_assistant.errors import OperationStopped, PlaybackStartError
from knu_lms_assistant.player import VideoPlayer, VideoState


class Clock:
    now = 0.0

    def wait(self, milliseconds: int) -> None:
        self.now += milliseconds / 1000.0


def state(*, paused=False, ended=False, main=True):
    return VideoState(
        current_time=60.0 if ended and main else 10.0 if main else 0.0,
        duration=60.0 if main else 1.0,
        paused=paused,
        ended=ended,
        playback_rate=1.0,
        ready_state=4 if main else 0,
        current_src="https://media.example/ssmovie.mp4" if main else "",
    )


@pytest.fixture
def rig(monkeypatch):
    clock = Clock()
    page = SimpleNamespace(wait_for_timeout=clock.wait)
    stop = SimpleNamespace(is_set=lambda: False)
    monkeypatch.setattr("knu_lms_assistant.player.time.monotonic", lambda: clock.now)
    monkeypatch.setattr("knu_lms_assistant.player.ensure_media_preferences", lambda _: None)
    player = VideoPlayer(
        SimpleNamespace(current_page=lambda: page), stop, Mock(), Mock(),
        expected_duration_seconds=60.0,
        startup_timeout_seconds=120.0,
        main_transition_timeout_seconds=120.0,
    )
    player._force_one_x = Mock()
    player._click_play_control = Mock(return_value=True)
    player._click_player_surface = Mock(return_value=False)
    player.pause = Mock()
    return clock, player, stop


def test_late_player_and_buffering_get_one_launch_click(rig):
    clock, player, _ = rig
    player._video = lambda: None if clock.now < 50 else object()
    player._read = lambda _: state(paused=True, main=False) if clock.now < 70 else state()

    assert not player.start().paused
    assert 70 <= clock.now < 71
    player._click_play_control.assert_called_once()
    player._click_player_surface.assert_not_called()


def test_late_launch_controls_are_polled_until_available(rig):
    clock, player, _ = rig
    player._video = lambda: object() if clock.now >= 66 else None
    player._read = lambda _: state()
    player._click_play_control.side_effect = lambda: clock.now >= 65

    assert not player.start().paused
    assert 66 <= clock.now < 67
    successful_clicks = [call for call in player._click_play_control.call_args_list]
    assert len(successful_clicks) > 1  # Unavailable controls may be discovered again.


def test_start_timeout_is_bounded_without_repeated_launch(rig):
    clock, player, _ = rig
    player._video = lambda: object()
    player._read = lambda _: state(paused=True, main=False)

    with pytest.raises(PlaybackStartError, match="5초"):
        player.start(timeout_seconds=5)
    assert 5 <= clock.now < 5.5
    player._click_play_control.assert_called_once()


def test_missing_then_replaced_frame_keeps_readiness_budget(rig):
    clock, player, _ = rig
    player._video = lambda: None if clock.now < 25 else object()

    def read(_):
        if clock.now < 50:
            raise RuntimeError("detached frame")
        return state(paused=True, ended=True)

    player._read = read
    assert player.wait_until_ended().ended
    assert 51 <= clock.now < 53


def test_pending_popup_cannot_complete_underlying_ended_video(rig):
    clock, player, _ = rig
    player._video = Mock(return_value=object())
    player._read = Mock(return_value=state(paused=True, ended=True))

    def popup():
        if clock.now < 30:
            player._read.assert_not_called()
            return True
        return False

    assert player.wait_until_ended(on_wait=popup).ended
    assert 31 <= clock.now < 33


def test_alternating_popup_frame_and_loader_do_not_reset_deadline(rig):
    clock, player, _ = rig
    player.main_transition_timeout_seconds = 5
    player._video = lambda: None if int(clock.now) % 3 == 1 else object()
    player._read = lambda _: state(paused=True, ended=True, main=False)

    with pytest.raises(PlaybackStartError, match="5초"):
        player.wait_until_ended(on_wait=lambda: int(clock.now) % 3 == 0)
    assert 5 <= clock.now < 5.6
    player.progress.assert_not_called()


@pytest.mark.parametrize("method", ["start", "wait_until_ended"])
def test_stop_is_observed_while_popup_is_pending(rig, method):
    clock, player, stop = rig
    stop.is_set = lambda: clock.now >= 2

    with pytest.raises(OperationStopped):
        getattr(player, method)(on_wait=lambda: True)
    assert 2 <= clock.now < 2.3
    player.pause.assert_not_called()  # Dialog owner performs safe cleanup.


def test_manual_pause_does_not_consume_readiness_timeout(rig):
    clock, player, stop = rig
    player.main_transition_timeout_seconds = 2
    player._video = lambda: object()
    player._read = lambda _: state()
    player.start()  # Real main playback was observed before the user's pause.
    player._read = lambda _: state(paused=True)
    stop.is_set = lambda: clock.now >= 6

    with pytest.raises(OperationStopped):
        player.wait_until_ended()
    assert clock.now >= 6
    player._click_play_control.assert_not_called()
