from __future__ import annotations

from pydantic import JsonValue


class PergamonError(Exception):
    status_code = 500
    code = "internal_error"
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        details: JsonValue | None = None,
        upstream_status: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = details
        self.upstream_status = upstream_status
        self.headers = headers or {}


class ProviderNotFound(PergamonError):
    status_code = 404
    code = "provider_not_found"


class CapabilityNotFound(PergamonError):
    status_code = 404
    code = "capability_not_found"


class ResourceNotFound(PergamonError):
    status_code = 404
    code = "not_found"


class InvalidOptions(PergamonError):
    status_code = 422
    code = "invalid_options"


class ProviderNotConfigured(PergamonError):
    status_code = 503
    code = "provider_not_configured"


class UnsafeUpstreamURL(PergamonError):
    status_code = 400
    code = "unsafe_upstream_url"


class UpstreamError(PergamonError):
    status_code = 502
    code = "upstream_error"
    retryable = True


class UpstreamRejected(UpstreamError):
    """The publisher rejected the request. Repeating the same input cannot fix it."""

    retryable = False


class DeadlineExceeded(UpstreamError):
    """The time for this source ran out before it answered. Nothing is known about the record."""

    status_code = 504
    code = "deadline_exceeded"


class NetworkRefused(UpstreamError):
    """A proxy or firewall on the caller's side refused the host. The publisher never answered."""

    code = "network_refused"
    retryable = False


class UpstreamRateLimited(UpstreamError):
    status_code = 429
    code = "upstream_rate_limited"

    def __init__(
        self,
        message: str,
        *,
        retry_after: int | None = None,
        details: JsonValue | None = None,
        upstream_status: int | None = None,
    ) -> None:
        headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
        super().__init__(
            message,
            details=details,
            upstream_status=upstream_status,
            headers=headers,
        )


class UpstreamResponseTooLarge(UpstreamError):
    status_code = 502
    code = "upstream_response_too_large"
    retryable = False


class PrimitiveMappingError(UpstreamError):
    status_code = 500
    code = "primitive_mapping_error"
    retryable = False


class CacheUnavailable(PergamonError):
    status_code = 503
    code = "cache_unavailable"
    retryable = True
