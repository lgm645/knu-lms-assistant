from __future__ import annotations

import hashlib
from collections import Counter, OrderedDict
from typing import Callable
from urllib.parse import unquote, urlsplit

from playwright.sync_api import Page, Request
from .media_selection import is_mp4_url


def source_kind(url: str) -> tuple[str, str]:
    """Return fixed labels only, never a host, filename, path or query value."""
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.casefold()
        scheme = scheme if scheme in {"https", "http", "blob", "data"} else "other"
        path = parsed.path.casefold()
        decoded_path = unquote(parsed.path).casefold()
        if not url:
            return "empty", "empty"
        if scheme in {"blob", "data"}:
            return scheme, "other"
        if path.endswith("/ssmovie.mp4"):
            kind = "ssmovie"
        elif decoded_path.endswith("/ssmovie.mp4"):
            kind = "encoded_ssmovie"
        elif decoded_path.endswith(".mp4"):
            kind = "other_mp4"
        elif decoded_path.endswith((".m3u8", ".mpd")):
            kind = "manifest"
        else:
            kind = "other"
        return scheme, kind
    except (TypeError, ValueError):
        return "invalid", "other"


def _key(url: str) -> str:
    parsed = urlsplit(url)
    value = parsed._replace(fragment="").geturl()
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class RequestCaptureDiagnostics:
    """Observation only. Never authorizes a download or reads request headers.

    Keep bounded URL hashes in memory to correlate the final currentSrc with
    events, including events excluded by the downloader. Counters use the
    number of prompts confirmed at event delivery, not causal timing claims.
    """

    MAX_RECORDS = 256
    MAX_SOURCES = 4

    def __init__(self, prompt_count: Callable[[], int] | None = None) -> None:
        self.prompt_count = prompt_count
        self.counts: Counter[str] = Counter()
        self.phases = [Counter(), Counter(), Counter(), Counter()]
        self.records: OrderedDict[str, str] = OrderedDict()

    def _phase(self) -> int:
        try:
            if self.prompt_count is not None:
                value = self.prompt_count()
                if type(value) is int and value >= 0:
                    return min(value, 2)
        except Exception:
            pass
        return 3

    def record(self, request: Request, page: Page) -> int:
        phase = self._phase()
        try:
            try:
                frame = request.frame
            except Exception:
                self.counts["unbound"] += 1
                return phase
            if frame.page != page:
                self.counts["other_page"] += 1
                return phase
            if frame not in page.frames:
                self.counts["detached"] += 1
                return phase
            self.counts["page"] += 1
            scheme, kind = source_kind(request.url)
            candidate = kind in {"ssmovie", "encoded_ssmovie", "other_mp4", "manifest"}
            candidate = candidate or getattr(request, "resource_type", "") == "media"
            if candidate:
                self.phases[phase]["candidate"] += 1
                self.counts["candidate"] += 1
            if request.method.casefold() != "get":
                reason = "GET 아님"
            elif not is_mp4_url(request.url):
                reason = "MP4 경로 아님"
            elif scheme != "https":
                reason = "HTTPS 아님"
            elif not urlsplit(request.url).hostname:
                reason = "호스트 미확인"
            else:
                reason = "수집 조건 일치"
            key = _key(request.url)
            self.records[key] = reason
            self.records.move_to_end(key)
            if len(self.records) > self.MAX_RECORDS:
                self.records.popitem(last=False)
                self.counts["evicted"] += 1
        except Exception:
            self.counts["read_error"] += 1
        return phase

    def accepted(self, phase: int) -> None:
        self.counts["accepted"] += 1
        self.phases[phase]["accepted"] += 1

    def summary(self, *, success: bool) -> list[str]:
        outcome = "요청 확인" if success else "시간 초과"
        totals = (
            f"다운로드 요청 진단: {outcome} / 현재 페이지 요청 {self.counts['page']}개"
            f" / 영상 후보 {self.counts['candidate']}개 / 수집 {self.counts['accepted']}개"
            f" / 프레임 미확인 {self.counts['unbound']}개"
            f" / 다른 페이지 {self.counts['other_page']}개"
            f" / 분리 프레임 {self.counts['detached']}개"
            f" / 진단 읽기 실패 {self.counts['read_error']}개."
        )
        labels = ["처리 확인 전", "1개 처리 후", "2개 이상 처리 후", "계수 미연결"]
        phases = " / ".join(
            f"{label}(후보 {counts['candidate']}, 수집 {counts['accepted']})"
            for label, counts in zip(labels, self.phases)
            if counts or (label == "처리 확인 전" and self.prompt_count is not None)
        )
        return [totals, "다운로드 팝업별 요청 진단: " + (phases or "관측 없음") + "."]

    def source_line(self, source: str, *, paused: bool, ended: bool) -> str:
        scheme, kind = source_kind(source)
        scheme_labels = {"https": "HTTPS", "http": "HTTP", "blob": "blob",
                         "data": "data", "empty": "소스 없음", "invalid": "주소 해석 실패"}
        kind_labels = {"ssmovie": "ssmovie.mp4", "encoded_ssmovie": "인코딩된 ssmovie.mp4",
                       "other_mp4": "다른 MP4 이름", "manifest": "재생목록 확장자",
                       "empty": "미선택"}
        try:
            reason = self.records.get(_key(source), "관측 기록 없음")
        except (TypeError, ValueError):
            reason = "주소 해석 실패"
        state = "종료" if ended else "일시정지" if paused else "재생 중"
        return (
            "다운로드 소스 진단: " + scheme_labels.get(scheme, "기타 방식")
            + " / " + kind_labels.get(kind, "기타 경로")
            + f" / {state} / 요청={reason}"
            + (" (최근 256개 기준)" if self.counts["evicted"] else "") + "."
        )

    def inspect_sources(self, page: Page) -> list[str]:
        """Read only selected media; do not play, seek, reload or fetch it."""
        script = """() => Array.from(document.querySelectorAll('video')).filter(v => {
            const r = v.getBoundingClientRect(), s = getComputedStyle(v);
            return r.width > 0 && r.height > 0 && s.display !== 'none' &&
                   s.visibility !== 'hidden';
        }).slice(0, 4).map(v => ({source: v.currentSrc || '',
                                paused: v.paused, ended: v.ended}))"""
        result: list[str] = []
        errors = 0
        try:
            for frame in page.frames:
                try:
                    for item in frame.evaluate(script):
                        if not isinstance(item, dict) or not isinstance(item.get("source"), str):
                            continue
                        result.append(self.source_line(
                            item["source"], paused=item.get("paused") is True,
                            ended=item.get("ended") is True,
                        ))
                        if len(result) == self.MAX_SOURCES:
                            return result
                except Exception:
                    errors += 1
        except Exception:
            errors += 1
        if not result:
            result.append("다운로드 소스 진단: 보이는 영상 소스를 확인하지 못했습니다.")
        if errors:
            result.append(f"다운로드 소스 진단: 읽기 실패 프레임 {errors}개.")
        return result
