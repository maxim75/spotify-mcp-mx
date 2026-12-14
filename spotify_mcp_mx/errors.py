"""Custom error handling for Spotify MCP server."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from spotipy import SpotifyException

# urllib3's wording when it gives up on a retried status.
_RETRIES_EXHAUSTED = re.compile(r"too many (\d{3}) error responses")


class SpotifyMCPErrorCode(Enum):
    """Error codes for Spotify MCP operations."""

    # Authentication errors
    AUTHENTICATION_FAILED = "authentication_failed"
    TOKEN_EXPIRED = "token_expired"  # nosec B105 - not a hardcoded password
    INSUFFICIENT_SCOPE = "insufficient_scope"

    # API errors
    API_RATE_LIMITED = "api_rate_limited"
    API_QUOTA_EXCEEDED = "api_quota_exceeded"
    API_UNAVAILABLE = "api_unavailable"

    # Device errors
    NO_ACTIVE_DEVICE = "no_active_device"
    DEVICE_NOT_FOUND = "device_not_found"
    PREMIUM_REQUIRED = "premium_required"

    # Resource errors
    TRACK_NOT_FOUND = "track_not_found"
    PLAYLIST_NOT_FOUND = "playlist_not_found"
    USER_NOT_FOUND = "user_not_found"

    # Playback errors
    PLAYBACK_RESTRICTED = "playback_restricted"

    # General errors
    UNKNOWN_ERROR = "unknown_error"

    # Credential / token errors (this server)
    MISSING_CREDENTIALS = "missing_credentials"
    TOKEN_REFRESH_FAILED = "token_refresh_failed"  # nosec B105 - not a password


class SpotifyMCPError(Exception):
    """Custom exception for Spotify MCP operations with MCP-compliant error reporting."""

    def __init__(
        self,
        code: SpotifyMCPErrorCode,
        message: str,
        details: dict[str, Any] | None = None,
        suggestion: str | None = None,
    ):
        """
        Initialize a Spotify MCP error.

        Args:
            code: Error code enum
            message: Human-readable error message
            details: Additional error details
            suggestion: Suggestion for resolving the error
        """
        self.code = code
        self.message = message
        self.details = details or {}
        self.suggestion = suggestion
        super().__init__(message)

    @classmethod
    def from_spotify_exception(cls, exc: SpotifyException) -> SpotifyMCPError:
        """Create SpotifyMCPError from spotipy SpotifyException."""
        error = cls._classify(exc)
        reason = getattr(exc, "reason", None)
        if reason:
            error.details.setdefault("reason", reason)
        return error

    @classmethod
    def _classify(cls, exc: SpotifyException) -> SpotifyMCPError:
        status_code = getattr(exc, "http_status", None)
        error_message = str(exc)
        lowered = error_message.lower()
        # Spotify's machine-readable `reason` (NO_ACTIVE_DEVICE, PREMIUM_REQUIRED,
        # QUOTA_EXCEEDED, …) is the only reliable discriminator — the prose message
        # varies. Keep it in `details` on every error: dropping it is what makes
        # upstream regime changes near-impossible to diagnose from a tool failure.
        reason = getattr(exc, "reason", None)

        # spotipy raises 429 whenever retries run out, so a persistent 5xx would
        # read as rate limiting. urllib3's reason still names the real status.
        if exhausted := _RETRIES_EXHAUSTED.search(str(reason)):
            status_code = int(exhausted[1])

        # Reason-keyed cases first; these are exact where the string matching below
        # is a guess.
        if reason == "NO_ACTIVE_DEVICE":
            return cls(
                SpotifyMCPErrorCode.NO_ACTIVE_DEVICE,
                "No active Spotify device found",
                {"http_status": status_code, "reason": reason},
                "Open Spotify on a device, or use list_devices + transfer_playback",
            )

        if reason == "PREMIUM_REQUIRED":
            return cls(
                SpotifyMCPErrorCode.PREMIUM_REQUIRED,
                "Spotify Premium is required for this operation",
                {"http_status": status_code, "reason": reason},
                "Upgrade to Spotify Premium to use playback features",
            )

        if reason == "QUOTA_EXCEEDED" or "quota" in lowered:
            return cls(
                SpotifyMCPErrorCode.API_QUOTA_EXCEEDED,
                "Spotify API quota exceeded for this developer account",
                {"http_status": status_code, "reason": reason},
                "Quota is counted per developer account and resets daily — "
                "don't retry, wait it out",
            )

        # Map HTTP status codes to our error codes
        if status_code == 401:
            if "token expired" in lowered:
                return cls(
                    SpotifyMCPErrorCode.TOKEN_EXPIRED,
                    "Spotify access token has expired",
                    {"http_status": status_code},
                    "Please re-authenticate with Spotify",
                )
            return cls(
                SpotifyMCPErrorCode.AUTHENTICATION_FAILED,
                "Authentication with Spotify failed",
                {"http_status": status_code},
                "Check your Spotify API credentials",
            )

        elif status_code == 403:
            if "premium" in lowered:
                return cls(
                    SpotifyMCPErrorCode.PREMIUM_REQUIRED,
                    "Spotify Premium is required for this operation",
                    {"http_status": status_code},
                    "Upgrade to Spotify Premium to use playback features",
                )
            if "scope" in lowered:
                return cls(
                    SpotifyMCPErrorCode.INSUFFICIENT_SCOPE,
                    "Insufficient permissions for this operation",
                    {"http_status": status_code},
                    "Re-authenticate with required scopes",
                )
            return cls(
                SpotifyMCPErrorCode.PLAYBACK_RESTRICTED,
                "Playback is restricted for this content",
                {"http_status": status_code},
            )

        elif status_code == 404:
            # The message includes the URL, and playlist URLs can also contain
            # "tracks", so playlists have to be ruled out first.
            if "playlist" in lowered:
                return cls(
                    SpotifyMCPErrorCode.PLAYLIST_NOT_FOUND,
                    "The requested playlist was not found",
                    {"http_status": status_code},
                    "Check the playlist ID and try again",
                )
            if "track" in lowered:
                return cls(
                    SpotifyMCPErrorCode.TRACK_NOT_FOUND,
                    "The requested track was not found",
                    {"http_status": status_code},
                    "Check the track ID and try again",
                )
            if "user" in lowered:
                return cls(
                    SpotifyMCPErrorCode.USER_NOT_FOUND,
                    "The requested user was not found",
                    {"http_status": status_code},
                )

        elif status_code == 429:
            retry_after = (getattr(exc, "headers", None) or {}).get("Retry-After")
            return cls(
                SpotifyMCPErrorCode.API_RATE_LIMITED,
                "Spotify API rate limit exceeded",
                {"http_status": status_code, "retry_after": retry_after},
                f"Wait {retry_after}s before retrying"
                if retry_after
                else "Wait a moment before making more requests",
            )

        elif status_code and status_code >= 500:
            return cls(
                SpotifyMCPErrorCode.API_UNAVAILABLE,
                "Spotify API is temporarily unavailable",
                {"http_status": status_code},
                "Try again in a few minutes",
            )

        # Handle specific device-related errors
        if "no active device" in lowered:
            return cls(
                SpotifyMCPErrorCode.NO_ACTIVE_DEVICE,
                "No active Spotify device found",
                {"original_error": error_message},
                "Open Spotify on a device to start playback",
            )

        if "device not found" in lowered:
            return cls(
                SpotifyMCPErrorCode.DEVICE_NOT_FOUND,
                "The specified device was not found",
                {"original_error": error_message},
                "Check available devices and try again",
            )

        # Default case
        return cls(
            SpotifyMCPErrorCode.UNKNOWN_ERROR,
            f"Spotify API error: {error_message}",
            {"http_status": status_code, "original_error": error_message},
        )


def _format_error(error: SpotifyMCPError) -> str:
    """Build a model-facing message that keeps the suggestion and error code."""
    msg = error.message
    if error.suggestion:
        msg += f" — {error.suggestion}"
    reason = error.details.get("reason")
    if reason:
        msg += f" (spotify reason: {reason})"
    return f"{msg} [{error.code.value}]"


class MissingCredentialsError(Exception):
    """The request carried no usable Spotify credentials."""


class TokenRefreshError(Exception):
    """Spotify rejected the refresh-token exchange."""


def convert_spotify_error(e: Exception) -> ToolError:
    """Convert any tool-layer exception into a ToolError with the standard message."""
    if isinstance(e, SpotifyException):
        return ToolError(_format_error(SpotifyMCPError.from_spotify_exception(e)))
    if isinstance(e, SpotifyMCPError):
        return ToolError(_format_error(e))
    if isinstance(e, MissingCredentialsError):
        return ToolError(
            _format_error(SpotifyMCPError(SpotifyMCPErrorCode.MISSING_CREDENTIALS, str(e)))
        )
    if isinstance(e, TokenRefreshError):
        return ToolError(
            _format_error(SpotifyMCPError(SpotifyMCPErrorCode.TOKEN_REFRESH_FAILED, str(e)))
        )
    if isinstance(e, ValueError):
        return ToolError(str(e))
    return ToolError(f"Unexpected error: {e}")
