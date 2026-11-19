from __future__ import annotations

import os
import queue
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import __version__
from .config import AppConfig
from .controller import AutomationController
from .events import AppEvent, CommandName, EventKind
from .study_store import output_directory


def _clock(seconds: float) -> str:
    value = max(0, int(seconds))
    hours, remainder = divmod(value, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _size(value: float) -> str:
    amount = max(0.0, value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TB"


class KnuLmsAssistantApp:
    POLL_MS = 150
    MAX_EVENTS_PER_POLL = 200

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.config = AppConfig.load()
        self.controller = AutomationController(self.config)
        self.status_var = tk.StringVar(value="대기 중")
        self.course_var = tk.StringVar(value=self.config.course_name)
        self.download_var = tk.StringVar(value=self.config.download_root)
        self.progress_text_var = tk.StringVar(value="작업을 선택해 주세요.")
        self.login_hint_var = tk.StringVar(
            value="① Chrome 열기 → Chrome에서 통합로그인 → ② 로그인 확인 · 과목 불러오기"
        )
        self._courses_ready = False
        self._closing = False
        self._build_window()
        self._set_busy(False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(self.POLL_MS, self._poll_events)

    def _build_window(self) -> None:
        self.root.title(f"KNU 강의 도우미 v{__version__}")
        self.root.geometry("940x840")
        self.root.minsize(850, 770)

        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Title.TLabel", font=("맑은 고딕", 18, "bold"))
        style.configure("Subtitle.TLabel", font=("맑은 고딕", 10))
        style.configure("Status.TLabel", font=("맑은 고딕", 10, "bold"))
        style.configure("Action.TButton", padding=(12, 8))

        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="KNU 강의 도우미", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            outer,
            text=(
                "실제 시청 중 1배속 재생과 차시 전환을 돕고, "
                "허용된 강의를 주차별 전사본과 음성으로 보관합니다."
            ),
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 14))

        login_box = ttk.LabelFrame(outer, text="로그인 및 과목 불러오기", padding=12)
        login_box.pack(fill="x", pady=(0, 10))
        login_buttons = ttk.Frame(login_box)
        login_buttons.pack(fill="x")
        self.login_button = ttk.Button(
            login_buttons,
            text="① Chrome 열기 / 통합 로그인",
            style="Action.TButton",
            command=self._open_login,
        )
        self.login_button.pack(side="left")
        self.courses_button = ttk.Button(
            login_buttons,
            text="② 로그인 확인 · 과목 불러오기",
            style="Action.TButton",
            command=self._load_courses,
        )
        self.courses_button.pack(side="left", padx=(8, 0))
        ttk.Label(
            login_box,
            textvariable=self.login_hint_var,
            wraplength=740,
        ).pack(anchor="w", pady=(10, 0))

        settings_box = ttk.LabelFrame(outer, text="과목 및 저장 위치", padding=12)
        settings_box.pack(fill="x", pady=(0, 10))
        settings_box.columnconfigure(1, weight=1)
        ttk.Label(settings_box, text="과목명").grid(row=0, column=0, sticky="w", padx=(0, 10))
        self.course_combo = ttk.Combobox(
            settings_box,
            textvariable=self.course_var,
            state="normal",
            font=("맑은 고딕", 10),
        )
        self.course_combo.grid(row=0, column=1, columnspan=2, sticky="ew")
        ttk.Label(settings_box, text="저장 위치").grid(
            row=1, column=0, sticky="w", padx=(0, 10), pady=(10, 0)
        )
        self.download_entry = ttk.Entry(settings_box, textvariable=self.download_var)
        self.download_entry.grid(row=1, column=1, sticky="ew", pady=(10, 0))
        self.folder_button = ttk.Button(
            settings_box, text="찾아보기", command=self._choose_download_folder
        )
        self.folder_button.grid(row=1, column=2, padx=(8, 0), pady=(10, 0))

        action_box = ttk.LabelFrame(outer, text="③ 자동 시청 · 학습자료 만들기", padding=12)
        action_box.pack(fill="x", pady=(0, 10))
        action_controls = ttk.Frame(action_box)
        action_controls.pack(fill="x")
        self.watch_button = ttk.Button(
            action_controls,
            text="▶ 자동 시청 시작",
            style="Action.TButton",
            command=self._start_watch,
        )
        self.watch_button.pack(side="left")
        self.study_button = ttk.Button(
            action_controls,
            text="학습자료 만들기",
            style="Action.TButton",
            command=self._open_study,
        )
        self.study_button.pack(side="left", padx=(8, 0))
        self.stop_button = ttk.Button(
            action_controls,
            text="■ 현재 작업 중지",
            style="Action.TButton",
            command=self.controller.request_stop,
        )
        self.stop_button.pack(side="right")

        action_guidance = ttk.Label(
            action_box,
            text=(
                "학습자료: 다운로드 → 음성 추출 → 전사 → 검증 후 MP4 자동 삭제.\n"
                "주차별 MD와 강의별 M4A만 보관합니다. 처리 완료·제외 강의는 다시 받지 않습니다.\n"
                "모두 무음으로 시작합니다. 이어보기는 자동 시청 '예', 학습자료 생성 '아니오'입니다.\n"
                "두 모드 모두 진도 체크 전환과 작업 중 Chrome 나가기 경고를 자동 확인합니다.\n"
                "현재 앱을 우선하므로 다른 기기·창의 출석 기록이 중단될 수 있습니다. 사용자 일시정지는 유지됩니다."
            ),
            foreground="#555555",
            wraplength=740,
        )
        action_guidance.pack(anchor="w", fill="x", pady=(10, 0))
        action_box.bind(
            '<Configure>',
            lambda event: action_guidance.configure(wraplength=max(220, event.width - 32)),
        )

        progress_box = ttk.LabelFrame(outer, text="진행 상태", padding=12)
        progress_box.pack(fill="x", pady=(0, 10))
        ttk.Label(progress_box, textvariable=self.status_var, style="Status.TLabel").pack(
            anchor="w"
        )
        self.progress = ttk.Progressbar(
            progress_box, orient="horizontal", mode="determinate", maximum=100
        )
        self.progress.pack(fill="x", pady=(8, 5))
        ttk.Label(progress_box, textvariable=self.progress_text_var).pack(anchor="w")

        log_box = ttk.LabelFrame(outer, text="작업 기록", padding=8)
        log_box.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            log_box,
            height=12,
            wrap="word",
            state="disabled",
            font=("맑은 고딕", 9),
            background="#fbfbfb",
        )
        scrollbar = ttk.Scrollbar(log_box, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        footer = ttk.Frame(outer)
        footer.pack(fill="x", pady=(8, 0))
        ttk.Label(
            footer,
            text="출석 확인 실패: 최초 확인 + 3회 재시도 → 보류 → 전체 종료 후 한 번 더 재생",
            foreground="#555555",
        ).pack(side="left")
        ttk.Button(footer, text="학습자료 폴더 열기", command=self._open_download_folder).pack(
            side="right"
        )

    def _set_busy(self, busy: bool) -> None:
        normal = "disabled" if busy else "normal"
        for button in (
            self.login_button,
            self.courses_button,
            self.folder_button,
        ):
            button.configure(state=normal)
        action_state = "normal" if self._courses_ready and not busy else "disabled"
        self.watch_button.configure(state=action_state)
        # Local/repair jobs do not require an LMS login.
        self.study_button.configure(state="disabled" if busy else "normal")
        self.course_combo.configure(state="disabled" if busy else "normal")
        self.download_entry.configure(state="disabled" if busy else "normal")
        self.stop_button.configure(state="normal" if busy else "disabled")

    def _save_settings(self) -> bool:
        course = self.course_var.get().strip()
        folder = self.download_var.get().strip()
        if not course:
            messagebox.showwarning("과목명 필요", "과목명을 입력해 주세요.", parent=self.root)
            return False
        if not folder:
            messagebox.showwarning(
                "저장 위치 필요", "다운로드 저장 위치를 선택해 주세요.", parent=self.root
            )
            return False
        self.config.course_name = course
        self.config.download_root = folder
        try:
            self.config.save()
        except OSError:
            messagebox.showerror(
                "설정 저장 실패",
                "설정 파일을 저장하지 못했습니다. 저장 위치 권한을 확인해 주세요.",
                parent=self.root,
            )
            return False
        return True

    def _submit(self, name: CommandName, **payload: object) -> None:
        if self.controller.submit(name, **payload):
            self._set_busy(True)
            self.progress["value"] = 0
            self.progress_text_var.set("새 작업 준비 중…")

    def _open_login(self) -> None:
        self._courses_ready = False
        self.login_hint_var.set("Chrome에서 로그인 후 ②를 한 번 누르세요. LMS 화면 준비까지 자동으로 기다립니다.")
        self._submit(CommandName.OPEN_LOGIN, base_url=self.config.base_url)

    def _load_courses(self) -> None:
        self._courses_ready = False
        self.login_hint_var.set("로그인 완료와 과목 목록을 확인 중입니다. 버튼을 다시 누르지 않아도 됩니다.")
        self._submit(CommandName.LOAD_COURSES)

    def _start_watch(self) -> None:
        if not self._courses_ready:
            return
        if not self._save_settings():
            return
        self._submit(CommandName.WATCH, course_name=self.config.course_name)

    def _open_study(self) -> None:
        if not self._save_settings():
            return
        from .study_dialog import StudyDialog
        StudyDialog(self)

    def _choose_download_folder(self) -> None:
        initial = Path(self.download_var.get()).expanduser()
        selected = filedialog.askdirectory(
            parent=self.root,
            title="학습자료 저장 위치",
            initialdir=str(initial if initial.exists() else Path.home()),
        )
        if selected:
            self.download_var.set(selected)
            self._save_settings()

    def _open_download_folder(self) -> None:
        course = self.course_var.get().strip() or self.config.course_name
        folder = output_directory(Path(self.download_var.get()).expanduser(), course)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(folder)  # type: ignore[attr-defined]
        except OSError:
            messagebox.showerror(
                "폴더 열기 실패",
                "저장 폴더를 열지 못했습니다.",
                parent=self.root,
            )

    def _append_log(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{stamp}] {message}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _poll_events(self) -> None:
        try:
            for _ in range(self.MAX_EVENTS_PER_POLL):
                event = self.controller.events.get_nowait()
                self._handle_event(event)
        except queue.Empty:
            pass
        if not self._closing:
            self.root.after(self.POLL_MS, self._poll_events)

    def _handle_event(self, event: AppEvent) -> None:
        if event.kind is EventKind.LOG:
            self._append_log(event.message)
        elif event.kind is EventKind.STATUS:
            self.status_var.set(event.message)
            if event.payload.get("reset_progress"):
                self.progress["value"] = 0
                self.progress_text_var.set(str(event.payload.get("progress_label") or "본영상 준비 중…"))
        elif event.kind is EventKind.PROGRESS:
            percent = max(0.0, min(100.0, float(event.payload.get("percent") or 0)))
            self.progress["value"] = percent
            mode = str(event.payload.get("mode") or "")
            current = float(event.payload.get("current") or 0)
            total = float(event.payload.get("total") or 0)
            if mode == "download":
                detail = f"{event.message} — {_size(current)}"
                if total:
                    detail += f" / {_size(total)} ({percent:.1f}%)"
            else:
                detail = f"{event.message} — {_clock(current)}"
                if total:
                    detail += f" / {_clock(total)} ({percent:.1f}%)"
            self.progress_text_var.set(detail)
        elif event.kind is EventKind.COURSES:
            courses = [str(value) for value in event.payload.get("courses", [])]
            self._courses_ready = bool(courses)
            self.login_hint_var.set(
                "준비 완료 — 과목과 저장 위치를 선택한 뒤 ③에서 원하는 작업을 시작하세요."
                if courses else "과목을 불러오지 못했습니다. Chrome의 LMS 화면을 확인한 뒤 ②를 누르세요."
            )
            self.status_var.set(event.message)
            self.course_combo.configure(values=courses)
            current = self.course_var.get().strip().casefold()
            if courses and not any(current in item.casefold() for item in courses):
                self.course_var.set(courses[0])
            self._append_log(event.message)
        elif event.kind is EventKind.SUMMARY:
            self.status_var.set(event.message)
            self._append_log(event.message)
            if not self._closing:
                messagebox.showinfo("작업 결과", event.message, parent=self.root)
        elif event.kind is EventKind.ACTION_REQUIRED:
            if event.payload.get("login_required"):
                self._courses_ready = False
                self.login_hint_var.set("Chrome에서 통합로그인을 완료한 뒤 ② 로그인 확인 · 과목 불러오기를 누르세요.")
            self.status_var.set("사용자 확인 필요")
            self._append_log(event.message)
            if not self._closing:
                messagebox.showinfo("사용자 확인 필요", event.message, parent=self.root)
        elif event.kind is EventKind.ERROR:
            self.status_var.set("오류")
            self._append_log(event.message)
            if not self._closing:
                messagebox.showerror("오류", event.message, parent=self.root)
        elif event.kind is EventKind.IDLE:
            if not self._courses_ready:
                self.login_hint_var.set("Chrome에서 로그인 후 ② 로그인 확인 · 과목 불러오기를 누르세요.")
            if not self._closing:
                self._set_busy(False)
            if self.status_var.get().endswith("…"):
                self.status_var.set(event.message)

    def _on_close(self) -> None:
        if self._closing:
            return
        if self.controller.busy and not messagebox.askyesno(
            "작업 중",
            "현재 작업을 중지하고 프로그램을 종료할까요?",
            parent=self.root,
        ):
            return
        self._closing = True
        self.status_var.set("종료 중…")
        self._set_busy(True)
        self.stop_button.configure(state="disabled")
        self.controller.begin_shutdown()
        self.root.after(100, self._poll_shutdown)

    def _poll_shutdown(self) -> None:
        try:
            for _ in range(self.MAX_EVENTS_PER_POLL):
                event = self.controller.events.get_nowait()
                self._handle_event(event)
        except queue.Empty:
            pass
        if self.controller.shutdown_complete:
            self.root.destroy()
            return
        self.root.after(150, self._poll_shutdown)


def main() -> None:
    root = tk.Tk()
    KnuLmsAssistantApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
