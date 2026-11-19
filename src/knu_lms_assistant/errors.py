from __future__ import annotations


class LmsAssistantError(RuntimeError):
    """Base error shown to the user without exposing credentials or page contents."""


class LoginRequiredError(LmsAssistantError):
    """The dedicated Chrome profile is not authenticated."""


class StructureChangedError(LmsAssistantError):
    """The LMS page no longer contains an expected control."""


class PlaybackStartError(LmsAssistantError):
    """The intended lesson page/player could not be confirmed or started safely."""


class OperationStopped(LmsAssistantError):
    """The user requested that the current operation stop."""


class DownloadIncompleteError(LmsAssistantError):
    """The browser did not naturally receive a complete media response."""


class MediaObservationError(DownloadIncompleteError):
    """No verified selected main request before any file transfer started."""
