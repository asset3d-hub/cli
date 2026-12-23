"""Errors, each with the exit code the CLI returns for it."""

from __future__ import annotations

from typing import Any


class HubError(Exception):
    """Base class for every error this library raises on purpose."""

    exit_code = 1
    kind = "error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.exit_code, "type": self.kind, "message": self.message}
        if self.details:
            out["details"] = self.details
        return out


class UsageError(HubError):
    exit_code = 2
    kind = "bad_usage"


class NotFoundError(HubError):
    exit_code = 3
    kind = "not_found"


class SourceError(HubError):
    """A source answered with an error, or the network failed."""

    exit_code = 4
    kind = "source_failure"


class AssetsUnavailableError(HubError):
    exit_code = 5
    kind = "assets_unavailable"


class ChecksumError(HubError):
    exit_code = 6
    kind = "checksum_mismatch"


class EngineError(HubError):
    exit_code = 7
    kind = "engine_failure"


class SetupRequiredError(HubError):
    """Reserved for sources that need a key or login."""

    exit_code = 8
    kind = "setup_required"
