"""Cancel-safe IPC to a local, already installed Whisper environment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

from .study_media import hidden_process_options
from .study_store import StudyEnvironmentError, StudyError, check_stop, regular_path


class WhisperWorker:
    def __init__(self, root: Path, language: str, stop, log, progress, *, device: str = "cuda"):
        self.root, self.language = root, language
        if device not in {"cuda", "cpu"}:
            raise ValueError("Invalid Whisper device")
        self.device = device
        self.stop, self.log, self.progress = stop, log, progress
        self.process = None
        self.messages = queue.Queue()
        self.fingerprint = ""
        self._threads = []
        self._diagnostics = bytearray()

    def preflight(self) -> None:
        if self.process is not None:
            return
        python = regular_path(self.root / ".venv" / "Scripts" / "python.exe")
        if not python.is_file():
            raise StudyEnvironmentError("기존 Whisper Python을 찾지 못했습니다. 전사 환경 경로를 확인해 주세요.")
        script = Path(__file__).parent / "resources" / "study_asr_worker.py"
        if not script.is_file():
            raise StudyEnvironmentError("전사 worker가 배포본에 없습니다. 실행기 전체를 갱신해 주세요.")
        environment = os.environ.copy()
        environment.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1",
                           HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
        self.process = subprocess.Popen([str(python), "-B", "-u", str(script),
            str(self.root), self.language, self.device], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=environment, **hidden_process_options())
        def read_messages():
            try:
                while line := self.process.stdout.readline(2 * 1024 * 1024):
                    if len(line) >= 2 * 1024 * 1024:
                        raise ValueError("oversized IPC")
                    self.messages.put(json.loads(line))
            except Exception:
                self.messages.put({"event": "protocol_error"})
            finally:
                self.messages.put({"event": "closed"})
        def drain_errors():
            # Consume but never persist arbitrary library diagnostics.
            while block := self.process.stderr.read(4096):
                self._diagnostics.extend(block)
                if len(self._diagnostics) > 16_384:
                    del self._diagnostics[:-16_384]
        for target in (read_messages, drain_errors):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self._threads.append(thread)
        event = self._next(time.monotonic() + 90)
        if event.get("event") != "ready" or not event.get("fingerprint"):
            raise StudyEnvironmentError("Whisper 장치 또는 로컬 모델 준비에 실패했습니다. 원본은 보존합니다.")
        self.fingerprint = event["fingerprint"]
        profile = "CUDA / int8_float16" if self.device == "cuda" else "CPU / int8"
        self.log(f"large-v3 / {profile} 환경을 확인했습니다. 모델은 자동 다운로드하지 않습니다.")

    def _next(self, deadline: float) -> dict:
        while time.monotonic() < deadline:
            check_stop(self.stop)
            try:
                event = self.messages.get(timeout=.2)
            except queue.Empty:
                continue
            if event.get("event") in {"error", "closed", "protocol_error"}:
                error_type = str(event.get("error_type") or "WorkerClosed")
                known = {"RuntimeError", "ValueError", "TypeError", "FileNotFoundError",
                         "ImportError", "MemoryError", "OSError", "WorkerClosed"}
                if error_type not in known:
                    error_type = "WorkerError"
                raise StudyEnvironmentError(f"전사 프로세스가 정상 완료되지 않았습니다({error_type}). "
                                            "선택한 장치·전사 모델·설치 상태를 확인해 주세요.")
            return event
        raise StudyEnvironmentError("전사 프로세스 응답 제한시간을 초과했습니다. 원본은 보존합니다.")

    def transcribe(self, audio: Path, duration: float) -> list[dict]:
        self.preflight()
        request = json.dumps({"command": "transcribe", "audio": str(audio)}, ensure_ascii=True)
        self.process.stdin.write((request + "\n").encode("ascii"))
        self.process.stdin.flush()
        segments = []
        multiplier = 4 if self.device == "cuda" else 20
        deadline = time.monotonic() + max(600, duration * multiplier + 180)
        while time.monotonic() < deadline:
            event = self._next(min(deadline, time.monotonic() + 120))
            kind = event.get("event")
            if kind == "stage":
                self.log("전사 모델을 준비하는 중입니다." if event.get("stage") == "loading_model"
                         else "본음성 전사를 시작합니다. 교수 발화를 자동 교정하거나 요약하지 않습니다.")
            elif kind == "segment":
                if len(segments) >= 200_000:
                    raise StudyError("전사 결과가 비정상적으로 큽니다. 원본은 보존합니다.")
                segments.append({key: event[key] for key in ("start", "end", "text")})
                self.progress(float(event["end"]), duration)
            elif kind == "done":
                if event.get("fingerprint") != self.fingerprint:
                    raise StudyError("전사 설정이 작업 중 변경되었습니다.")
                return segments
        raise StudyEnvironmentError("강의 전사 제한시간을 초과했습니다. 원본은 보존합니다.")

    def close(self) -> None:
        if self.process is None:
            return
        try:
            if self.process.poll() is None:
                self.process.stdin.write(b'{"command":"close"}\n')
                self.process.stdin.flush()
                try:
                    self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=5)
        except (OSError, ValueError):
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=5)
        finally:
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                if stream is not None:
                    stream.close()
            for thread in self._threads:
                thread.join(timeout=1)
