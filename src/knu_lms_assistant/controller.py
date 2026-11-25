from __future__ import annotations

import logging
import queue
import threading
import traceback
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Callable

from .browser_session import BrowserSession
from .config import AppConfig
from .download_playback import DownloadPlaybackPreparation
from .observed_downloader import ObservedRequestDownloader
from .errors import (
    DownloadIncompleteError,
    LmsAssistantError,
    LoginRequiredError,
    MediaObservationError,
    OperationStopped,
    PlaybackStartError,
    StructureChangedError,
)
from .events import AppEvent, Command, CommandName, EventKind
from .lesson_rules import (
    lesson_number,
    lesson_title_without_number,
    select_downloadable_lessons,
    select_watchable_lessons,
)
from .lms_navigator import LmsNavigator, normalize_text, _lesson_url_identity
from .logging_utils import configure_logging
from .models import Lesson
from .paths import build_lesson_path
from .player import VideoPlayer, VideoState
from .resume_prompt import ResumePromptHandler
from .retry_queue import (
    AttendanceRetryPolicy,
    LessonRetryQueue,
    QueueItem,
    QueuePass,
)
from .study_store import (StudyEnvironmentError, StudyError, StudyItem, StudyStore,
                          deletion_consent, output_directory, file_hash, regular_path,
                          validate_segments)
from .study_pipeline import StudyPipeline


class AutomationController:
    """Serialize all Playwright work on one dedicated worker thread."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.events: queue.Queue[AppEvent] = queue.Queue()
        self._commands: queue.Queue[Command] = queue.Queue()
        self._stop = threading.Event()
        self._shutdown = threading.Event()
        self._terminated = threading.Event()
        self._busy_lock = threading.Lock()
        self._busy = False
        self.logger = configure_logging(config.log_dir)
        self._thread = threading.Thread(
            target=self._worker_main,
            name="knu-lms-playwright",
            daemon=False,
        )
        self._thread.start()

    @property
    def busy(self) -> bool:
        with self._busy_lock:
            return self._busy

    def submit(self, name: CommandName, **payload: object) -> bool:
        if name is CommandName.STOP:
            self.request_stop()
            return True
        if name is CommandName.SHUTDOWN:
            self.shutdown()
            return True
        with self._busy_lock:
            if self._busy:
                self._emit(EventKind.LOG, "현재 작업이 끝난 뒤 다시 시도해 주세요.")
                return False
            self._busy = True
        self._stop.clear()
        self._commands.put(Command(name=name, payload=dict(payload)))
        return True

    def request_stop(self) -> None:
        if self.busy:
            self._stop.set()
            self._emit(EventKind.STATUS, "현재 작업을 안전하게 중지하는 중…")

    @property
    def shutdown_complete(self) -> bool:
        return self._terminated.is_set()

    def begin_shutdown(self) -> None:
        if self._shutdown.is_set():
            return
        self._stop.set()
        self._shutdown.set()
        self._commands.put(Command(CommandName.SHUTDOWN))

    def shutdown(self, timeout: float = 45.0) -> bool:
        self.begin_shutdown()
        self._thread.join(timeout=timeout)
        return self._terminated.is_set()

    def _set_idle(self) -> None:
        with self._busy_lock:
            self._busy = False
        self._emit(EventKind.IDLE, "대기 중")

    def _emit(
        self,
        kind: EventKind,
        message: str = "",
        **payload: object,
    ) -> None:
        self.events.put(AppEvent(kind=kind, message=message, payload=dict(payload)))

    def _log(self, message: str) -> None:
        self.logger.info("%s", message)
        self._emit(EventKind.LOG, message)

    def _worker_main(self) -> None:
        browser = BrowserSession(self.config.profile_dir, self.logger)
        while True:
            command = self._commands.get()
            if command.name is CommandName.SHUTDOWN:
                break
            try:
                self._run_command(browser, command)
            except OperationStopped:
                self._log("현재 작업을 중지했습니다.")
                self._emit(EventKind.SUMMARY, "사용자가 작업을 중지했습니다.")
            except LoginRequiredError as exc:
                self._emit(EventKind.ACTION_REQUIRED, str(exc), login_required=True)
            except PlaybackStartError as exc:
                self.logger.warning("Playback start needs user action")
                self._emit(EventKind.ACTION_REQUIRED, str(exc))
            except LmsAssistantError as exc:
                self.logger.warning("Handled automation error: %s", type(exc).__name__)
                self._emit(EventKind.ERROR, str(exc))
            except Exception as exc:
                # Do not persist exception strings: Playwright errors can contain
                # signed URLs, DOM text, cookies or other sensitive page data.
                frames = traceback.extract_tb(exc.__traceback__)
                app_frames = [
                    frame for frame in frames
                    if Path(frame.filename).parent.name == "knu_lms_assistant"
                ]
                location = ""
                if app_frames:
                    frame = app_frames[-1]
                    location = f"{Path(frame.filename).name}:{frame.lineno} ({frame.name})"
                error_type = type(exc).__name__
                self.logger.error("Unexpected automation error: %s at %s", error_type, location)
                self._emit(
                    EventKind.ERROR,
                    f"작업 중 오류가 발생했습니다: {error_type}"
                    + (f" — {location}" if location else "")
                    + "\n이 오류 표시와 직전 작업 기록을 확인해 주세요.",
                    error_type=error_type,
                )
            finally:
                self._set_idle()
        try:
            browser.close()
        except Exception as exc:
            self.logger.error("Browser shutdown error: %s", type(exc).__name__)
        finally:
            self._terminated.set()

    def _run_command(self, browser: BrowserSession, command: Command) -> None:
        if command.name is CommandName.STUDY and command.payload.get("source_kind") == "repair":
            self._study_course(None, None, command.payload)
            return
        previous_context = browser.context
        browser.start()
        navigator = LmsNavigator(
            browser, self._stop,
            readiness_timeout_seconds=self.config.navigation_ready_timeout_seconds,
            log=self._log,
        )
        if command.name is CommandName.OPEN_LOGIN:
            navigator.open_login(str(command.payload.get("base_url") or self.config.base_url))
            self._log(
                "Chrome에서 통합로그인을 완료한 다음 앱의 "
                "② 로그인 확인 · 과목 불러오기를 한 번 누르세요."
            )
            self._emit(
                EventKind.STATUS,
                "Chrome에서 로그인 후 ② 로그인 확인 · 과목 불러오기를 누르세요.",
            )
            return

        if browser.context is not previous_context and browser.current_page().url in ("", "about:blank"):
            # Only initialize a newly created browser. An existing blank page
            # can be in the middle of SSO/navigation; do not restart its request.
            navigator.open_login(self.config.base_url)
        self._emit(EventKind.STATUS, "로그인 완료와 LMS 메뉴가 준비될 때까지 기다리는 중…")
        navigator.wait_until_logged_in(
            timeout_seconds=self.config.navigation_ready_timeout_seconds
        )

        if command.name is CommandName.LOAD_COURSES:
            self._emit(EventKind.STATUS, "로그인을 확인했습니다. 과목 목록을 불러오는 중…")
            courses = navigator.list_courses(
                timeout_seconds=self.config.navigation_ready_timeout_seconds
            )
            self._emit(
                EventKind.COURSES,
                f"과목 {len(courses)}개를 불러왔습니다. 과목과 저장 위치를 선택한 뒤 실행하세요.",
                courses=courses,
            )
            return

        course_name = normalize_text(
            str(command.payload.get("course_name") or self.config.course_name)
        )
        if not course_name:
            raise LmsAssistantError("과목명을 입력해 주세요.")
        if command.name is CommandName.WATCH:
            self._log("실제 시청 모드를 시작합니다. Chrome 창에서 강의를 확인해 주세요.")
            self._log(
                "자동 시청을 우선해 진도 체크 전환 안내를 자동 확인합니다. "
                "다른 기기·창에서 재생 중인 강의의 출석 기록이 중단될 수 있습니다."
            )
            self._watch_course(navigator, browser, course_name)
        elif command.name is CommandName.DOWNLOAD:
            self._log("개인 학습용 다운로드를 시작합니다. 본영상 요청 확인 후 파일을 저장합니다.")
            self._log("다운로드에서는 이어보기 질문에 '아니오'를 선택해 처음부터 재생합니다. 자동 시청의 이어보기는 유지됩니다.")
            self._log(
                "무음으로 시작하며 진도 체크 전환 안내는 자동 확인합니다. "
                "다른 기기·창에서 재생 중인 강의의 출석 기록이 중단될 수 있습니다."
            )
            download_root = Path(
                str(command.payload.get("download_root") or self.config.download_root)
            )
            self._download_course(navigator, browser, course_name, download_root)
        elif command.name is CommandName.STUDY:
            self._study_course(navigator, browser, command.payload)

    def _study_course(self, navigator, browser, payload: dict) -> None:
        course = normalize_text(str(payload.get("course_name") or self.config.course_name))
        base = Path(str(payload.get("download_root") or self.config.download_root))
        root = output_directory(base, course)
        if not course:
            raise StudyError("과목명을 확인해 주세요.")
        kind = payload.get("source_kind", "online")
        if kind not in {"online", "repair"}:
            raise StudyError("학습자료 입력 종류를 확인해 주세요.")
        delete = payload.get("delete_sources") is True
        if delete:
            expected = deletion_consent(root, kind)
            if (payload.get("delete_consent") != expected or
                    self.config.study_delete_consent != expected):
                raise StudyError("이 작업 범위의 MP4 영구 삭제 동의가 필요합니다.")
        local_items = []
        if kind == "repair":
            store = StudyStore(self.config.app_dir / "study_library.sqlite3")
            try:
                local_items = store.registered_items(root)
            finally:
                store.close()
            if not local_items:
                self._emit(EventKind.SUMMARY, "이 기능으로 보관한 학습자료가 아직 없습니다.")
                return
        if local_items and len({item.number for item in local_items}) != len(local_items):
            raise StudyError("같은 강의 번호의 후보가 여러 개입니다. 정확한 파일 하나씩 선택해 주세요.")
        current_label = ""
        def status(message):
            self._emit(EventKind.STATUS, message, reset_progress=True,
                       progress_label="학습자료 준비 중…")
        def progress(done, total):
            self._emit(EventKind.PROGRESS, current_label, current=done, total=total,
                       percent=min(100, done / total * 100) if total else 0, mode="study")
        self._log("새로 받은 강의만 학습자료로 만듭니다. 기존 영상·중간 자료는 전사·삭제하지 않습니다.")
        self._log("결과물은 주차별 MD와 강의별 M4A뿐입니다. 원본은 필수 검증 후에만 정리합니다.")
        handler = (ResumePromptHandler(browser.current_page(), self._log,
                   allow_progress_handoff=True, restart_from_beginning=True)
                   if kind == "online" else None)
        completed = reused = deleted = pending = existing = 0
        held, weeks = [], set()
        previous_wait = getattr(navigator, "on_wait", None)
        try:
            with (handler if handler else nullcontext()) as prompts, \
                    (handler.allow_page_leave() if handler else nullcontext()), \
                    StudyPipeline(self.config, root, self._stop, self._log, status, progress,
                                  delete_sources=delete) as pipeline:
                if kind == "online":
                    navigator.on_wait = prompts.handle_pending
                    all_lessons = navigator.prepare_lesson_list(course)
                    pairs = []
                    for lesson in select_downloadable_lessons(all_lessons):
                        item = StudyItem.from_lesson(lesson, build_lesson_path(base, lesson))
                        excluded = pipeline.store.is_excluded(item.key, item.course_key, item.number)
                        if excluded or item.source.is_file():
                            # Record only the fact it was already present. Do
                            # not read/hash/transcribe/delete the existing MP4.
                            pipeline.store.exclude_existing(item.key)
                            existing += 1
                            self._log(f"{item.number}: 제외 기록에 따라 다운로드·전사하지 않습니다." if excluded
                                      else f"{item.number}: 기존 영상은 그대로 두고 건너뜁니다.")
                            continue
                        staged = root / "_작업중" / item.key[:20] / item.source.name
                        pairs.append((replace(item, source=staged), lesson))
                else:
                    pairs = [(item, None) for item in local_items]
                if not pairs:
                    self._emit(EventKind.SUMMARY, f"새로 처리할 강의가 없습니다. 기존 영상 {existing}개는 그대로 유지합니다.")
                    return
                if len({item.number for item, _ in pairs}) != len(pairs):
                    raise StudyError("같은 강의 번호가 여러 개입니다. 목록을 확인해 주세요.")
                pipeline.register(item for item, _ in pairs)
                for ordinal, (item, lesson) in enumerate(pairs, 1):
                    if self._stop.is_set():
                        self._raise_stopped()
                    current_label = f"[{ordinal}/{len(pairs)}] {item.title}"
                    try:
                        if not pipeline.can_resume(item) and not item.source.is_file():
                            if kind != "online":
                                raise StudyError("원본과 보존 음성을 찾을 수 없습니다.")
                            status(current_label + " 다운로드 준비 중…")
                            self._study_download_one(navigator, browser, lesson, item.source, prompts)
                            pipeline.claim_download(item, expected_duration=lesson.duration_seconds)
                        elif not pipeline.can_resume(item):
                            record = pipeline.store.get(item.key)
                            if not record.get("source_owned"):
                                # Only our private, registered staging path can
                                # recover after a crash between download/claim.
                                pipeline.claim_download(item, expected_duration=(
                                    lesson.duration_seconds if lesson else None))
                        result = pipeline.process(item)
                        completed += 1
                        reused += int(result["reused"])
                        deleted += result["deleted_bytes"]
                        pending += int(result["delete_pending"])
                        weeks.add(result["week"])
                    except (OperationStopped, LoginRequiredError, PlaybackStartError, StudyEnvironmentError):
                        raise
                    except LmsAssistantError as exc:
                        held.append(item.number)
                        self._log(f"{item.title}: {exc} 보류하며 원본은 보존합니다.")
                    except OSError:
                        held.append(item.number)
                        self._log(f"{item.title}: 파일 읽기·쓰기 오류로 보류합니다. 원본은 보존합니다.")
        finally:
            if navigator is not None:
                navigator.on_wait = previous_wait
        self._emit(EventKind.SUMMARY,
            f"학습자료 종료: 완료 {completed}개(재사용 {reused}), 기존 영상 유지 {existing}개, 주차 문서 {len(weeks)}개, "
            f"원본 정리 {deleted / 1024**3:.2f}GB, 삭제 대기 {pending}개, 보류 {len(held)}개\n"
            f"결과 위치: {root}", held=held)

    def _study_download_one(self, navigator, browser, lesson, target: Path, prompts) -> None:
        # Use observed lesson links directly; a brittle "목록으로 이동" click
        # is not required to start processing the next final-exam lesson.
        import shutil
        target.parent.mkdir(parents=True, exist_ok=True)
        controller = self
        class DiskGuard:
            def is_set(self):
                if controller._stop.is_set():
                    return True
                if shutil.disk_usage(target.parent).free < 128 * 1024**2:
                    raise StudyEnvironmentError("저장 공간이 부족해 새 다운로드를 중지합니다. 원본은 보존합니다.")
                return False
        guard = DiskGuard()
        guard.is_set()
        page = browser.current_page()
        def progress(received, total):
            self._emit(EventKind.PROGRESS, lesson.title, current=received, total=total or 0,
                       percent=received / total * 100 if total else 0, mode="download")
        retry_reload = False
        def trigger():
            navigator.open_lesson(lesson)
            if browser.current_page() != page:
                raise PlaybackStartError("강의가 다른 창에서 열렸습니다. 현재 작업 화면을 확인해 주세요.")
            if retry_reload:
                expected = _lesson_url_identity(lesson.url)
                if expected is None or _lesson_url_identity(page.url) != expected:
                    raise StudyError("재시도할 강의 주소가 현재 화면과 다릅니다. 자동 새로고침을 중단합니다.")
                # This runs inside the new request observer, so no request from
                # the reload can be lost. Keep the job-wide popup policy active.
                page.reload(wait_until="commit", timeout=self.config.navigation_ready_timeout_seconds * 1000)
                navigator.open_lesson(lesson)
        for attempt in range(2):
            player = self._video_player(browser, lesson)
            with DownloadPlaybackPreparation(player, prompts, self._log) as preparation:
                def cleanup():
                    if not prompts.blocked_by_unknown_dialog:
                        player.pause()
                    player.release_transition_controls()
                downloader = ObservedRequestDownloader(guard, self._log, progress)
                try:
                    downloader.capture_and_download(page, target, trigger,
                        lambda: preparation.start(timeout_seconds=self.config.media_ready_timeout_seconds),
                        request_timeout_seconds=self.config.media_ready_timeout_seconds,
                        playback_cleanup=cleanup, on_wait=preparation.handle_pending,
                        prompt_count=lambda: prompts.handled_prompt_count,
                        expected_duration_seconds=lesson.duration_seconds)
                    return
                except MediaObservationError:
                    self._log(preparation.describe())
                    if attempt or self._stop.is_set():
                        raise
                    self._log(f"{lesson.title}: 본영상 요청 준비가 멈춰 현재 차시만 한 번 새로 열어 재시도합니다.")
                    retry_reload = True

    def _has_study_archive(self, lesson, download_root: Path) -> bool:
        """A removed MP4 is not a missing download when verified study data remains."""
        database = self.config.app_dir / "study_library.sqlite3"
        if not database.is_file():
            return False
        item = StudyItem.from_lesson(lesson, build_lesson_path(download_root, lesson))
        if item.source.exists():
            return False
        store = StudyStore(database)
        try:
            row = store.get(item.key)
            root = output_directory(download_root, lesson.course_name).resolve()
            if (not row or row.get("root") != str(root) or row.get("status") != "completed"
                    or row.get("stale") or not row.get("source_owned")
                    or row.get("remote_signature", "") != item.remote_signature):
                return False
            audio = regular_path(Path(row["audio"]["path"]), root)
            validate_segments(row["segments"], row["audio"]["duration"] + .25)
            return (audio.is_file() and file_hash(audio, self._stop) == row["audio"]["sha256"]
                    and store.document_valid(row, self._stop))
        finally:
            store.close()

    @staticmethod
    def _same_lesson(left: Lesson, right: Lesson) -> bool:
        left_number, right_number = lesson_number(left), lesson_number(right)
        if left_number is not None and right_number is not None:
            # Display identity wins: 7-extra may carry numeric 4차시 metadata,
            # or that metadata may be absent after refreshing the same list.
            if left_number != right_number:
                return False
        elif left.week is not None and right.week is not None:
            if (left.week, left.sequence) != (right.week, right.sequence):
                return False
        return normalize_text(lesson_title_without_number(left)).casefold() == normalize_text(
            lesson_title_without_number(right)
        ).casefold()

    def _ensure_list(self, navigator: LmsNavigator, course_name: str) -> list[Lesson]:
        current = navigator.collect_lessons(course_name)
        if len(current) >= 2:
            return current
        try:
            navigator.go_to_lesson_list(course_name)
            current = navigator.collect_lessons(course_name)
            if len(current) >= 2:
                return current
        except LoginRequiredError:
            raise
        except StructureChangedError:
            pass
        return navigator.prepare_lesson_list(course_name)

    def _fresh_lesson(
        self,
        navigator: LmsNavigator,
        course_name: str,
        wanted: Lesson,
    ) -> tuple[Lesson, list[Lesson]]:
        lessons = self._ensure_list(navigator, course_name)
        for lesson in lessons:
            if self._same_lesson(lesson, wanted):
                return lesson, lessons
        raise StructureChangedError(
            f"새로 불러온 강의실 목록에서 ''{wanted.title}''을(를) 찾지 못했습니다."
        )

    def _video_player(self, browser: BrowserSession, lesson: Lesson) -> VideoPlayer:
        def report(state: VideoState) -> None:
            self._emit(
                EventKind.PROGRESS,
                lesson.title,
                current=state.current_time,
                total=state.duration,
                percent=state.progress_percent,
                mode="watch",
            )

        return VideoPlayer(
            browser, self._stop, self._log, report,
            expected_duration_seconds=lesson.duration_seconds,
            startup_timeout_seconds=self.config.media_ready_timeout_seconds,
            main_transition_timeout_seconds=self.config.media_ready_timeout_seconds,
        )

    def _confirm_attendance(
        self,
        navigator: LmsNavigator,
        policy: AttendanceRetryPolicy,
        lesson: Lesson | None = None,
    ) -> bool:
        if navigator.wait_for_attendance(0, lesson=lesson):
            self._log("LMS에 이미 '출석'이 표시되어 다음 이동을 준비합니다.")
            return True
        for attempt in policy.attempt_numbers():
            self._emit(EventKind.STATUS, "영상 재생 완료 — LMS 출석 상태 확인 중…")
            self._log(f"학습 상태 확인 {attempt}/{policy.max_attempts}")
            try:
                navigator.click_attendance_check(
                    lesson=lesson, timeout_seconds=min(12.0, self.config.navigation_ready_timeout_seconds),
                )
            except StructureChangedError:
                # An LMS update can show attendance while removing the refresh control.
                if navigator.wait_for_attendance(2, lesson=lesson):
                    self._log("학습 상태 확인 버튼 없이 갱신된 LMS '출석' 표시를 확인했습니다.")
                    return True
                raise
            if navigator.wait_for_attendance(
                max(policy.delay_seconds, self.config.navigation_ready_timeout_seconds),
                lesson=lesson,
            ):
                self._log("LMS의 '출석' 표시를 확인했습니다. 다음 이동을 준비합니다.")
                return True
            if policy.should_retry_after(attempt):
                self._log("출석을 확정하지 못했습니다. 직전 '출석 상태 판독' 결과를 확인하며 다시 시도합니다.")
        return False

    @staticmethod
    def _adjacent_same_week(
        current: QueueItem,
        following: QueueItem,
    ) -> bool:
        left, right = current.lesson, following.lesson
        return (
            current.queue_pass is following.queue_pass
            and left.source_index is not None
            and right.source_index == left.source_index + 1
            and left.week is not None
            and left.week == right.week
        )

    def _leave_or_advance(
        self,
        navigator: LmsNavigator,
        current: QueueItem,
        following: QueueItem | None,
    ) -> bool:
        """Return True when the following lesson is already open via Next."""
        direct = following is not None and navigator.can_open_watch_link(following.lesson) is True
        if (navigator.can_open_watch_link(current.lesson) is True
                and not navigator.current_lesson_matches(current.lesson)):
            # A late LMS update or manual navigation can replace this page.
            # Do not click the controls of whatever happened to open.
            return False
        if (
            following is not None
            and self._adjacent_same_week(current, following)
            and navigator.has_next()
        ):
            short_timeout = min(10.0, self.config.navigation_ready_timeout_seconds) if direct else None
            navigator.click_next(timeout_seconds=short_timeout)
            if navigator.wait_for_current_lesson(
                following.lesson,
                timeout_seconds=short_timeout or self.config.navigation_ready_timeout_seconds,
            ):
                return True
            self._log("다음 버튼으로 대상 화면을 확인하지 못했습니다. 다음 차시의 주소를 다시 확인합니다.")
            return False
        if navigator.has_finish():
            navigator.click_finish(current.lesson.course_name, wait_for_list=not direct)
            return False
        if following is not None:
            return False
        navigator.go_to_lesson_list(current.lesson.course_name)
        return False

    def _safe_leave_or_advance(
        self,
        navigator: LmsNavigator,
        current: QueueItem,
        following: QueueItem | None,
    ) -> bool:
        """Navigate after resolving the queue item, without mutating another item."""
        try:
            return self._leave_or_advance(navigator, current, following)
        except OperationStopped:
            raise
        except LoginRequiredError:
            raise
        except PlaybackStartError:
            # An unknown dialog must not be treated as recoverable navigation:
            # it blocks the current page, not just one queue item.
            raise
        except LmsAssistantError as exc:
            self._log(
                f"{current.lesson.title}: 목록 복귀 중 {exc} "
                "다음 차시의 주소를 다시 확인합니다."
            )
        except Exception as exc:
            # Playwright exceptions may contain signed URLs; retain the type
            # only and recover through the course list on the next iteration.
            self.logger.warning(
                "Post-lesson navigation error for %s: %s",
                current.lesson.lesson_id,
                type(exc).__name__,
            )
            self._log(
                f"{current.lesson.title}: 화면 전환 오류가 있어 "
                "다음 차시의 주소를 다시 확인합니다."
            )
        return False

    def _watch_course(
        self,
        navigator: LmsNavigator,
        browser: BrowserSession,
        course_name: str,
    ) -> None:
        # Attach BEFORE any navigation, and keep it through attendance/Next.
        # Otherwise Chromium can dismiss native resume prompts during the gap
        # between two per-player handlers, stranding only consecutive lessons.
        with ResumePromptHandler(
            browser.current_page(), self._log, allow_progress_handoff=True,
        ) as prompts, prompts.allow_page_leave():
            previous_wait = getattr(navigator, "on_wait", None)
            navigator.on_wait = prompts.handle_pending
            try:
                self._watch_course_with_prompts(navigator, browser, course_name, prompts)
            finally:
                navigator.on_wait = previous_wait

    def _watch_course_with_prompts(
        self, navigator: LmsNavigator, browser: BrowserSession,
        course_name: str, prompts: ResumePromptHandler,
    ) -> None:
        self._emit(EventKind.STATUS, "강의 목록을 읽는 중…")
        all_lessons = navigator.prepare_lesson_list(course_name)
        targets = select_watchable_lessons(all_lessons)
        if not targets:
            self._emit(EventKind.SUMMARY, "현재 접근 가능한 미완료 영상이 없습니다.")
            return
        navigator.remember_watch_list(course_name, all_lessons)

        retry_policy = AttendanceRetryPolicy(
            max_retries=self.config.attendance_retry_count,
            delay_seconds=self.config.attendance_retry_delay_seconds,
        )
        work = LessonRetryQueue(targets)
        current = work.next_item()
        already_open = False
        starting = True
        completed = 0
        while current is not None:
            self._stop.is_set() and self._raise_stopped()
            lesson = current.lesson
            self._emit(
                EventKind.STATUS,
                f"{lesson.title} 시청 준비 중…",
                reset_progress=True,
            )
            fresh = lesson
            opened = already_open
            attended = False
            try:
                if not already_open:
                    if starting:
                        navigator.open_lesson(fresh)
                    elif navigator.can_open_watch_link(lesson) is True:
                        self._log(f"{lesson.title}: 강의 목록에서 확인해 둔 주소로 엽니다.")
                        navigator.open_watch_link(lesson)
                    else:
                        fresh, _ = self._fresh_lesson(navigator, course_name, lesson)
                        if fresh.status.is_complete:
                            self._log(f"{fresh.title}: 목록에서 이미 출석 완료를 확인해 건너뜁니다.")
                            work.mark_attended("목록에서 완료 확인")
                            completed += 1
                            current = work.next_item()
                            continue
                        navigator.open_lesson(fresh)
                    opened = True
                starting = False

                attended = navigator.wait_for_attendance(0, lesson=fresh) is True
                if not attended and current.queue_pass is QueuePass.RETRY:
                    self._log(f"{fresh.title}: 보류 차시를 최종 재시도합니다.")
                    try:
                        navigator.click_attendance_check(lesson=fresh, timeout_seconds=5.0)
                        attended = navigator.wait_for_attendance(
                            min(8.0, self.config.attendance_retry_delay_seconds), lesson=fresh,
                        )
                    except StructureChangedError:
                        # Reconfirm the lesson before starting media after this failed check.
                        attended = navigator.wait_for_attendance(0, lesson=fresh)

                if not attended:
                    player = self._video_player(browser, fresh)
                    try:
                        player.start(replay_if_ended=True, on_wait=prompts.handle_pending)
                        player.wait_until_ended(on_wait=prompts.handle_pending)
                    except OperationStopped:
                        if not prompts.blocked_by_unknown_dialog:
                            player.pause()
                        raise
                    finally:
                        release = getattr(player, "release_transition_controls", None)
                        if callable(release):
                            release()
                    attended = self._confirm_attendance(navigator, retry_policy, fresh)
            except OperationStopped:
                raise
            except LoginRequiredError:
                raise
            except PlaybackStartError:
                # A missing or changed play control is not an attendance
                # failure. Staying on this lesson prevents one UI change
                # from falsely holding every remaining lesson in the course.
                self._log(
                    f"{fresh.title}: 재생을 시작하지 못해 이 차시 화면에서 "
                    "자동 시청을 중지합니다."
                )
                raise
            except LmsAssistantError as exc:
                if not opened:
                    raise PlaybackStartError(
                        f"'{fresh.title}' 화면을 열지 못했습니다. 아직 열지 않은 차시는 보류 처리하지 않습니다. {exc}"
                    ) from exc
                self._log(f"{fresh.title}: {exc} 보류로 기록합니다.")
                attended = False
            except Exception as exc:
                # Browser-side races should hold only this lesson.  Never place
                # exception text in logs because it can contain signed URLs.
                self.logger.warning(
                    "Per-lesson watch error for %s: %s",
                    fresh.lesson_id,
                    type(exc).__name__,
                )
                if not opened:
                    raise PlaybackStartError(
                        f"'{fresh.title}' 화면을 열지 못했습니다. 아직 열지 않은 차시는 보류 처리하지 않습니다."
                    ) from exc
                self._log(
                    f"{fresh.title}: 브라우저 처리 오류로 이 차시만 보류합니다."
                )
                attended = False

            if attended:
                self._log(f"{fresh.title}: 출석 확인 완료")
                work.mark_attended("출석 상태 확인")
                completed += 1
            else:
                work.mark_unconfirmed("출석 상태 미확인")
                if current.queue_pass is QueuePass.PRIMARY:
                    self._log(f"{fresh.title}: 보류 후 전체 종료 뒤 한 번 더 시도합니다.")
                else:
                    self._log(f"{fresh.title}: 최종 보류로 남깁니다.")

            following = work.next_item()
            already_open = (
                self._safe_leave_or_advance(navigator, current, following)
                if opened
                else False
            )
            current = following

        summary = work.summary()
        self._emit(
            EventKind.SUMMARY,
            f"자동 시청 종료: 출석 확인 {completed}개, 최종 보류 {len(summary.final_hold_ids)}개",
            completed=completed,
            held=len(summary.final_hold_ids),
        )

    @staticmethod
    def _raise_stopped() -> None:
        raise OperationStopped("사용자가 현재 작업을 중지했습니다.")

    def _download_course(
        self,
        navigator: LmsNavigator,
        browser: BrowserSession,
        course_name: str,
        download_root: Path,
    ) -> None:
        with ResumePromptHandler(
            browser.current_page(), self._log, allow_progress_handoff=True,
            restart_from_beginning=True,
        ) as prompts, prompts.allow_page_leave():
            previous_wait = getattr(navigator, "on_wait", None)
            navigator.on_wait = prompts.handle_pending
            try:
                self._download_course_with_prompts(
                    navigator, browser, course_name, download_root, prompts,
                )
            finally:
                navigator.on_wait = previous_wait

    def _download_course_with_prompts(
        self, navigator: LmsNavigator, browser: BrowserSession,
        course_name: str, download_root: Path, prompts: ResumePromptHandler,
    ) -> None:
        self._emit(EventKind.STATUS, "다운로드할 강의 목록을 읽는 중…")
        all_lessons = navigator.prepare_lesson_list(course_name)
        targets = select_downloadable_lessons(all_lessons)
        if not targets:
            self._emit(EventKind.SUMMARY, "현재 접근 가능한 다운로드 대상이 없습니다.")
            return

        downloaded = 0
        skipped = 0
        held: list[str] = []
        for ordinal, lesson in enumerate(targets, start=1):
            if self._stop.is_set():
                self._raise_stopped()
            fresh = lesson
            opened = False
            try:
                if self._has_study_archive(lesson, download_root):
                    skipped += 1
                    self._log(f"{lesson.title}: 검증된 음성·전사본이 있어 삭제한 MP4를 다시 받지 않습니다.")
                    continue
                fresh, _ = self._fresh_lesson(navigator, course_name, lesson)
                target = build_lesson_path(download_root, fresh)
                self._emit(
                    EventKind.STATUS,
                    f"[{ordinal}/{len(targets)}] {fresh.title} 다운로드 준비 중…",
                    reset_progress=True,
                )

                def progress(received: int, total: int | None) -> None:
                    percent = received / total * 100.0 if total else 0.0
                    self._emit(
                        EventKind.PROGRESS,
                        fresh.title,
                        current=received,
                        total=total or 0,
                        percent=percent,
                        mode="download",
                    )

                player = self._video_player(browser, fresh)
                capture_page = browser.current_page()
                prompt_baseline = prompts.handled_prompt_count

                def trigger() -> None:
                    nonlocal opened
                    # Both prompt handling and request observation are active
                    # before the FIRST lesson load. Do not initialize twice.
                    navigator.open_lesson(fresh)
                    opened = True
                    if browser.current_page() != capture_page:
                        raise PlaybackStartError(
                            "강의가 별도 창으로 열려 현재 화면의 영상 요청을 확인할 수 없습니다. "
                            "해당 창을 확인한 뒤 다시 시작해 주세요."
                        )

                def nudge() -> None:
                    # KNU plays a short loader before attaching the lecture.
                    # Let that transition finish; the downloader cleans up
                    # playback after verifying the main media request.
                    preparation.start(
                        timeout_seconds=self.config.media_ready_timeout_seconds,
                    )

                downloader = ObservedRequestDownloader(
                    self._stop,
                    self._log,
                    progress,
                )
                with DownloadPlaybackPreparation(player, prompts, self._log) as preparation:
                    def cleanup() -> None:
                        # Unrelated browser confirmations must stay available
                        # for the user; DOM evaluation would block behind them.
                        if not prompts.blocked_by_unknown_dialog:
                            player.pause()
                        release = getattr(player, "release_transition_controls", None)
                        if callable(release):
                            release()

                    try:
                        result = downloader.capture_and_download(
                            capture_page,
                            target,
                            trigger,
                            nudge,
                            request_timeout_seconds=self.config.media_ready_timeout_seconds,
                            playback_cleanup=cleanup,
                            on_wait=preparation.handle_pending,
                            prompt_count=lambda: prompts.handled_prompt_count - prompt_baseline,
                            expected_duration_seconds=fresh.duration_seconds,
                        )
                    except DownloadIncompleteError:
                        self._log(preparation.describe())
                        raise
                if result.skipped:
                    skipped += 1
                    self._log(f"{fresh.title}: 기존 파일을 건너뜁니다.")
                else:
                    downloaded += 1
                    self._log(f"{fresh.title}: {result.path.name} 저장 완료")
            except DownloadIncompleteError as exc:
                held.append(fresh.title)
                self._log(f"{fresh.title}: {exc}")
            except OperationStopped:
                raise
            except LoginRequiredError:
                raise
            except PlaybackStartError:
                self._log(
                    f"{fresh.title}: 재생 또는 팝업 확인이 필요해 "
                    "이 차시 화면에서 다운로드를 중지합니다."
                )
                raise
            except LmsAssistantError as exc:
                held.append(fresh.title)
                self._log(f"{fresh.title}: {exc} 이 영상만 보류합니다.")
            except Exception as exc:
                held.append(fresh.title)
                self.logger.warning(
                    "Per-lesson download error for %s: %s",
                    fresh.lesson_id,
                    type(exc).__name__,
                )
                self._log(
                    f"{fresh.title}: 브라우저 처리 오류로 이 영상만 보류합니다."
                )
            if opened:
                navigator.require_logged_in()
                try:
                    # The job-wide scope accepts only Chrome's typed leave
                    # warning; unknown confirmations still stop the workflow.
                    # Successful files remain verified before this navigation.
                    navigator.go_to_lesson_list(course_name)
                except StructureChangedError:
                    # The next iteration can recover through course navigation.
                    pass

        self._emit(
            EventKind.SUMMARY,
            (
                f"다운로드 종료: 새 파일 {downloaded}개, 기존 파일 {skipped}개, "
                f"보류 {len(held)}개"
            ),
            downloaded=downloaded,
            skipped=skipped,
            held=held,
        )
