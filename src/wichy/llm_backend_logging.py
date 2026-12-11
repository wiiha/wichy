"""HTTP request and response snapshots for opt-in LLM backend logging."""

import base64
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Protocol

import httpx

logger = logging.getLogger(__name__)

DEFAULT_MAX_BODY_BYTES = 500 * 1024

# Maximum nesting depth for metadata normalization. This bounds recursion so
# pathological or self-referential structures cannot exhaust the stack.
_JSON_MAX_DEPTH = 32

_SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "proxy-authenticate",
    "api-key",
    "x-api-key",
    "x-goog-api-key",
    "x-auth-token",
    "x-access-token",
    "x-amz-security-token",
    "x-forwarded-authorization",
    "cookie",
    "set-cookie",
}


@dataclass(frozen=True)
class LogCaptureSettings:
    """Opt-in switches and limits for capturing raw HTTP exchanges."""

    request: bool = False
    response: bool = False
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES

    @property
    def enabled(self) -> bool:
        return self.request or self.response


class RawHTTPExchange(Protocol):
    @property
    def http_request(self) -> httpx.Request: ...

    @property
    def http_response(self) -> httpx.Response: ...


def _validate_max_body_bytes(max_body_bytes: int) -> None:
    if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int):
        raise TypeError("max_body_bytes must be an integer")
    if max_body_bytes < 0:
        raise ValueError("max_body_bytes must not be negative")


def _is_sensitive_header(name: str) -> bool:
    normalized = name.lower()
    if normalized in _SENSITIVE_HEADERS:
        return True
    return normalized.endswith(("api-key", "-auth-token"))


def _snapshot_headers(headers: httpx.Headers) -> List[Dict[str, str]]:
    return [
        {
            "name": name,
            "value": "<redacted>" if _is_sensitive_header(name) else value,
        }
        for name, value in headers.multi_items()
    ]


def _unavailable_body(reason: str) -> Dict[str, Any]:
    return {
        "available": False,
        "reason": reason,
        "encoding": None,
        "data": None,
        "truncated": False,
        "original_bytes": None,
        "stored_bytes": 0,
    }


def _snapshot_body(
    body: bytes, *, max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
) -> Dict[str, Any]:
    _validate_max_body_bytes(max_body_bytes)
    stored = body[:max_body_bytes]
    record: Dict[str, Any] = {
        "available": True,
        "truncated": len(body) > max_body_bytes,
        "original_bytes": len(body),
        "stored_bytes": len(stored),
    }
    try:
        record["encoding"] = "utf-8"
        record["data"] = stored.decode("utf-8")
    except UnicodeDecodeError:
        record["encoding"] = "base64"
        record["data"] = base64.b64encode(stored).decode("ascii")
    return record


def _snapshot_request_body(
    request: httpx.Request, *, max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
) -> Dict[str, Any]:
    _validate_max_body_bytes(max_body_bytes)
    try:
        body = request.content
    except httpx.RequestNotRead:
        return _unavailable_body("request_not_read")
    return _snapshot_body(body, max_body_bytes=max_body_bytes)


def _snapshot_response_body(
    response: httpx.Response, *, max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
) -> Dict[str, Any]:
    _validate_max_body_bytes(max_body_bytes)
    try:
        body = response.content
    except httpx.ResponseNotRead:
        return _unavailable_body("response_not_read")
    return _snapshot_body(body, max_body_bytes=max_body_bytes)


def snapshot_request(
    request: httpx.Request, *, max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
) -> Dict[str, Any]:
    _validate_max_body_bytes(max_body_bytes)
    body = _snapshot_request_body(request, max_body_bytes=max_body_bytes)
    if body["available"]:
        body["decoded"] = False
    return {
        "method": request.method,
        "url": str(request.url),
        "headers": _snapshot_headers(request.headers),
        "body": body,
    }


def snapshot_response(
    response: httpx.Response, *, max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
) -> Dict[str, Any]:
    _validate_max_body_bytes(max_body_bytes)
    body = _snapshot_response_body(response, max_body_bytes=max_body_bytes)
    if body["available"]:
        body["decoded"] = True
    return {
        "status_code": response.status_code,
        "http_version": response.http_version,
        "headers": _snapshot_headers(response.headers),
        "body": body,
    }


def _json_safe_value(value: Any, *, depth: int = 0) -> Any:
    """Return a JSON-safe deep copy of ``value``.

    Conversions:

    * ``None`` / ``bool`` / ``int`` / finite ``float`` / ``str`` pass through.
    * Non-finite floats (``NaN`` / ``Infinity``) become ``None``.
    * ``bytes`` / ``bytearray`` are decoded or base64 encoded.
    * Mappings are copied with string keys (non-string keys are ``str()``-ed).
    * Lists, tuples, and sets become new lists.
    * Any other object becomes a safe string.

    The result uses only new containers so later mutation of the input cannot
    affect it. Recursion depth is capped; deeper values become a sentinel
    string. This function may raise for exotic inputs; callers guard it.
    """

    if depth > _JSON_MAX_DEPTH:
        return "<max-depth-exceeded>"
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return base64.b64encode(raw).decode("ascii")
    if isinstance(value, Mapping):
        normalized: Dict[str, Any] = {}
        for key, item in value.items():
            safe_key = key if isinstance(key, str) else str(key)
            normalized[safe_key] = _json_safe_value(item, depth=depth + 1)
        return normalized
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe_value(item, depth=depth + 1) for item in value]
    return str(value)


def _merge_metadata(
    record: Dict[str, Any], metadata: Optional[Mapping[str, Any]]
) -> None:
    if not isinstance(metadata, Mapping):
        return
    try:
        record["metadata"] = _json_safe_value(metadata)
    except Exception as exc:
        # Omit unnormalizable metadata; log only the exception type to avoid
        # leaking values or tracebacks into the logs.
        logger.debug(
            "Failed to normalize LLM backend log metadata: %s", type(exc).__name__
        )


def _apply_common_fields(
    record: Dict[str, Any],
    *,
    attempt: int,
    backend: Optional[str],
    duration_ms: Optional[float],
    metadata: Optional[Mapping[str, Any]],
) -> None:
    record["attempt"] = attempt
    if backend is not None:
        record["backend"] = backend
    if duration_ms is not None:
        record["duration_ms"] = duration_ms
    _merge_metadata(record, metadata)


def _capture_limit_error(errors: List[Dict[str, str]], max_body_bytes: int) -> bool:
    """Validate limits without raising, recording one error entry on failure."""

    try:
        _validate_max_body_bytes(max_body_bytes)
    except Exception as exc:
        errors.append({"part": "max_body_bytes", "error": type(exc).__name__})
        return False
    return True


def _extract_request_id(
    record: Dict[str, Any], response: Optional[httpx.Response]
) -> None:
    """Copy a request id from ``response`` headers onto ``record``, if present.

    Header access is cheap, so this is independent of the body logging switch.
    Any failure (missing/odd response, non-string header, exception) is ignored.
    """

    if response is None:
        return
    try:
        headers = response.headers
        request_id = headers.get("x-request-id")
    except Exception:
        return
    if isinstance(request_id, str) and request_id:
        record["request_id"] = request_id


def capture_exchange(
    raw: RawHTTPExchange,
    call_id: str,
    model: str,
    log_request: bool,
    log_response: bool,
    *,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    attempt: int = 0,
    backend: Optional[str] = None,
    duration_ms: Optional[float] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not log_request and not log_response:
        return None

    record: Dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "call_id": call_id,
        "model": model,
        "outcome": "ok",
        "capture_ok": True,
    }
    _apply_common_fields(
        record,
        attempt=attempt,
        backend=backend,
        duration_ms=duration_ms,
        metadata=metadata,
    )

    errors: List[Dict[str, str]] = []
    if _capture_limit_error(errors, max_body_bytes):
        if log_request:
            try:
                request_obj = raw.http_request
            except Exception as exc:
                errors.append({"part": "request", "error": type(exc).__name__})
                record["capture_ok"] = False
                logger.debug("Failed to read request: %s", type(exc).__name__)
            else:
                if request_obj is None:
                    errors.append({"part": "request", "error": "missing"})
                    record["capture_ok"] = False
                else:
                    try:
                        record["request"] = snapshot_request(
                            request_obj, max_body_bytes=max_body_bytes
                        )
                    except Exception as exc:
                        errors.append({"part": "request", "error": type(exc).__name__})
                        record["capture_ok"] = False
                        logger.debug(
                            "Failed to snapshot request: %s", type(exc).__name__
                        )

        if log_response:
            try:
                response_obj = raw.http_response
            except Exception as exc:
                errors.append({"part": "response", "error": type(exc).__name__})
                record["capture_ok"] = False
                logger.debug("Failed to read response: %s", type(exc).__name__)
                response_obj = None
            else:
                if response_obj is None:
                    errors.append({"part": "response", "error": "missing"})
                    record["capture_ok"] = False
                else:
                    try:
                        record["response"] = snapshot_response(
                            response_obj, max_body_bytes=max_body_bytes
                        )
                    except Exception as exc:
                        errors.append({"part": "response", "error": type(exc).__name__})
                        record["capture_ok"] = False
                        logger.debug(
                            "Failed to snapshot response: %s", type(exc).__name__
                        )
            # Request id extraction is cheap and independent of body logging,
            # so it runs whenever a response object is available.
            _extract_request_id(record, response_obj)
    else:
        record["capture_ok"] = False

    if errors:
        record["errors"] = errors
    return record


def capture_error(
    error: BaseException,
    call_id: str,
    model: Optional[str],
    log_request: bool,
    log_response: bool,
    *,
    request: Optional[httpx.Request] = None,
    response: Optional[httpx.Response] = None,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    attempt: int = 0,
    backend: Optional[str] = None,
    duration_ms: Optional[float] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not log_request and not log_response:
        return None

    record: Dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "call_id": call_id,
        "model": model,
        "outcome": "error",
        "capture_ok": True,
        "error": {"type": type(error).__name__},
    }
    _apply_common_fields(
        record,
        attempt=attempt,
        backend=backend,
        duration_ms=duration_ms,
        metadata=metadata,
    )

    # Request-id extraction is cheap and independent of body logging, so run it
    # whenever a response object is supplied.
    _extract_request_id(record, response)
    if response is not None:
        try:
            record["status_code"] = response.status_code
        except Exception as exc:
            logger.debug("Failed to read error response status: %s", type(exc).__name__)

    errors: List[Dict[str, str]] = []
    if _capture_limit_error(errors, max_body_bytes):
        if log_request:
            if request is None:
                errors.append({"part": "request", "error": "missing"})
                record["capture_ok"] = False
            else:
                try:
                    record["request"] = snapshot_request(
                        request, max_body_bytes=max_body_bytes
                    )
                except Exception as exc:
                    errors.append({"part": "request", "error": type(exc).__name__})
                    record["capture_ok"] = False
                    logger.debug(
                        "Failed to snapshot error request: %s", type(exc).__name__
                    )

        if log_response:
            if response is None:
                errors.append({"part": "response", "error": "missing"})
                record["capture_ok"] = False
            else:
                try:
                    record["response"] = snapshot_response(
                        response, max_body_bytes=max_body_bytes
                    )
                except Exception as exc:
                    errors.append({"part": "response", "error": type(exc).__name__})
                    record["capture_ok"] = False
                    logger.debug(
                        "Failed to snapshot error response: %s", type(exc).__name__
                    )
    else:
        record["capture_ok"] = False

    if errors:
        record["errors"] = errors
    return record
