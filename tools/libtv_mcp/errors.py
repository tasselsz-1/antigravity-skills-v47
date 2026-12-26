"""Structured error hierarchy for LibTV CLI MCP wrapper."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence


class LibTVError(Exception):
    """Base structured exception for all LibTV CLI and MCP errors."""

    default_code: str = "LIBTV_ERROR"
    default_retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retryable: bool | None = None,
        exit_code: int | None = None,
        cli_code: int | str | None = None,
        stderr: str | None = None,
        stdout: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message: str = message
        self.code: str = code if code is not None else self.default_code
        self.retryable: bool = (
            self.default_retryable if retryable is None else bool(retryable)
        )
        self.exit_code: int | None = exit_code
        self.cli_code: int | str | None = cli_code
        self.stderr: str | None = stderr
        self.stdout: str | None = stdout
        self.details: dict[str, Any] = dict(details) if details is not None else {}

    def to_dict(self) -> dict[str, Any]:
        """Serialize exception into a structured MCP/JSON error payload."""
        payload: dict[str, Any] = {
            "ok": False,
            "error_code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.exit_code is not None:
            payload["exit_code"] = self.exit_code
        if self.cli_code is not None:
            payload["cli_code"] = self.cli_code
        if self.stderr:
            payload["stderr"] = self.stderr
        if self.stdout:
            payload["stdout"] = self.stdout
        if self.details:
            payload["details"] = dict(self.details)
        return payload


class InsufficientCreditsError(LibTVError):
    """Raised when the LibTV account has insufficient credits/compute power."""

    default_code: str = "INSUFFICIENT_CREDITS"
    default_retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retryable: bool | None = False,
        exit_code: int | None = None,
        cli_code: int | str | None = 1200000136,
        stderr: str | None = None,
        stdout: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        # Credit exhaustion must never be auto-retried.
        super().__init__(
            message,
            code=code,
            retryable=False,
            exit_code=exit_code,
            cli_code=cli_code,
            stderr=stderr,
            stdout=stdout,
            details=details,
        )


class SchemaValidationError(LibTVError):
    """Raised when parameters fail dynamic LibTV model schema validation."""

    default_code: str = "SCHEMA_VALIDATION_ERROR"
    default_retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        errors: Sequence[str] | None = None,
        warnings: Sequence[str] | None = None,
        code: str | None = None,
        retryable: bool | None = None,
        exit_code: int | None = None,
        cli_code: int | str | None = None,
        stderr: str | None = None,
        stdout: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.errors: list[str] = list(errors) if errors is not None else []
        self.warnings: list[str] = list(warnings) if warnings is not None else []
        merged_details: dict[str, Any] = dict(details) if details is not None else {}
        merged_details["errors"] = list(self.errors)
        merged_details["warnings"] = list(self.warnings)
        super().__init__(
            message,
            code=code,
            retryable=retryable,
            exit_code=exit_code,
            cli_code=cli_code,
            stderr=stderr,
            stdout=stdout,
            details=merged_details,
        )


class SingleFlightLockError(LibTVError):
    """Raised when another process currently holds the single-flight run lock."""

    default_code: str = "SINGLE_FLIGHT_BUSY"
    default_retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        holder: dict[str, Any] | None = None,
        lock_path: str | Path | None = None,
        code: str | None = None,
        retryable: bool | None = None,
        exit_code: int | None = None,
        cli_code: int | str | None = None,
        stderr: str | None = None,
        stdout: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.holder: dict[str, Any] = dict(holder) if holder is not None else {}
        self.lock_path: str | None = str(lock_path) if lock_path is not None else None
        merged_details: dict[str, Any] = dict(details) if details is not None else {}
        if self.lock_path is not None:
            merged_details.setdefault("lock_path", self.lock_path)
        if self.holder:
            merged_details.setdefault("holder", dict(self.holder))
        super().__init__(
            message,
            code=code,
            retryable=retryable,
            exit_code=exit_code,
            cli_code=cli_code,
            stderr=stderr,
            stdout=stdout,
            details=merged_details,
        )


class CLICallError(LibTVError):
    """Raised on libtv CLI binary, invocation, timeout, or output errors."""

    default_code: str = "CLI_ERROR"
    default_retryable: bool = False


class AuthError(LibTVError):
    """Raised when libtv CLI reports unauthenticated or HTTP 401 state."""

    default_code: str = "AUTH_ERROR"
    default_retryable: bool = False


class DownloadError(LibTVError):
    """Raised when media download fails or output file verification fails."""

    default_code: str = "DOWNLOAD_ERROR"
    default_retryable: bool = False


class EpisodeParseError(LibTVError):
    """Raised when episode prompt markdown or asset directory parsing fails."""

    default_code: str = "EPISODE_PARSE_ERROR"
    default_retryable: bool = False
