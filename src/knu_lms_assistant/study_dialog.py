"""New-download-only configuration; existing videos are never processed."""
from __future__ import annotations

from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from .study_store import deletion_consent, output_directory


class StudyDialog:
    def __init__(self, app):
        self.app = app
        self.window = tk.Toplevel(app.root)
        self.window.title("학습자료 만들기")
        self.window.geometry("690x400")
        self.window.resizable(False, False)
        self.window.transient(app.root)
        self.window.grab_set()
        self.kind = tk.StringVar(value="online" if app._courses_ready else "repair")
        self.engine = tk.StringVar(value=app.config.study_engine_root)
        self.language = tk.StringVar(value=app.config.study_language)
        self.device = tk.StringVar(value=app.config.study_device)
        outer = ttk.Frame(self.window, padding=18)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="결과물: 주차별 MD 1개 + 강의별 M4A 1개",
                  font=("맑은 고딕", 12, "bold")).pack(anchor="w")
        ttk.Label(outer, text="다운로드 → 음성 추출 → 전사 → 검증 후 MP4 자동 삭제\n"
                  "처리 완료·제외 강의는 다시 받지 않습니다. 새로 받는 영상만 처리합니다.",
                  wraplength=640).pack(anchor="w", pady=(6, 12))
        for label, value in (("LMS에서 새 강의 받기 → 음성·전사본 생성", "online"),
                             ("이 기능으로 새로 받은 자료 이어서 처리·문서 복구", "repair")):
            button = ttk.Radiobutton(outer, text=label, variable=self.kind, value=value)
            button.pack(anchor="w", pady=2)
            if value == "online" and not app._courses_ready:
                button.configure(state="disabled")
        engine_row = ttk.Frame(outer)
        engine_row.pack(fill="x")
        ttk.Label(engine_row, text="기존 Whisper 환경").pack(side="left")
        ttk.Entry(engine_row, textvariable=self.engine, width=43).pack(side="left", padx=8)
        ttk.Button(engine_row, text="찾기", command=self.choose_engine).pack(side="left")
        language_row = ttk.Frame(outer)
        language_row.pack(fill="x", pady=8)
        ttk.Label(language_row, text="인식 언어").pack(side="left")
        ttk.Combobox(language_row, textvariable=self.language, values=("en", "ko", "auto"),
                     state="readonly", width=8).pack(side="left", padx=8)
        ttk.Label(language_row, text="전사 장치").pack(side="left", padx=(8, 0))
        ttk.Combobox(language_row, textvariable=self.device, values=("cuda", "cpu"),
                     state="readonly", width=8).pack(side="left", padx=8)
        ttk.Label(language_row, text="large-v3").pack(side="left")
        ttk.Label(outer, text="필수 결과물 검증 후 이 작업으로 받은 MP4를 자동으로 영구 삭제합니다.").pack(anchor="w")
        ttk.Label(outer, text="영상 화면은 복구할 수 없습니다. 음성과 전사본은 남습니다.\n"
                  "190MB를 넘는 음성·전사 실패 등 예외는 원본을 보존하고 보류합니다.",
                  wraplength=630).pack(anchor="w", pady=6)
        ttk.Button(outer, text="시작", command=self.start).pack(side="right", pady=8)
        ttk.Button(outer, text="취소", command=self.window.destroy).pack(side="right", padx=8, pady=8)

    def choose_engine(self):
        folder = filedialog.askdirectory(parent=self.window, title="기존 .venv / models / cuda_libs가 있는 폴더")
        if folder:
            self.engine.set(folder)

    def start(self):
        engine = Path(self.engine.get().strip())
        if not (engine / ".venv" / "Scripts" / "python.exe").is_file():
            messagebox.showwarning("전사 환경 확인", "기존 Whisper 가상환경 Python을 찾지 못했습니다.",
                                   parent=self.window)
            return
        app = self.app
        root = output_directory(Path(app.config.download_root), app.config.course_name)
        token = deletion_consent(root, self.kind.get())
        if app.config.study_delete_consent != token:
            if not messagebox.askyesno("검증 후 원본 MP4 영구 삭제 동의",
                f"대상: 이 기능으로 새로 다운로드하는 강의 / {app.config.course_name}\n"
                f"결과 위치: {root}\n\n"
                "이 작업으로 새로 받은 MP4만 정리합니다. 기존 영상은 처리하지 않습니다.\n"
                "전체 음성·전사본·주차 문서를 검증한 뒤 휴지통을 거치지 않고 삭제합니다.\n"
                "음성과 전사본으로 슬라이드·판서 등 영상 화면을 복원할 수 없습니다.\n"
                "중간고사 파일과 기존 전사 환경은 변경하지 않습니다.\n\n동의하고 진행할까요?",
                parent=self.window):
                return
            app.config.study_delete_consent = token
        app.config.study_engine_root = str(engine)
        app.config.study_language = self.language.get()
        app.config.study_device = self.device.get()
        try:
            app.config.save()
        except OSError:
            messagebox.showerror("설정 저장 실패", "설정을 저장하지 못했습니다.", parent=self.window)
            return
        payload = {"course_name": app.config.course_name, "download_root": app.config.download_root,
                   "source_kind": self.kind.get(), "delete_sources": True,
                   "delete_consent": token}
        self.window.destroy()
        from .events import CommandName
        app._submit(CommandName.STUDY, **payload)
