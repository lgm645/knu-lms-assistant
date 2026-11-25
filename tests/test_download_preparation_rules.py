from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from knu_lms_assistant.download_playback import DownloadPlaybackPreparation
from knu_lms_assistant.errors import OperationStopped, PlaybackStartError
from knu_lms_assistant.player import VideoPlayer, VideoState


@pytest.fixture
def setup(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr('knu_lms_assistant.download_playback.time.monotonic', lambda: clock.now)
    player = Mock()
    player.download_launch_controls.return_value = []
    player.launch_download.return_value = 'clicked'
    player.prepare_download_step.side_effect = lambda _baseline, *, allow_click: 'clicked' if allow_click else 'paused'
    prompts = SimpleNamespace(handled_prompt_count=0, blocked_by_unknown_dialog=False,
                              handle_pending=Mock(return_value=False))
    logs = []
    prep = DownloadPlaybackPreparation(player, prompts, logs.append)
    return clock, player, prompts, prep, logs


def test_no_followup_click_before_a_successful_prompt(setup):
    clock, player, prompts, prep, logs = setup
    clock.now = 100
    assert not prep.handle_pending()
    assert player.prepare_download_step.call_args.kwargs['allow_click'] is False
    assert not logs


def test_previous_lessons_prompt_count_cannot_skip_new_loader(setup):
    clock, player, prompts, _prep, logs = setup
    prompts.handled_prompt_count = 5
    prep = DownloadPlaybackPreparation(player, prompts, logs.append)
    prep.start(timeout_seconds=3)
    player.launch_download.assert_called_once()
    player.start.assert_not_called()  # Request observation must never block on playback.
    prompts.handled_prompt_count = 6
    prep.handle_pending()
    clock.now += 3
    assert prep.handle_pending()
    assert '팝업 1개' in prep.describe()


@pytest.mark.parametrize("saw_loader", [False, True])
def test_initial_input_without_playback_is_retried_once(setup, saw_loader):
    clock, player, _prompts, prep, _logs = setup
    player.prepare_download_step.side_effect = None
    prep.start(timeout_seconds=30)
    player.prepare_download_step.return_value = 'loader_playing' if saw_loader else 'paused'
    clock.now = 4
    assert not prep.handle_pending()
    player.prepare_download_step.return_value = 'paused'
    clock.now = 9
    assert prep.handle_pending() is (not saw_loader)
    clock.now = 30
    assert not prep.handle_pending()
    assert player.launch_download.call_count == (1 if saw_loader else 2)
    if not saw_loader:
        player.launch_download.assert_called_with(retry_unstarted=True)

def test_entire_popup_stack_must_close_and_settle_before_click(setup):
    clock, player, prompts, prep, logs = setup
    prep.handle_pending()
    player.prepare_download_step.reset_mock()
    prompts.handled_prompt_count = 1
    prompts.handle_pending.return_value = True
    assert prep.handle_pending()
    clock.now = 10
    assert prep.handle_pending()
    player.prepare_download_step.assert_not_called()
    prompts.handle_pending.return_value = False
    clock.now = 11
    assert not prep.handle_pending()
    clock.now = 12.1
    assert prep.handle_pending()
    assert len(logs) == 1


def test_one_attempt_per_choice_and_at_most_two_for_lesson(setup):
    clock, player, prompts, prep, logs = setup
    prep.handle_pending()
    for count in (1, 2, 3, 4):
        prompts.handled_prompt_count = count
        prep.handle_pending()
        clock.now += 3
        assert prep.handle_pending() is (count <= 2)
        clock.now += 20
        assert not prep.handle_pending()
    assert len(logs) == 2
    assert '2회' in prep.describe()


def test_already_handled_autoplay_prompt_has_no_guessed_control_baseline(setup):
    clock, player, prompts, prep, logs = setup
    prompts.handled_prompt_count = 1
    prep.start(timeout_seconds=3)
    player.start.assert_not_called()
    player.download_launch_controls.assert_not_called()
    clock.now += 3
    prep.handle_pending()
    assert player.prepare_download_step.call_args.args == (None,)


def test_unknown_dialog_stops_before_any_media_inspection(setup):
    clock, player, prompts, prep, logs = setup
    prompts.handle_pending.side_effect = PlaybackStartError('manual')
    with pytest.raises(PlaybackStartError):
        prep.handle_pending()
    player.prepare_download_step.assert_not_called()
    player.download_launch_controls.assert_not_called()


def test_stop_propagates_and_diagnostic_never_formats_player_input(setup):
    clock, player, prompts, prep, logs = setup
    player.prepare_download_step.side_effect = OperationStopped('stop')
    with pytest.raises(OperationStopped):
        prep.handle_pending()
    prep._last_status = 'https://private.test/ssmovie.mp4?token=secret'
    assert 'private' not in prep.describe()
    assert 'secret' not in prep.describe()


def test_initial_control_handles_disposed_on_failure(setup):
    clock, player, prompts, prep, logs = setup
    handle = Mock()
    player.download_launch_controls.return_value = [handle]
    with pytest.raises(RuntimeError), prep:
        prep.handle_pending()
        raise RuntimeError('test')
    handle.dispose.assert_called_once()


def test_unknown_initial_controls_cannot_restart_ended_loader():
    browser, stop = Mock(), Mock()
    stop.is_set.return_value = False
    player = VideoPlayer(browser, stop, Mock(), Mock())
    video, control = Mock(), Mock()
    player._video = Mock(return_value=video)
    player._read = Mock(return_value=VideoState(0.4, 0.4, True, True, 1, 4,
                                               'https://fixture.test/loader.wav'))
    video.evaluate.return_value = False  # No queued main source.
    control.is_visible.return_value = True
    control.is_enabled.return_value = True
    player._download_play_controls = Mock(return_value=[control])
    assert player.prepare_download_step(None, allow_click=True) == 'loader_ended'
    control.click.assert_not_called()


def test_prompt_counter_does_not_advance_when_native_accept_fails():
    from knu_lms_assistant.resume_prompt import ResumePromptHandler
    prompts = ResumePromptHandler(Mock(), Mock(), restart_from_beginning=True)
    dialog = Mock(type='confirm', message='이전에 시청했던 14:54부터 이어서 보시겠습니까?')
    dialog.dismiss.side_effect = RuntimeError('closed')
    prompts._on_dialog(dialog)
    assert prompts.handled_prompt_count == 0
    assert prompts.blocked_by_unknown_dialog


@pytest.mark.parametrize('change', ['natural_play', 'source_reverted'])
def test_preference_round_trip_cannot_cause_an_extra_toggle(monkeypatch, change):
    stop, browser = Mock(), Mock()
    stop.is_set.return_value = False
    player = VideoPlayer(browser, stop, Mock(), Mock())
    video, control = Mock(), Mock()
    state = VideoState(0.4, 0.4, True, True, 1, 4, 'https://fixture.test/loader.wav')
    selected = {'queued': True}
    player._video = Mock(return_value=video)
    player._read = Mock(side_effect=lambda _video: state)
    player._force_one_x = Mock()
    player._download_play_controls = Mock(return_value=[control])
    control.is_visible.return_value = True
    control.is_enabled.return_value = True
    video.evaluate.side_effect = lambda _script: selected['queued']

    def initialize(_page):
        if change == 'natural_play':
            state.paused = False
            state.ended = False
        else:
            selected['queued'] = False

    monkeypatch.setattr('knu_lms_assistant.player.ensure_media_preferences', initialize)
    result = player.prepare_download_step(None, allow_click=True)
    assert result == ('loader_playing' if change == 'natural_play' else 'loader_ended')
    control.click.assert_not_called()
