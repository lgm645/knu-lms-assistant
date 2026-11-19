from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class CommandName(str, Enum):
    OPEN_LOGIN = "open_login"
    LOAD_COURSES = "load_courses"
    WATCH = "watch"
    DOWNLOAD = "download"
    STUDY = "study"
    STOP = "stop"
    SHUTDOWN = "shutdown"


class EventKind(str, Enum):
    LOG = "log"
    STATUS = "status"
    COURSES = "courses"
    PROGRESS = "progress"
    SUMMARY = "summary"
    ACTION_REQUIRED = "action_required"
    ERROR = "error"
    IDLE = "idle"


@dataclass(slots=True)
class Command:
    name: CommandName
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class AppEvent:
    kind: EventKind
    message: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
