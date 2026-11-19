"""Standalone IPC worker, run by the user's existing Whisper Python, not the GUI."""
from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys
import threading
import time

SETTINGS = {"task": "transcribe", "beam_size": 5, "patience": 1.0, "temperature": 0.0,
            "length_penalty": 1.0, "condition_on_previous_text": False,
            "compression_ratio_threshold": 2.4, "log_prob_threshold": -1.0,
            "no_speech_threshold": .6, "vad_filter": True, "word_timestamps": False}
OUT = sys.stdout
LOCK = threading.Lock()


def emit(**payload):
    with LOCK:
        OUT.write(json.dumps(payload, ensure_ascii=True, allow_nan=False) + "\n")
        OUT.flush()


def main():
    root = Path(sys.argv[1]).resolve()
    language = sys.argv[2]
    if language not in {"en", "ko", "auto"}:
        raise ValueError("language")
    device = sys.argv[3] if len(sys.argv) > 3 else "cuda"
    if device not in {"cuda", "cpu"}:
        raise ValueError("device")
    compute_type = "int8_float16" if device == "cuda" else "int8"
    # Do not pip-install, download models or invoke the legacy batch main.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    handles = []
    dll_directories = set()
    if os.name == "nt" and device == "cuda":
        for name in ("cublas64_12.dll", "cublasLt64_12.dll", "cudnn64_9.dll"):
            found = sorted((root / "cuda_libs").rglob(name))
            if not found:
                raise RuntimeError("CUDA libraries missing")
            directory = str(found[0].parent)
            if directory not in dll_directories:
                handles.append(os.add_dll_directory(directory))
                dll_directories.add(directory)
        # CTranslate2 uses dynamically loaded CUDA libraries. Match the
        # existing working script's PATH setup, scoped to this child only.
        os.environ["PATH"] = os.pathsep.join(sorted(dll_directories)) + os.pathsep + os.environ.get("PATH", "")
    cache = root / "models" / "models--Systran--faster-whisper-large-v3"
    reference = cache / "refs" / "main"
    if reference.exists():
        model_path = cache / "snapshots" / reference.read_text().strip()
    else:
        candidates = sorted((cache / "snapshots").glob("*"))
        if len(candidates) != 1:
            raise RuntimeError("Cached large-v3 model missing/ambiguous")
        model_path = candidates[0]
    required = [model_path / name for name in ("model.bin", "config.json", "tokenizer.json")]
    if not all(path.is_file() for path in required):
        raise RuntimeError("Cached model incomplete")
    versions = {name: importlib.metadata.version(name)
                for name in ("faster-whisper", "ctranslate2", "av")}
    recipe = {"worker": 1, "model": "large-v3", "revision": model_path.name,
              "model_files": [(path.name, path.stat().st_size, path.stat().st_mtime_ns)
                              for path in required],
              "device": device, "compute_type": compute_type,
              "settings": {**SETTINGS, "language": None if language == "auto" else language},
              "initial_prompt": None, "hotwords": None, "versions": versions}
    fingerprint = hashlib.sha256(json.dumps(recipe, sort_keys=True,
                                             separators=(",", ":")).encode()).hexdigest()
    # Import only after CUDA search directories have been registered.
    with contextlib.redirect_stdout(sys.stderr):
        import ctranslate2
        if device == "cuda" and ctranslate2.get_cuda_device_count() < 1:
            raise RuntimeError("No CUDA GPU")
        from faster_whisper import WhisperModel
    emit(event="ready", fingerprint=fingerprint, model="large-v3", versions=versions)
    model = None
    for line in sys.stdin:
        if len(line) > 32_768:
            raise ValueError("Request too large")
        request = json.loads(line)
        if request.get("command") == "close":
            return
        if request.get("command") != "transcribe":
            raise ValueError("Unknown command")
        done = threading.Event()
        def heartbeat():
            while not done.wait(2):
                emit(event="heartbeat")
        monitor = threading.Thread(target=heartbeat, daemon=True)
        monitor.start()
        try:
            with contextlib.redirect_stdout(sys.stderr):
                if model is None:
                    emit(event="stage", stage="loading_model")
                    model = WhisperModel(str(model_path), device=device,
                                         compute_type=compute_type, local_files_only=True)
                emit(event="stage", stage="transcribing")
                segments, info = model.transcribe(request["audio"], **recipe["settings"])
                emit(event="info", duration=info.duration, language=info.language)
                for segment in segments:
                    emit(event="segment", start=segment.start, end=segment.end, text=segment.text)
            emit(event="done", fingerprint=fingerprint)
        finally:
            done.set()
            monitor.join(timeout=3)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never serialize arbitrary exception strings, paths, tokens or traces.
        emit(event="error", error_type=type(exc).__name__)
        raise SystemExit(1)
