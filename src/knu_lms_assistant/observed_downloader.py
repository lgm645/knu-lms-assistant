from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import urlsplit

from playwright.sync_api import Frame, Page, Request

from .downloader import DownloadResult
from .errors import DownloadIncompleteError, MediaObservationError, OperationStopped
from .paths import partial_download_path
from .media_selection import is_main_duration, is_mp4_url
from .request_diagnostics import RequestCaptureDiagnostics


CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)
UNSATISFIED_RANGE_RE = re.compile(r"^bytes\s+\*/(\d+)$", re.IGNORECASE)
HOP_BY_HOP_HEADERS = {
    "connection",
    "content-length",
    "host",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


class StopSignal(Protocol):
    def is_set(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class ObservedMediaRequest:
    url: str
    headers: dict[str, str]


@dataclass(frozen=True, slots=True)
class ResumeMetadata:
    """Non-secret identity proof for one sequential partial download."""

    url_sha256: str
    validator_sha256: str
    total_size: int | None
    full_url_sha256: str = ""

    @classmethod
    def load(cls, path: Path) -> ResumeMetadata | None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            url_digest = str(raw["url_sha256"])
            validator_digest = str(raw["validator_sha256"])
            full_url_digest = str(raw.get("full_url_sha256") or "")
            total_raw = raw.get("total_size")
            total = int(total_raw) if total_raw is not None else None
            hex_pattern = re.compile(r"^[0-9a-f]{64}$")
            if not hex_pattern.fullmatch(url_digest):
                return None
            if validator_digest and not hex_pattern.fullmatch(validator_digest):
                return None
            if full_url_digest and not hex_pattern.fullmatch(full_url_digest):
                return None
            if total is not None and total <= 0:
                return None
            return cls(url_digest, validator_digest, total, full_url_digest)
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None

    def save(self, path: Path) -> None:
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "url_sha256": self.url_sha256,
                    "validator_sha256": self.validator_sha256,
                    "total_size": self.total_size,
                    "full_url_sha256": self.full_url_sha256,
                },
                ensure_ascii=True,
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(temporary, path)


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.casefold()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return scheme, (parsed.hostname or "").casefold(), port


def _resource_url(url: str) -> str:
    parsed = urlsplit(url)
    return parsed._replace(fragment="").geturl()


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _url_digest(url: str) -> str:
    # Signed query tokens commonly rotate between sessions. Bind a partial to
    # the exact origin/path, then require the response validator and total size
    # to match before appending any new bytes.
    parsed = urlsplit(_resource_url(url))
    scheme, host, port = _origin(url)
    identity = json.dumps(
        [scheme, host, port, parsed.path],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return _sha256_text(identity)


def _full_url_digest(url: str) -> str:
    """Hash the full effective URL for validator-free resume fallback."""
    return _sha256_text(_resource_url(url))


def _validator_digest(headers: object) -> str:
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return ""
    for name in ("ETag", "Last-Modified"):
        value = str(getter(name, "") or "")
        if value:
            return _sha256_text(f"{name.casefold()}:{value}")
    return ""


def is_mp4_request(request: Request) -> bool:
    if request.method.casefold() != "get":
        return False
    try:
        return is_mp4_url(request.url)
    except ValueError:
        return False


def validate_mp4_structure(path: Path) -> bool:
    """Validate top-level MP4 boxes without decoding copyrighted media."""
    try:
        file_size = path.stat().st_size
        if file_size < 16:
            return False
        seen: set[bytes] = set()
        offset = 0
        boxes = 0
        with path.open("rb") as stream:
            while offset < file_size:
                if file_size - offset < 8:
                    return False
                stream.seek(offset)
                header = stream.read(8)
                if len(header) != 8:
                    return False
                box_size = int.from_bytes(header[:4], "big")
                box_type = header[4:8]
                header_size = 8
                if box_size == 1:
                    extended = stream.read(8)
                    if len(extended) != 8:
                        return False
                    box_size = int.from_bytes(extended, "big")
                    header_size = 16
                elif box_size == 0:
                    box_size = file_size - offset
                if box_size < header_size or offset + box_size > file_size:
                    return False
                seen.add(box_type)
                offset += box_size
                boxes += 1
                if boxes > 100_000:
                    return False
        return offset == file_size and b"ftyp" in seen and b"mdat" in seen and b"moov" in seen
    except OSError:
        return False


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_origin: tuple[str, str, int | None]) -> None:
        super().__init__()
        self.allowed_origin = allowed_origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if _origin(newurl) != self.allowed_origin:
            raise urllib.error.HTTPError(
                newurl,
                code,
                "교차 사이트 리디렉션을 거부했습니다.",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class ObservedRequestDownloader:
    """Stream an exact media request observed in the authenticated browser.

    The URL and authentication/referrer headers can only originate from the
    selected lesson's real Chrome request. They remain in memory, are sent only
    to the same origin, and are never logged or persisted.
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
        self._last_progress_at = 0.0

    def _report_progress(
        self,
        received: int,
        total: int | None,
        *,
        force: bool = False,
    ) -> None:
        now = time.monotonic()
        if force or now - self._last_progress_at >= 0.2:
            self._last_progress_at = now
            self.progress(received, total)

    @staticmethod
    def _visible_media_sources(
        page: Page, expected_duration_seconds: float | None = None, *,
        request_frame: Frame | None = None,
    ) -> set[str]:
        sources: set[str] = set()
        scoped_sources: set[str] = set()
        script = r"""
        () => Array.from(document.querySelectorAll('video')).flatMap(video => {
          const rect = video.getBoundingClientRect();
          const style = getComputedStyle(video);
          if (rect.width <= 0 || rect.height <= 0 || style.display === 'none' ||
              style.visibility === 'hidden') return [];
          // Configured sources can name the lecture while a loading clip is
          // active. Only currentSrc proves which media was actually selected.
          const source = video.currentSrc;
          return /^https:\/\//i.test(source || '') ? [{
            source, duration: video.duration, readyState: video.readyState
          }] : [];
        })
        """
        frames = page.frames
        if request_frame is not None:
            if request_frame not in frames or request_frame.page != page:
                return set()
        for frame in frames:
            try:
                for value in frame.evaluate(script):
                    if not isinstance(value, dict):
                        continue
                    source = value.get("source")
                    if not isinstance(source, str) or not is_mp4_url(source):
                        continue
                    if value.get("readyState", 0) < 1 or not is_main_duration(
                        value.get("duration"), expected_duration_seconds,
                    ):
                        continue
                    if urlsplit(source).scheme.casefold() == "https":
                        selected_source = _resource_url(source)
                        sources.add(selected_source)
                        if frame == request_frame:
                            scoped_sources.add(selected_source)
            except Exception:
                continue
        if request_frame is not None:
            return scoped_sources if len(sources) == 1 else set()
        return sources

    def _check_stop(self) -> None:
        if self.stop_signal.is_set():
            raise OperationStopped("사용자가 현재 작업을 중지했습니다.")

    def observe(
        self,
        page: Page,
        trigger: Callable[[], None],
        nudge: Callable[[], None] | None,
        timeout_seconds: float,
        on_wait: Callable[[], object] | None = None,
        prompt_count: Callable[[], int] | None = None,
        expected_duration_seconds: float | None = None,
    ) -> ObservedMediaRequest:
        captured: dict[str, Request] = {}
        diagnostics = RequestCaptureDiagnostics(prompt_count)

        def on_request(request: Request) -> None:
            phase = diagnostics.record(request, page)
            if not is_mp4_request(request):
                return
            try:
                parsed = urlsplit(request.url)
                frame = request.frame
                if (
                    parsed.scheme.casefold() != "https"
                    or not parsed.hostname
                    or frame.page != page
                    or frame not in page.frames
                ):
                    return
                captured[_resource_url(request.url)] = request
                diagnostics.accepted(phase)
                if len(captured) > 64:
                    del captured[next(iter(captured))]
            except Exception:
                # Service worker requests have no page frame to verify.
                return

        context = page.context
        context.on("request", on_request)
        try:
            trigger()
            observation_started_at = time.monotonic()
            deadline = observation_started_at + timeout_seconds
            # Player startup can synchronously wait for a slow iframe/loader.
            # Reserve another bounded phase for the actual media request. Only
            # the single nudge may extend the deadline; popup loops cannot keep
            # resetting it forever.
            hard_deadline = observation_started_at + 2 * timeout_seconds
            nudge_at = time.monotonic() + 3.0
            nudged = False
            while time.monotonic() < deadline:
                self._check_stop()
                # A resume question may appear only AFTER the short loading
                # clip finishes, well after nudge() has returned.
                if on_wait is not None and on_wait():
                    # The same main source may be loaded behind an asynchronous
                    # resume dialog. Let its normal confirmation finish first.
                    page.wait_for_timeout(200)
                    continue
                sources = self._visible_media_sources(
                    page, expected_duration_seconds,
                ) if captured else set()
                # More than one different visible main source is ambiguous.
                if len(sources) != 1:
                    sources = set()
                retry_observation = False
                for observed_url, request in tuple(captured.items()):
                    if observed_url not in sources:
                        continue
                    try:
                        frame = request.frame
                    except Exception:
                        continue
                    if observed_url not in self._visible_media_sources(
                        page, expected_duration_seconds, request_frame=frame,
                    ):
                        continue
                    try:
                        headers = request.all_headers()
                    except Exception as exc:
                        raise DownloadIncompleteError(
                            "브라우저의 정상 영상 요청 정보를 읽지 못했습니다."
                        ) from exc
                    self._check_stop()
                    # Header retrieval may pump browser events. Recheck after
                    # it so a source transition cannot validate stale media.
                    if observed_url not in self._visible_media_sources(
                        page, expected_duration_seconds, request_frame=frame,
                    ):
                        continue
                    # Header/source reads can pump browser events and open the
                    # next popup in a resume -> handoff chain. Recheck before
                    # committing to a request, then restart the OUTER loop to
                    # revalidate the source after all confirmations have closed.
                    if on_wait is not None and on_wait():
                        retry_observation = True
                        break
                    self._check_stop()
                    # Prompt discovery itself performs browser round trips.
                    # Do not accept the earlier source snapshot if that scan
                    # allowed the player to transition to a different clip.
                    if observed_url not in self._visible_media_sources(
                        page, expected_duration_seconds, request_frame=frame,
                    ):
                        retry_observation = True
                        break
                    self._check_stop()
                    # Fixed counters only; no browser round trip or credentials.
                    for line in diagnostics.summary(success=True):
                        self.log(line)
                    self.log(
                        "다운로드 본영상 확인: 현재 영상 요청과 강의 길이를 대조했습니다."
                        if expected_duration_seconds is not None else
                        "다운로드 본영상 확인: 현재 영상 요청을 대조하고 짧은 로딩 영상을 제외했습니다."
                    )
                    return ObservedMediaRequest(
                        url=request.url,
                        headers={str(key): str(value) for key, value in headers.items()},
                    )
                if retry_observation:
                    page.wait_for_timeout(200)
                    continue
                if not nudged and nudge is not None and time.monotonic() >= nudge_at:
                    self.log("재생 버튼을 누르고 본영상 주소가 확인될 때까지 기다립니다.")
                    nudged = True
                    nudge()
                    self._check_stop()
                    deadline = min(
                        hard_deadline,
                        max(deadline, time.monotonic() + timeout_seconds),
                    )
                page.wait_for_timeout(200)
            self._check_stop()
        finally:
            try:
                context.remove_listener("request", on_request)
            except Exception:
                pass
        for line in diagnostics.summary(success=False) + diagnostics.inspect_sources(page):
            self.log(line)
        self._check_stop()
        if not captured:
            raise MediaObservationError(
                "브라우저에서 다운로드 가능한 HTTPS MP4 요청을 발견하지 못했습니다."
            )
        raise MediaObservationError(
            "화면에 로드된 본영상의 길이·현재 주소와 MP4 요청이 일치하지 않아 저장을 보류합니다."
        )

    @staticmethod
    def _request_headers(observed: ObservedMediaRequest, offset: int) -> dict[str, str]:
        headers = {
            key: value
            for key, value in observed.headers.items()
            if key.casefold() not in HOP_BY_HOP_HEADERS
            and key.casefold() != "accept-encoding"
            and not key.startswith(":")
        }
        headers["Range"] = f"bytes={offset}-"
        headers["Accept-Encoding"] = "identity"
        return headers

    @staticmethod
    def _corrupt_backup(target: Path) -> Path:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        candidate = target.with_name(f"{target.name}.corrupt-{stamp}")
        counter = 1
        while candidate.exists():
            candidate = target.with_name(f"{target.name}.corrupt-{stamp}-{counter}")
            counter += 1
        return candidate

    def _prepare_target(self, target: Path) -> DownloadResult | None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            return None
        if validate_mp4_structure(target):
            size = target.stat().st_size
            return DownloadResult(
                path=target,
                bytes_written=size,
                total_bytes=size,
                skipped=True,
                message="검증된 기존 MP4",
            )
        backup = self._corrupt_backup(target)
        target.replace(backup)
        self.log(f"불완전한 기존 파일을 보존 이름으로 이동했습니다: {backup.name}")
        return None

    @staticmethod
    def _metadata_path(part: Path) -> Path:
        return part.with_name(part.name + ".json")

    def _preserve_partial(self, part: Path, metadata_path: Path, message: str) -> None:
        backup_name = ""
        if part.exists():
            backup = self._corrupt_backup(part)
            part.replace(backup)
            backup_name = backup.name
        if metadata_path.exists():
            metadata_backup = self._corrupt_backup(metadata_path)
            metadata_path.replace(metadata_backup)
        if backup_name:
            self.log(f"{message}: {backup_name}")

    def _prepare_resume(
        self,
        observed: ObservedMediaRequest,
        target: Path,
    ) -> tuple[Path, Path, int, ResumeMetadata | None]:
        part = partial_download_path(target)
        metadata_path = self._metadata_path(part)
        if not part.exists():
            if metadata_path.exists():
                metadata_path.unlink()
            return part, metadata_path, 0, None

        metadata = ResumeMetadata.load(metadata_path)
        part_size = part.stat().st_size
        identity_proof = bool(
            metadata
            and (
                metadata.validator_sha256
                or (
                    metadata.full_url_sha256
                    and metadata.full_url_sha256 == _full_url_digest(observed.url)
                )
            )
        )
        resumable = (
            part_size > 0
            and self._has_ftyp_prefix(part)
            and metadata is not None
            and metadata.url_sha256 == _url_digest(observed.url)
            and identity_proof
            and metadata.total_size is not None
            and part_size <= metadata.total_size
        )
        if resumable:
            return part, metadata_path, part_size, metadata

        self._preserve_partial(
            part,
            metadata_path,
            "영상 식별 정보를 확인할 수 없는 임시파일을 보존했습니다",
        )
        return part, metadata_path, 0, None

    def download(
        self,
        observed: ObservedMediaRequest,
        target: Path,
        *,
        network_timeout_seconds: float = 45.0,
    ) -> DownloadResult:
        self._check_stop()
        self._last_progress_at = 0.0
        existing = self._prepare_target(target)
        if existing is not None:
            return existing

        part, metadata_path, offset, resume_metadata = self._prepare_resume(
            observed,
            target,
        )

        headers = self._request_headers(observed, offset)
        opener = urllib.request.build_opener(
            _SameOriginRedirectHandler(_origin(observed.url))
        )
        request = urllib.request.Request(observed.url, headers=headers, method="GET")
        try:
            response = opener.open(request, timeout=network_timeout_seconds)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and offset:
                total = self._unsatisfied_total(exc.headers.get("Content-Range", ""))
                if (
                    resume_metadata is not None
                    and total == offset
                    and resume_metadata.total_size == total
                    and validate_mp4_structure(part)
                ):
                    os.replace(part, target)
                    metadata_path.unlink(missing_ok=True)
                    return DownloadResult(
                        path=target,
                        bytes_written=total,
                        total_bytes=total,
                        message="이어받기 완료 상태 확인",
                    )
                self._preserve_partial(
                    part,
                    metadata_path,
                    "서버 범위와 맞지 않는 임시파일을 보존하고 처음부터 다시 받습니다",
                )
                return self.download(
                    observed,
                    target,
                    network_timeout_seconds=network_timeout_seconds,
                )
            raise DownloadIncompleteError(
                f"영상 서버가 HTTP {exc.code}로 응답했습니다."
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise DownloadIncompleteError(
                "영상 서버 연결에 실패했습니다. 임시파일은 이어받기용으로 보존합니다."
            ) from exc

        with response:
            status = int(getattr(response, "status", response.getcode()))
            content_type = response.headers.get("Content-Type", "").casefold()
            if content_type and "video/mp4" not in content_type:
                raise DownloadIncompleteError(
                    "서버 응답이 MP4가 아니어서 저장을 중단했습니다."
                )
            content_range = response.headers.get("Content-Range", "")
            response_validator = _validator_digest(response.headers)
            expected_total: int | None = None
            if status == 206:
                match = CONTENT_RANGE_RE.match(content_range.strip())
                if not match or int(match.group(1)) != offset:
                    raise DownloadIncompleteError(
                        "서버의 이어받기 범위가 요청과 달라 저장을 중단했습니다."
                    )
                range_start = int(match.group(1))
                range_end = int(match.group(2))
                expected_total = int(match.group(3))
                if range_end < range_start or range_end >= expected_total:
                    raise DownloadIncompleteError(
                        "서버의 이어받기 범위 크기가 올바르지 않아 저장을 중단했습니다."
                    )
                expected_response_bytes = range_end - range_start + 1
                mode = "ab"
            elif status == 200:
                offset = 0
                mode = "wb"
                try:
                    expected_total = int(response.headers.get("Content-Length", ""))
                except ValueError:
                    expected_total = None
                expected_response_bytes = expected_total
            else:
                raise DownloadIncompleteError(
                    f"영상 서버가 HTTP {status}로 응답했습니다."
                )

            if offset and mode == "ab":
                if response_validator:
                    identity_changed = (
                        resume_metadata is None
                        or not resume_metadata.validator_sha256
                        or response_validator != resume_metadata.validator_sha256
                    )
                else:
                    identity_changed = (
                        resume_metadata is None
                        or bool(resume_metadata.validator_sha256)
                        or not resume_metadata.full_url_sha256
                        or resume_metadata.full_url_sha256
                        != _full_url_digest(observed.url)
                    )
                incompatible_resume = (
                    resume_metadata is None
                    or identity_changed
                    or expected_total != resume_metadata.total_size
                )
                if incompatible_resume:
                    response.close()
                    self._preserve_partial(
                        part,
                        metadata_path,
                        "영상 버전이 달라 기존 임시파일을 보존하고 처음부터 다시 받습니다",
                    )
                    return self.download(
                        observed,
                        target,
                        network_timeout_seconds=network_timeout_seconds,
                    )

            ResumeMetadata(
                url_sha256=_url_digest(observed.url),
                validator_sha256=response_validator,
                total_size=expected_total,
                full_url_sha256=_full_url_digest(observed.url),
            ).save(metadata_path)

            received_this_request = 0
            try:
                with part.open(mode) as output:
                    # HTTPResponse.read(n) may wait to fill a large buffer on
                    # a slow connection. read1 consumes the next available
                    # chunk, keeping progress and cancellation responsive.
                    read_chunk = getattr(response, "read1", None)
                    if not callable(read_chunk):
                        read_chunk = response.read
                    while True:
                        self._check_stop()
                        try:
                            chunk = read_chunk(64 * 1024)
                        except (OSError, urllib.error.URLError, http.client.HTTPException) as exc:
                            self._check_stop()
                            raise DownloadIncompleteError(
                                "영상 데이터를 기다리다가 연결이 지연되거나 끊겼습니다. "
                                "받은 임시파일은 이어받기용으로 보존합니다."
                            ) from exc
                        if not chunk:
                            break
                        output.write(chunk)
                        received_this_request += len(chunk)
                        self._report_progress(
                            offset + received_this_request,
                            expected_total,
                        )
                    output.flush()
                    os.fsync(output.fileno())
            except OperationStopped:
                raise
            except OSError as exc:
                raise DownloadIncompleteError(
                    "파일 저장에 실패했습니다. 디스크 공간과 폴더 권한을 확인해 주세요."
                ) from exc

        final_size = part.stat().st_size
        if expected_response_bytes is not None and received_this_request != expected_response_bytes:
            raise DownloadIncompleteError(
                "서버가 알린 범위보다 적은 데이터만 받아 임시파일로 보존했습니다."
            )
        if expected_total is None or final_size != expected_total:
            raise DownloadIncompleteError(
                "영상 전체 크기를 검증할 수 없어 임시파일로 보존했습니다."
            )
        if not validate_mp4_structure(part):
            raise DownloadIncompleteError(
                "파일 크기는 맞지만 MP4 구조 검증에 실패해 임시파일로 보존했습니다."
            )
        self._report_progress(final_size, expected_total, force=True)
        os.replace(part, target)
        metadata_path.unlink(missing_ok=True)
        return DownloadResult(
            path=target,
            bytes_written=final_size,
            total_bytes=expected_total,
            message="다운로드 완료",
        )

    def capture_and_download(
        self,
        page: Page,
        target: Path,
        trigger: Callable[[], None],
        nudge: Callable[[], None] | None,
        *,
        request_timeout_seconds: float = 30.0,
        playback_cleanup: Callable[[], None] | None = None,
        on_wait: Callable[[], object] | None = None,
        prompt_count: Callable[[], int] | None = None,
        expected_duration_seconds: float | None = None,
    ) -> DownloadResult:
        existing = self._prepare_target(target)
        if existing is not None:
            return existing
        try:
            observed = self.observe(
                page, trigger, nudge, request_timeout_seconds, on_wait=on_wait,
                prompt_count=prompt_count,
                expected_duration_seconds=expected_duration_seconds,
            )
        except BaseException:
            if playback_cleanup is not None:
                try:
                    playback_cleanup()
                except Exception:
                    self.log("영상 일시정지에 실패했습니다. 브라우저에서 재생 상태를 확인해 주세요.")
            raise
        if playback_cleanup is not None:
            try:
                playback_cleanup()
            except Exception as exc:
                raise DownloadIncompleteError(
                    "영상 일시정지에 실패해 다운로드를 중단했습니다. 브라우저를 확인해 주세요."
                ) from exc
        return self.download(observed, target)

    @staticmethod
    def _has_ftyp_prefix(path: Path) -> bool:
        try:
            with path.open("rb") as stream:
                header = stream.read(32)
            return b"ftyp" in header[4:32]
        except OSError:
            return False

    @staticmethod
    def _unsatisfied_total(value: str) -> int | None:
        match = UNSATISFIED_RANGE_RE.match(value.strip())
        return int(match.group(1)) if match else None
