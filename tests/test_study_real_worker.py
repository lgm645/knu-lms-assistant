"""Opt-in short synthetic speech test. Never reads/transcribes a user lecture."""
import os
from pathlib import Path
import subprocess
import threading
import wave

import pytest

from knu_lms_assistant.study_engine import WhisperWorker
from knu_lms_assistant.study_media import hidden_process_options
from knu_lms_assistant.study_store import validate_segments


@pytest.mark.parametrize("device", ["cuda", "cpu"])
def test_local_worker_with_generated_speech(tmp_path, device):
    if os.name != "nt" or os.environ.get("KNU_TEST_STUDY_DEVICE") not in {device, "both"}:
        pytest.skip("opt-in Windows Whisper smoke test")
    audio = tmp_path / "synthetic-speech.wav"
    environment = {**os.environ, "KNU_STUDY_TEST_WAV": str(audio)}
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$taskVoice = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$taskVoice.SetOutputToWaveFile($env:KNU_STUDY_TEST_WAV); "
        "$taskVoice.Speak('This is a test lecture about signals and systems. "
        "The input signal goes through a linear system. The output signal is recorded. "
        "This is only a test. Thank you.'); $taskVoice.Dispose()"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", script], env=environment,
                   check=True, timeout=30, **hidden_process_options())
    with wave.open(str(audio)) as wav:
        duration = wav.getnframes() / wav.getframerate()
    engine_root = Path(os.environ.get("KNU_TEST_WHISPER_ROOT", r"C:\SS_Whisper"))
    worker = WhisperWorker(engine_root, "en", threading.Event(),
                           lambda _: None, lambda *_: None, device=device)
    try:
        worker.preflight()
        try:
            segments = worker.transcribe(audio, duration)
        except Exception:
            worker.close()
            print("SYNTHETIC_TEST_DIAGNOSTIC:", worker._diagnostics.decode("utf-8", errors="replace"))
            raise
        assert validate_segments(segments, duration)
        assert worker.fingerprint
    finally:
        worker.close()
