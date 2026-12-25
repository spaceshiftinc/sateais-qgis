"""SateAIs API exception hierarchy.

Status-code based classes; the API's specific error code is preserved in
``APIError.code`` for finer-grained UX messages.
"""

from __future__ import annotations

# However long the server says a planned stop lasts, ask again after this long:
# it may be back early.
MAX_MAINTENANCE_PAUSE_SECONDS = 60 * 60


class SateAIsError(Exception):
    """Base class for all SateAIs SDK exceptions."""


class APIError(SateAIsError):
    """Raised when the SateAIs API returns an error response."""

    def __init__(self, status_code: int, code: str | None, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        suffix = f" [{code}]" if code else ""
        super().__init__(f"HTTP {status_code}{suffix}: {message}")


class AuthenticationError(APIError):
    """API key is missing, malformed, or invalid (HTTP 401)."""


class PermissionDeniedError(APIError):
    """API key is valid but lacks permission for the requested resource (HTTP 403)."""


class ValidationError(APIError):
    """Request body or parameters failed validation (HTTP 400)."""


class InsufficientCreditsError(APIError):
    """Account credit balance is exhausted (HTTP 402)."""


class NotFoundError(APIError):
    """Resource not found or no longer available (HTTP 404 / 410).

    The exact reason is in ``APIError.code`` (e.g. ``SCENE_NOT_FOUND``,
    ``INSUFFICIENT_SCENES``, ``POLYGON_NOT_FOUND``, ``GONE``).
    """


class UnsupportedResultFormatError(SateAIsError):
    """The job succeeded, but its result is not GeoJSON.

    Some detection types answer ``/result.geojson`` with **200 and a non-JSON
    body** (a ZIP archive, say) rather than an error, so this is not an HTTP
    failure — it is a successful response this client cannot render. The format
    is read from the response's own ``Content-Type``, which keeps the rule out
    of any hardcoded list of detection types.
    """

    def __init__(self, content_type: str) -> None:
        self.content_type = content_type
        super().__init__(f"result is {content_type or 'not JSON'}, not GeoJSON")


class ConflictError(APIError):
    """Resource is not in a state that allows the operation (HTTP 409)."""


class PayloadTooLargeError(APIError):
    """Uploaded payload exceeds the server-side limit (HTTP 413)."""


class RateLimitError(APIError):
    """Too many concurrent or rapid requests (HTTP 429)."""


class ServerError(APIError):
    """Generic 5xx error from the server (500 / 502 / 503 / 504)."""


class MaintenanceError(ServerError):
    """The API is stopped for planned maintenance (HTTP 503 with code ``MAINTENANCE``).

    ``retry_after`` is the server's ``Retry-After`` in seconds, or None when it
    was absent or unreadable.
    """

    def __init__(
        self, status_code: int, code: str | None, message: str, retry_after: int | None = None
    ) -> None:
        super().__init__(status_code, code, message)
        self.retry_after = retry_after

    @property
    def pause(self) -> int:
        """Seconds to leave the API alone before asking again; 0 when it gave no time."""
        return min(self.retry_after or 0, MAX_MAINTENANCE_PAUSE_SECONDS)


class JobFailedError(SateAIsError):
    """A job ended in the failed state while waiting."""

    def __init__(self, job) -> None:  # type: ignore[no-untyped-def]
        self.job = job
        msg = f"Job {job.job_id} failed"
        if job.error_code:
            msg += f" [{job.error_code}]"
        if job.error_message:
            msg += f": {job.error_message}"
        super().__init__(msg)


class JobTimeoutError(SateAIsError):
    """A job did not complete within the wait timeout."""


class CredentialsNotFoundError(SateAIsError):
    """No API key could be resolved from any source."""


class InvalidAnalysisRequestError(SateAIsError):
    """Required parameters for a AnalysisRequest are missing or incompatible."""


__all__ = [
    "SateAIsError",
    "APIError",
    "AuthenticationError",
    "PermissionDeniedError",
    "ValidationError",
    "InsufficientCreditsError",
    "NotFoundError",
    "ConflictError",
    "PayloadTooLargeError",
    "RateLimitError",
    "ServerError",
    "MaintenanceError",
    "JobFailedError",
    "JobTimeoutError",
    "CredentialsNotFoundError",
    "InvalidAnalysisRequestError",
]
