import shutil
import subprocess
import threading

import pytest

from knu_lms_assistant.study_media import MediaTools, delete_verified_source, hidden_process_options
from knu_lms_assistant.study_store import StudyError, snapshot


@pytest.fixture
def mp4(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg not installed")
    path = tmp_path / "9-1. test.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "color=size=160x90:rate=10:duration=2.6", "-f", "lavfi", "-i",
                    "sine=frequency=800:sample_rate=16000:duration=2.6",
                    "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(path)],
                   check=True, timeout=30, **hidden_process_options())
    return path


def test_actual_mp4_aac_copy_hash_and_decode(mp4, tmp_path):
    stop = threading.Event()
    tools = MediaTools(stop)
    target = tmp_path / "output" / "lecture.m4a"
    audio = tools.extract(mp4, target, target.parent)
    assert 2.4 < audio["duration"] < 2.8
    assert audio["sha256"] and audio["packet_sha256"]
    assert mp4.exists() and target.exists()
    assert tools.verify_audio(mp4, target, tools.probe(mp4))["sha256"] == audio["sha256"]


def test_real_locked_file_delete_and_replacement_guard(mp4):
    stop = threading.Event()
    proof = snapshot(mp4, stop)
    mp4.write_bytes(b"replacement user file")
    with pytest.raises(StudyError):
        delete_verified_source(proof, stop)
    assert mp4.read_bytes() == b"replacement user file"
    current = snapshot(mp4, stop)
    delete_verified_source(current, stop)
    assert not mp4.exists()  # Only a test-generated temp MP4 is removed.
