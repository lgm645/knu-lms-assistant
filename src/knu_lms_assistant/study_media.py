"""Bounded offline media checks; never play media or pass paths through a shell."""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager

from .media_selection import LOADING_CLIP_MAX_SECONDS
from .study_store import (StudyEnvironmentError, StudyError, StudyMediaMismatchError,
                          check_stop, file_hash, regular_path)


def hidden_process_options() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


class MediaTools:
    def __init__(self, stop):
        self.stop = stop
        self.ffmpeg = shutil.which("ffmpeg")
        self.ffprobe = shutil.which("ffprobe")
        if not self.ffmpeg or not self.ffprobe:
            raise StudyEnvironmentError("FFmpeg와 ffprobe를 찾지 못했습니다. 기존 FFmpeg 설치 경로를 확인해 주세요.")

    def run(self, executable: str, args: list[str], timeout: float = 300) -> bytes:
        check_stop(self.stop)
        # Temporary bounded-on-disk stdout/stderr avoids pipe deadlocks. These
        # are NOT user artifacts, are closed/deleted even on failure.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            process = subprocess.Popen([executable, *args], stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=errors, **hidden_process_options())
            deadline = time.monotonic() + timeout
            try:
                while process.poll() is None:
                    check_stop(self.stop)
                    if time.monotonic() >= deadline:
                        raise StudyError("음성 추출·검증 제한시간을 초과했습니다. 원본은 보존합니다.")
                    time.sleep(.1)
                if process.returncode:
                    raise StudyError("음성 추출·검증이 실패했습니다. 손상·코덱·파일 사용 상태를 확인해 주세요.")
                output.seek(0)
                data = output.read(4 * 1024 * 1024 + 1)
                if len(data) > 4 * 1024 * 1024:
                    raise StudyError("미디어 진단 응답이 너무 큽니다. 원본은 보존합니다.")
                return data
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

    def probe(self, path: Path, *, lecture: bool = False) -> dict:
        raw = self.run(self.ffprobe, ["-v", "error", "-show_entries",
            "format=duration,start_time:stream=index,codec_type,codec_name,sample_rate,channels,duration,start_time"
            ":stream_disposition=attached_pic",
            "-of", "json", str(path)])
        try:
            result = json.loads(raw)
            if lecture:
                videos = [entry for entry in result["streams"] if entry.get("codec_type") == "video"
                          and not entry.get("disposition", {}).get("attached_pic")]
                if not videos:
                    raise StudyMediaMismatchError("저장된 MP4에 영상 트랙이 없습니다.")
                fallback = result.get("format", {}).get("duration", "nan")
                lengths = [float(entry["duration"] if entry.get("duration") not in {None, "N/A"}
                                 else fallback) for entry in videos]
                if not all(math.isfinite(length) and length > 0 for length in lengths):
                    raise ValueError("video duration")
                if max(lengths) <= LOADING_CLIP_MAX_SECONDS:
                    raise StudyMediaMismatchError("저장된 MP4는 3초 이하의 영상입니다.")
            audios = [entry for entry in result["streams"] if entry.get("codec_type") == "audio"]
            if lecture and not audios:
                raise StudyMediaMismatchError("저장된 MP4에 음성 트랙이 없습니다.")
            if len(audios) != 1 or audios[0]["codec_name"] != "aac":
                raise ValueError("unsupported/multiple audio tracks")
            audio = audios[0]
            duration = float(audio.get("duration") or result["format"]["duration"])
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError("duration")
            return {"duration": duration, "sample_rate": int(audio["sample_rate"]),
                    "channels": int(audio["channels"]), "codec": audio["codec_name"],
                    "audio_start": float(audio.get("start_time") or 0),
                    "format_start": float(result.get("format", {}).get("start_time") or 0)}
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise StudyError("첫 버전은 단일 AAC 음성이 있는 MP4를 지원합니다. 원본은 보존합니다.") from exc

    def packet_hash(self, path: Path, duration: float) -> str:
        raw = self.run(self.ffmpeg, ["-v", "error", "-xerror", "-i", str(path),
            "-map", "0:a:0", "-vn", "-c:a", "copy", "-f", "hash", "-hash", "sha256", "-"],
            max(300, duration))
        match = re.fullmatch(rb"SHA256=([0-9a-fA-F]{64})\s*", raw)
        if not match:
            raise StudyError("원본 음성 보존 식별값을 확인하지 못했습니다.")
        return match[1].decode("ascii").lower()

    def verify_audio(self, source: Path, target: Path, source_info: dict) -> dict:
        info = self.probe(target)
        if (target.stat().st_size > 190_000_000 or
                abs(info["duration"] - source_info["duration"]) > .25 or
                any(info[key] != source_info[key] for key in ("sample_rate", "channels", "codec"))):
            raise StudyError("음성 길이·형식이 다르거나 190MB를 초과했습니다. 원본은 보존합니다.")
        original_digest = self.packet_hash(source, source_info["duration"])
        if self.packet_hash(target, info["duration"]) != original_digest:
            raise StudyError("추출 음성이 원본과 일치하지 않습니다. 원본은 보존합니다.")
        self.run(self.ffmpeg, ["-v", "error", "-xerror", "-i", str(target),
            "-map", "0:a:0", "-vn", "-f", "null", "-"], max(300, info["duration"]))
        offset = ((source_info["audio_start"] - source_info["format_start"]) -
                  (info["audio_start"] - info["format_start"]))
        if abs(offset) > .25:
            raise StudyError("원본과 음성의 시간축이 다릅니다. 원본은 보존합니다.")
        return {**info, "offset": offset, "packet_sha256": original_digest,
                "sha256": file_hash(target, self.stop)}

    def extract(self, source: Path, target: Path, root: Path) -> dict:
        regular_path(source)
        regular_path(target, root)
        info = self.probe(source)
        if target.exists():
            # Only adopt an existing output after comparing its actual audio.
            return self.verify_audio(source, target, info)
        target.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(target.parent).free < info["duration"] * 48_000 + 256 * 1024**2:
            raise StudyEnvironmentError("음성·작업 파일을 저장할 공간이 부족합니다. 원본은 보존합니다.")
        temporary = regular_path(target.with_suffix(".partial.m4a"), root)
        self.run(self.ffmpeg, ["-v", "error", "-xerror", "-y", "-i", str(source),
            "-map", "0:a:0", "-vn", "-c:a", "copy", str(temporary)],
            max(300, info["duration"]))
        audio = self.verify_audio(source, temporary, info)
        check_stop(self.stop)
        temporary.replace(target)
        return audio


def delete_verified_source(stamp: dict, stop) -> None:
    """Delete the verified object, not a path which can be replaced mid-check."""
    check_stop(stop)
    path = regular_path(Path(stamp["path"]), Path(stamp["root"]))
    if path.suffix.lower() != ".mp4":
        raise StudyError("MP4가 아닌 정리 대상은 거부했습니다.")
    if os.name == "nt":
        _windows_delete(path, stamp, stop)
        return
    # Portable test/development fallback; production Windows uses the locked
    # handle implementation below.
    before = path.stat()
    if (before.st_nlink != 1 or before.st_ino != stamp["ino"] or
            before.st_size != stamp["size"] or file_hash(path, stop) != stamp["sha256"]):
        raise StudyError("삭제 직전 원본이 변경되었습니다.")
    after = path.stat()
    if (after.st_ino, after.st_mtime_ns) != (before.st_ino, before.st_mtime_ns):
        raise StudyError("삭제 직전 원본이 변경되었습니다.")
    check_stop(stop)
    path.unlink()


@contextmanager
def protect_outputs(paths: list[Path]):
    """Keep the retained audio/document from being replaced during deletion."""
    if os.name != "nt":
        yield
        return
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID,
                                   w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    handles = []
    try:
        for path in paths:
            regular_path(path)
            handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
            if handle == ctypes.c_void_p(-1).value:
                raise OSError(ctypes.get_last_error(), "보존 결과물 잠금 실패")
            handles.append(handle)
            regular_path(path)
        yield
    finally:
        for handle in handles:
            kernel.CloseHandle(handle)


def _windows_delete(path: Path, stamp: dict, stop) -> None:
    from ctypes import wintypes as w

    class FileInfo(ctypes.Structure):
        _fields_ = [("attrs", w.DWORD), ("created", w.FILETIME), ("access", w.FILETIME),
                    ("write", w.FILETIME), ("volume", w.DWORD), ("high", w.DWORD),
                    ("low", w.DWORD), ("links", w.DWORD), ("index_high", w.DWORD),
                    ("index_low", w.DWORD)]

    class Disposition(ctypes.Structure):
        _fields_ = [("delete", w.BOOL)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID,
                                   w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.GetFileInformationByHandle.argtypes = [w.HANDLE, ctypes.POINTER(FileInfo)]
    kernel.ReadFile.argtypes = [w.HANDLE, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD), w.LPVOID]
    kernel.SetFileInformationByHandle.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    # Read+delete access, share read ONLY: no concurrent writer/rename/deletion
    # can swap this object after verification. OPEN_REPARSE_POINT fails closed
    # on a reparse leaf. No DELETE_ON_CLOSE until all checks have passed.
    handle = kernel.CreateFileW(str(path), 0x80000000 | 0x10000, 1, None, 3,
                                0x00200000 | 0x08000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "원본이 사용 중이거나 삭제할 수 없습니다.")
    try:
        info = FileInfo()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise OSError(ctypes.get_last_error(), "파일 식별 실패")
        identity = (info.index_high << 32) | info.index_low
        size = (info.high << 32) | info.low
        if info.attrs & 0x400 or info.links != 1 or identity != stamp["ino"] or size != stamp["size"]:
            raise StudyError("삭제 직전 원본의 파일 식별값이 다릅니다.")
        hashed, read = hashlib.sha256(), w.DWORD()
        buffer = ctypes.create_string_buffer(1024 * 1024)
        while True:
            check_stop(stop)
            if not kernel.ReadFile(handle, buffer, len(buffer), ctypes.byref(read), None):
                raise OSError(ctypes.get_last_error(), "원본 재검증 실패")
            if not read.value:
                break
            hashed.update(buffer.raw[:read.value])
        if hashed.hexdigest() != stamp["sha256"]:
            raise StudyError("삭제 직전 원본 내용이 다릅니다.")
        check_stop(stop)
        disposition = Disposition(True)
        if not kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(disposition),
                                                 ctypes.sizeof(disposition)):
            raise OSError(ctypes.get_last_error(), "원본 정리 실패")
    finally:
        kernel.CloseHandle(handle)
