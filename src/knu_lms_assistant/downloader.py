from __future__ import annotations

import base64
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import urlsplit

from playwright.sync_api import CDPSession, Page

from .errors import DownloadIncompleteError, OperationStopped
from .paths import partial_download_path


CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


class StopSignal(Protocol):
    def is_set(self) -> bool: ...


@dataclass(slots=True)
class DownloadResult:
    path: Path
    bytes_written: int
    total_bytes: int | None
    skipped: bool = False
    message: str = ""


@dataclass(slots=True)
class RangeManifest:
    total_size: int | None = None
    validator: str = ""
    source: str = ""
    ranges: list[list[int]] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "RangeManifest":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            ranges = [
                [int(item[0]), int(item[1])]
                for item in raw.get("ranges", [])
                if isinstance(item, list)
                and len(item) == 2
                and int(item[0]) >= 0
                and int(item[1]) >= int(item[0])
            ]
            total = raw.get("total_size")
            return cls(
                total_size=int(total) if total is not None else None,
                validator=str(raw.get("validator") or ""),
                source=str(raw.get("source") or ""),
                ranges=merge_ranges(ranges),
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return cls()

    def save(self, path: Path) -> None:
        payload = {
            "total_size": self.total_size,
            "validator": self.validator,
            "source": self.source,
            "ranges": merge_ranges(self.ranges),
        }
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(path)

    @property
    def covered_bytes(self) -> int:
        return sum(end - start + 1 for start, end in merge_ranges(self.ranges))

    @property
    def complete(self) -> bool:
        if self.total_size is None or self.total_size <= 0:
            return False
        merged = merge_ranges(self.ranges)
        return merged == [[0, self.total_size - 1]]


def merge_ranges(ranges: list[list[int]]) -> list[list[int]]:
    if not ranges:
        return []
    ordered = sorted(([int(start), int(end)] for start, end in ranges), key=lambda x: x[0])
    merged: list[list[int]] = [ordered[0]]
    for start, end in ordered[1:]:
        previous = merged[-1]
        if start <= previous[1] + 1:
            previous[1] = max(previous[1], end)
        else:
            merged.append([start, end])
    return merged


def is_probable_mp4(path: Path) -> bool:
    try:
        if path.stat().st_size < 12:
            return False
        with path.open("rb") as stream:
            header = stream.read(64)
        return b"ftyp" in header[4:32]
    except OSError:
        return False


def _header_map(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(key).casefold(): str(value) for key, value in raw.items()}


def _source_id(url: str) -> str:
    try:
        parsed = urlsplit(url)
        return f"{parsed.scheme}://{parsed.hostname or ''}{parsed.path}"
    except ValueError:
        return ""


def _is_target_media(url: str, mime_type: str) -> bool:
    try:
        path = urlsplit(url).path.casefold()
    except ValueError:
        return False
    return path.endswith("/ssmovie.mp4") and (
        not mime_type or "video/mp4" in mime_type.casefold()
    )


@dataclass(slots=True)
class _ActiveSegment:
    request_id: str
    start: int
    declared_end: int | None
    total: int | None
    stream: object
    bytes_written: int = 0


class PassiveMediaDownloader:
    """Save only bytes Chrome naturally receives for ``ssmovie.mp4``.

    It does not export cookies, replay requests, invent Referer values, request
    missing ranges, or handle DRM/segmented media. Completion is reported only
    when Content-Range/Content-Length and collected byte ranges prove that the
    entire MP4 was received.
    """

    def __init__(
        self,
        stop_signal: StopSignal,
        log: Callable[[str], None],
        progress: Callable[[int, int | None], None],
    ) -> None:
        self.stop_signal = stop_signal
        self.log = log
        self.progress = progress
        self._session: CDPSession | None = None
        self._part_path: Path | None = None
        self._manifest_path: Path | None = None
        self._manifest = RangeManifest()
        self._active: dict[str, _ActiveSegment] = {}
        self._target_seen = False
        self._last_data_at = 0.0
        self._error = ""

    def _check_stop(self) -> None:
        if self.stop_signal.is_set():
            raise OperationStopped("사용자가 현재 작업을 중지했습니다.")

    def _prepare_target(self, target: Path) -> DownloadResult | None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and is_probable_mp4(target):
            return DownloadResult(
                path=target,
                bytes_written=target.stat().st_size,
                total_bytes=target.stat().st_size,
                skipped=True,
                message="이미 다운로드된 파일",
            )
        if target.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = target.with_name(f"{target.name}.corrupt-{stamp}")
            target.replace(backup)
            self.log(f"기존 파일이 MP4로 확인되지 않아 보존 이름으로 이동했습니다: {backup.name}")

        self._part_path = partial_download_path(target)
        self._manifest_path = self._part_path.with_name(self._part_path.name + ".json")
        self._manifest = RangeManifest.load(self._manifest_path)
        if self._manifest.ranges and not self._part_path.exists():
            self._manifest = RangeManifest()
            self._save_manifest()
        elif self._part_path.exists() and not self._manifest.ranges:
            self._reset_partial()
        if self._manifest.complete and self._part_path.exists():
            # A complete manifest is not sufficient when the file itself is
            # over/undersized (for example after a stale or sparse write).
            if self._part_path.stat().st_size == (self._manifest.total_size or 0) and is_probable_mp4(
                self._part_path
            ):
                os.replace(self._part_path, target)
                self._remove_manifest()
                return DownloadResult(
                    path=target,
                    bytes_written=target.stat().st_size,
                    total_bytes=target.stat().st_size,
                    message="완료된 임시파일 복구",
                )
        return None

    def _reset_partial(self) -> None:
        assert self._part_path is not None
        with self._part_path.open("wb"):
            pass
        self._manifest = RangeManifest()
        self._save_manifest()

    def _save_manifest(self) -> None:
        assert self._manifest_path is not None
        self._manifest.save(self._manifest_path)

    def _remove_manifest(self) -> None:
        if self._manifest_path and self._manifest_path.exists():
            self._manifest_path.unlink()

    def _on_response(self, event: dict[str, object]) -> None:
        if self._session is None or self._part_path is None:
            return
        response = event.get("response")
        if not isinstance(response, dict):
            return
        url = str(response.get("url") or "")
        mime_type = str(response.get("mimeType") or "")
        if not _is_target_media(url, mime_type):
            return
        status = int(float(response.get("status") or 0))
        if status not in (200, 206):
            self._error = f"영상 서버가 HTTP {status}로 응답했습니다."
            return

        request_id = str(event.get("requestId") or "")
        if not request_id or request_id in self._active:
            return
        headers = _header_map(response.get("headers"))
        if headers.get("content-encoding", "").casefold() not in ("", "identity"):
            self._error = "압축된 미디어 응답은 안전하게 검증할 수 없습니다."
            return

        start = 0
        declared_end: int | None = None
        total: int | None = None
        content_range = headers.get("content-range", "")
        range_match = CONTENT_RANGE_RE.match(content_range.strip())
        if range_match:
            start = int(range_match.group(1))
            declared_end = int(range_match.group(2))
            if range_match.group(3) != "*":
                total = int(range_match.group(3))
        elif status == 200:
            try:
                total = int(headers["content-length"])
                declared_end = total - 1
            except (KeyError, ValueError):
                total = None
        else:
            self._error = "부분 응답의 Content-Range를 확인할 수 없습니다."
            return

        source = _source_id(url)
        validator = headers.get("etag") or headers.get("last-modified") or ""
        incompatible = (
            (self._manifest.total_size is not None and total is not None and self._manifest.total_size != total)
            or (self._manifest.validator and validator and self._manifest.validator != validator)
            or (self._manifest.source and source and self._manifest.source != source)
        )
        if incompatible:
            self.log("영상 버전이 달라 기존 임시 조각을 초기화합니다.")
            self._reset_partial()

        if total is not None:
            self._manifest.total_size = total
        if validator:
            self._manifest.validator = validator
        if source:
            self._manifest.source = source
        self._save_manifest()

        try:
            result = self._session.send(
                "Network.streamResourceContent", {"requestId": request_id}
            )
            buffered = base64.b64decode(result.get("bufferedData", "") or "")
            stream = self._part_path.open("r+b" if self._part_path.exists() else "w+b")
            stream.seek(start)
            if buffered:
                stream.write(buffered)
            segment = _ActiveSegment(
                request_id=request_id,
                start=start,
                declared_end=declared_end,
                total=total,
                stream=stream,
                bytes_written=len(buffered),
            )
            self._active[request_id] = segment
            self._target_seen = True
            self._last_data_at = time.monotonic()
            self.progress(self._manifest.covered_bytes + len(buffered), total)
        except Exception as exc:
            self._error = f"Chrome 미디어 스트림을 열지 못했습니다: {type(exc).__name__}"

    def _on_data(self, event: dict[str, object]) -> None:
        request_id = str(event.get("requestId") or "")
        segment = self._active.get(request_id)
        if segment is None:
            return
        encoded = event.get("data")
        if not encoded:
            return
        try:
            data = base64.b64decode(str(encoded))
            segment.stream.write(data)  # type: ignore[attr-defined]
            segment.bytes_written += len(data)
            self._last_data_at = time.monotonic()
            self.progress(
                self._manifest.covered_bytes + segment.bytes_written,
                self._manifest.total_size,
            )
        except Exception as exc:
            self._error = f"미디어 조각 저장에 실패했습니다: {type(exc).__name__}"

    def _finish_segment(self, request_id: str, failed: bool = False) -> None:
        segment = self._active.pop(request_id, None)
        if segment is None:
            return
        try:
            segment.stream.flush()  # type: ignore[attr-defined]
            segment.stream.close()  # type: ignore[attr-defined]
        except OSError:
            pass
        if segment.bytes_written > 0:
            actual_end = segment.start + segment.bytes_written - 1
            if segment.total is not None and actual_end >= segment.total:
                self._error = "수신한 영상 조각의 범위가 서버가 알린 크기를 초과했습니다."
                return
            self._manifest.ranges.append([segment.start, actual_end])
            self._manifest.ranges = merge_ranges(self._manifest.ranges)
            self._save_manifest()
            self.progress(self._manifest.covered_bytes, self._manifest.total_size)
        if (
            not failed
            and segment.declared_end is not None
            and segment.bytes_written != segment.declared_end - segment.start + 1
        ):
            self.log("Chrome이 영상 응답 전체를 받기 전에 연결을 종료해 임시 조각으로 보관합니다.")

    def _on_finished(self, event: dict[str, object]) -> None:
        self._finish_segment(str(event.get("requestId") or ""), failed=False)

    def _on_failed(self, event: dict[str, object]) -> None:
        self._finish_segment(str(event.get("requestId") or ""), failed=True)

    def _detach(self) -> None:
        for request_id in list(self._active):
            self._finish_segment(request_id, failed=True)
        if self._session is not None:
            try:
                self._session.detach()
            except Exception:
                pass
            self._session = None

    def capture(
        self,
        page: Page,
        target: Path,
        trigger: Callable[[], None],
        nudge: Callable[[], None] | None = None,
        *,
        start_timeout_seconds: float = 30.0,
        stall_timeout_seconds: float = 60.0,
        overall_timeout_seconds: float = 3_600.0,
    ) -> DownloadResult:
        existing = self._prepare_target(target)
        if existing is not None:
            return existing

        self._target_seen = False
        self._last_data_at = time.monotonic()
        self._error = ""
        self._session = page.context.new_cdp_session(page)
        self._session.on("Network.responseReceived", self._on_response)
        self._session.on("Network.dataReceived", self._on_data)
        self._session.on("Network.loadingFinished", self._on_finished)
        self._session.on("Network.loadingFailed", self._on_failed)
        self._session.send("Network.enable")
        self._session.send("Network.setCacheDisabled", {"cacheDisabled": True})
        started_at = time.monotonic()
        nudged = False
        try:
            trigger()
            while True:
                self._check_stop()
                now = time.monotonic()
                page.wait_for_timeout(250)
                if self._error:
                    raise DownloadIncompleteError(self._error)
                if self._manifest.complete and not self._active:
                    assert self._part_path is not None
                    if (
                        self._manifest.total_size is None
                        or self._part_path.stat().st_size != self._manifest.total_size
                    ):
                        raise DownloadIncompleteError(
                            "임시파일 크기와 확인된 전체 크기가 달라 보존합니다."
                        )
                    if not is_probable_mp4(self._part_path):
                        raise DownloadIncompleteError(
                            "전체 크기는 맞지만 MP4 헤더를 확인하지 못했습니다. 임시파일을 보존합니다."
                        )
                    os.replace(self._part_path, target)
                    self._remove_manifest()
                    return DownloadResult(
                        path=target,
                        bytes_written=target.stat().st_size,
                        total_bytes=self._manifest.total_size,
                        message="다운로드 완료",
                    )
                if not self._target_seen and now - started_at >= start_timeout_seconds:
                    if nudge is not None and not nudged:
                        self.log("영상 요청이 없어 재생 버튼을 잠깐 눌러 요청만 시작합니다.")
                        nudge()
                        nudged = True
                        started_at = now
                        continue
                    raise DownloadIncompleteError(
                        "페이지에서 ssmovie.mp4 요청을 발견하지 못했습니다."
                    )
                if self._target_seen and not self._active and now - self._last_data_at >= 2.0:
                    raise DownloadIncompleteError(
                        "Chrome이 받은 범위만 임시파일로 보존했습니다. 전체 파일 요청이 아니어서 보류합니다."
                    )
                if self._active and now - self._last_data_at >= stall_timeout_seconds:
                    raise DownloadIncompleteError(
                        "영상 데이터 수신이 오래 멈춰 임시파일로 보존했습니다."
                    )
                if now - started_at >= overall_timeout_seconds:
                    raise DownloadIncompleteError(
                        "다운로드 제한 시간을 넘겨 임시파일로 보존했습니다."
                    )
        finally:
            self._detach()
