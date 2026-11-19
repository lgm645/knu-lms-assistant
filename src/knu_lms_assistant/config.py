from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


APP_DIR_NAME = "KnuLmsAssistant"
DEFAULT_BASE_URL = "https://canvas.knu.ac.kr/"
DEFAULT_COURSE_NAME = "신호및시스템 | 006 분반"


def _bounded_seconds(value: Any, default: float, minimum: float, maximum: float) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(seconds):
        return default
    return max(minimum, min(maximum, seconds))


def local_app_data_dir() -> Path:
    """Return a private, non-roaming directory for session and settings data."""
    root = os.environ.get("LOCALAPPDATA")
    if root:
        return Path(root) / APP_DIR_NAME
    return Path.home() / "AppData" / "Local" / APP_DIR_NAME


def default_download_root() -> Path:
    return Path.home() / "Videos" / "KNU LMS"


@dataclass(slots=True)
class AppConfig:
    base_url: str = DEFAULT_BASE_URL
    course_name: str = DEFAULT_COURSE_NAME
    download_root: str = str(default_download_root())
    attendance_retry_count: int = 3
    attendance_retry_delay_seconds: float = 5.0
    navigation_timeout_seconds: float = 30.0
    media_request_timeout_seconds: float = 30.0
    # A new field also upgrades existing settings files containing the old
    # 30-second values; changing only their defaults would not do that.
    slow_network_grace_seconds: float = 90.0
    study_engine_root: str = r"C:\SS_Whisper"
    study_language: str = "en"
    study_device: str = "cuda"
    study_delete_consent: str = ""

    @property
    def navigation_ready_timeout_seconds(self) -> float:
        return _bounded_seconds(self.navigation_timeout_seconds, 30.0, 5.0, 300.0) + self._network_grace

    @property
    def media_ready_timeout_seconds(self) -> float:
        return _bounded_seconds(self.media_request_timeout_seconds, 30.0, 5.0, 300.0) + self._network_grace

    @property
    def _network_grace(self) -> float:
        return _bounded_seconds(self.slow_network_grace_seconds, 90.0, 0.0, 300.0)

    @property
    def app_dir(self) -> Path:
        return local_app_data_dir()

    @property
    def profile_dir(self) -> Path:
        return self.app_dir / "chrome-profile"

    @property
    def settings_path(self) -> Path:
        return self.app_dir / "settings.json"

    @property
    def log_dir(self) -> Path:
        return self.app_dir / "logs"

    def save(self) -> None:
        self.app_dir.mkdir(parents=True, exist_ok=True)
        payload = asdict(self)
        temporary = self.settings_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(self.settings_path)

    @classmethod
    def load(cls) -> "AppConfig":
        path = local_app_data_dir() / "settings.json"
        if not path.exists():
            return cls()
        try:
            raw: Any = json.loads(path.read_text(encoding="utf-8"))
            allowed = cls.__dataclass_fields__.keys()
            values = {key: raw[key] for key in allowed if key in raw}
            config = cls(**values)
            config.attendance_retry_count = max(0, min(10, int(config.attendance_retry_count)))
            config.attendance_retry_delay_seconds = max(
                1.0, min(60.0, float(config.attendance_retry_delay_seconds))
            )
            if config.study_language not in ("en", "ko", "auto"):
                config.study_language = "en"
            if config.study_device not in ("cuda", "cpu"):
                config.study_device = "cuda"
            if not isinstance(config.study_engine_root, str) or not config.study_engine_root.strip():
                config.study_engine_root = r"C:\SS_Whisper"
            if not isinstance(config.study_delete_consent, str):
                config.study_delete_consent = ""
            return config
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return cls()
