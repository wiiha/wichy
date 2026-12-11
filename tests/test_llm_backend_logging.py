"""Tests for opt-in raw HTTP request/response logging snapshots."""

import json
from typing import Any

import httpx
import pytest

from wichy.llm_backend_logging import (
    DEFAULT_MAX_BODY_BYTES,
    LogCaptureSettings,
    capture_error,
    capture_exchange,
    snapshot_request,
    snapshot_response,
)


class _Exchange:
    @property
    def http_request(self) -> httpx.Request:
        return self._request

    @property
    def http_response(self) -> httpx.Response:
        return self._response

    def __init__(self, request: httpx.Request, response: httpx.Response) -> None:
        self._request = request
        self._response = response


def _request(
    method: str = "POST",
    url: str = "http://example.test/v1",
    *,
    content: Any = b"hello",
    headers: Any = None,
) -> httpx.Request:
    return httpx.Request(method, url, content=content, headers=headers)


def _response(
    status_code: int = 200,
    *,
    content: bytes = b"world",
    headers: Any = None,
) -> httpx.Response:
    return httpx.Response(status_code, content=content, headers=headers)


class TestHeaderRedaction:
    def test_sensitive_header_redacted_case_insensitive(self) -> None:
        request = _request(
            headers=[
                ("Authorization", "Bearer secret"),
                ("X-API-KEY", "k"),
                ("X-Goog-Api-Key", "g"),
                ("Cookie", "c=1"),
            ]
        )
        snap = snapshot_request(request)
        values = {h["name"]: h["value"] for h in snap["headers"]}
        assert values["authorization"] == "<redacted>"
        assert values["x-api-key"] == "<redacted>"
        assert values["x-goog-api-key"] == "<redacted>"
        assert values["cookie"] == "<redacted>"

    def test_duplicate_sensitive_headers_all_redacted(self) -> None:
        response = _response(
            headers=[
                ("Set-Cookie", "a=1"),
                ("X-Trace", "t"),
                ("Set-Cookie", "b=2"),
            ]
        )
        snap = snapshot_response(response)
        cookies = [h for h in snap["headers"] if h["name"] == "set-cookie"]
        assert [h["value"] for h in cookies] == ["<redacted>", "<redacted>"]

    def test_non_sensitive_header_preserved(self) -> None:
        response = _response(headers=[("Content-Type", "application/json")])
        snap = snapshot_response(response)
        assert {"name": "content-type", "value": "application/json"} in snap["headers"]


class TestDuplicateHeaders:
    def test_order_and_multiplicity_preserved(self) -> None:
        headers = [
            ("X-Dup", "one"),
            ("X-Other", "x"),
            ("X-Dup", "two"),
            ("X-Dup", "three"),
        ]
        snap = snapshot_request(_request(headers=headers))
        dup_values = [h["value"] for h in snap["headers"] if h["name"] == "x-dup"]
        assert dup_values == ["one", "two", "three"]
        names = [h["name"] for h in snap["headers"]]
        assert names.index("x-other") == names.index("x-dup") + 1

    def test_headers_are_list_of_dicts(self) -> None:
        snap = snapshot_request(_request(headers=[("X-A", "1"), ("X-A", "2")]))
        assert isinstance(snap["headers"], list)
        assert all(set(h) == {"name", "value"} for h in snap["headers"])


class TestBodyDecodedFlag:
    def test_request_decoded_false(self) -> None:
        body = snapshot_request(_request(content=b"abc"))["body"]
        assert body["decoded"] is False

    def test_response_decoded_true(self) -> None:
        body = snapshot_response(_response(content=b"abc"))["body"]
        assert body["decoded"] is True


class TestBodyEncoding:
    def test_utf8_round_trip(self) -> None:
        text = "héllo wörld ✓"
        body = snapshot_response(_response(content=text.encode("utf-8")))["body"]
        assert body["encoding"] == "utf-8"
        assert body["data"] == text
        assert body["truncated"] is False

    def test_binary_base64_round_trip(self) -> None:
        import base64

        raw = bytes(range(256))
        body = snapshot_response(_response(content=raw))["body"]
        assert body["encoding"] == "base64"
        assert base64.b64decode(body["data"]) == raw


class TestTruncation:
    def test_default_limit(self) -> None:
        assert DEFAULT_MAX_BODY_BYTES == 500 * 1024

    def test_truncation_counts_and_bounded_storage(self) -> None:
        raw = b"x" * 100
        body = snapshot_response(_response(content=raw), max_body_bytes=10)["body"]
        assert body["truncated"] is True
        assert body["original_bytes"] == 100
        assert body["stored_bytes"] == 10
        assert body["data"] == "x" * 10

    def test_untruncated_counts(self) -> None:
        body = snapshot_request(_request(content=b"12345"), max_body_bytes=10)["body"]
        assert body["truncated"] is False
        assert body["original_bytes"] == 5
        assert body["stored_bytes"] == 5

    def test_truncated_multibyte_falls_back_to_base64(self) -> None:
        raw = "é".encode("utf-8")
        body = snapshot_response(_response(content=raw), max_body_bytes=1)["body"]
        assert body["encoding"] == "base64"
        assert body["stored_bytes"] == 1

    def test_negative_limit_raises(self) -> None:
        with pytest.raises(ValueError):
            snapshot_request(_request(), max_body_bytes=-1)
        with pytest.raises(ValueError):
            snapshot_response(_response(), max_body_bytes=-1)

    def test_bool_limit_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            snapshot_request(_request(), max_body_bytes=True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            snapshot_response(_response(), max_body_bytes=False)  # type: ignore[arg-type]

    def test_non_int_limit_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            snapshot_request(_request(), max_body_bytes="10")  # type: ignore[arg-type]

    def test_capture_exchange_invalid_limit_records_error(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()),
            "id",
            "model",
            True,
            True,
            max_body_bytes=-1,
        )
        assert record is not None
        assert record["outcome"] == "ok"
        assert record["capture_ok"] is False
        assert record["errors"] == [{"part": "max_body_bytes", "error": "ValueError"}]
        assert "request" not in record
        assert "response" not in record
        json.dumps(record)

    def test_capture_exchange_bool_limit_records_type_error(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()),
            "id",
            "model",
            True,
            True,
            max_body_bytes=True,  # type: ignore[arg-type]
        )
        assert record is not None
        assert record["capture_ok"] is False
        assert record["errors"] == [{"part": "max_body_bytes", "error": "TypeError"}]


class TestCaptureExchange:
    def test_both_flags_false_returns_none(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()), "id", "m", False, False
        )
        assert record is None

    def test_request_only(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()), "id", "m", True, False
        )
        assert record is not None
        assert "request" in record
        assert "response" not in record

    def test_response_only(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()), "id", "m", False, True
        )
        assert record is not None
        assert "response" in record
        assert "request" not in record

    def test_json_serializable(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()), "id", "m", True, True
        )
        assert record is not None
        json.dumps(record)

    def test_partial_failure_preserves_other_snapshot(self) -> None:
        class Broken:
            @property
            def http_request(self) -> httpx.Request:
                raise RuntimeError("secret details")

            @property
            def http_response(self) -> httpx.Response:
                return _response()

        record = capture_exchange(Broken(), "id", "m", True, True)  # type: ignore[arg-type]
        assert record is not None
        assert "request" not in record
        assert "response" in record
        assert record["errors"] == [{"part": "request", "error": "RuntimeError"}]
        assert record["capture_ok"] is False
        assert "secret details" not in json.dumps(record)
        assert record["call_id"] == "id"
        assert record["model"] == "m"
        assert "timestamp" in record

    def test_response_failure_preserves_request(self) -> None:
        class Broken:
            @property
            def http_request(self) -> httpx.Request:
                return _request()

            @property
            def http_response(self) -> httpx.Response:
                raise ValueError("nope")

        record = capture_exchange(Broken(), "id", "m", True, True)  # type: ignore[arg-type]
        assert record is not None
        assert "request" in record
        assert "response" not in record
        assert record["errors"] == [{"part": "response", "error": "ValueError"}]


class TestUnreadBodies:
    def test_unread_response_unavailable_and_not_consumed(self) -> None:
        response = httpx.Response(200, stream=httpx.ByteStream(b"payload"))
        body = snapshot_response(response)["body"]
        assert body["available"] is False
        assert body["reason"] == "response_not_read"
        assert body["original_bytes"] is None
        assert body["stored_bytes"] == 0
        assert "decoded" not in body
        assert response.is_stream_consumed is False
        assert response.is_closed is False
        assert response.read() == b"payload"

    def test_unread_request_unavailable_and_not_consumed(self) -> None:
        request = httpx.Request("POST", "http://example.test/", content=iter([b"abc"]))
        body = snapshot_request(request)["body"]
        assert body["available"] is False
        assert body["reason"] == "request_not_read"
        assert body["original_bytes"] is None
        assert body["stored_bytes"] == 0
        assert "decoded" not in body
        assert request.read() == b"abc"

    def test_materialized_response_remains_parseable(self) -> None:
        response = _response(content=b"original-bytes")
        assert response.content == b"original-bytes"
        snapshot_response(response)
        assert response.content == b"original-bytes"


class TestAvailableBodyDecoded:
    def test_available_request_has_decoded_false(self) -> None:
        body = snapshot_request(_request(content=b"abc"))["body"]
        assert body["available"] is True
        assert body["decoded"] is False

    def test_available_response_has_decoded_true(self) -> None:
        body = snapshot_response(_response(content=b"abc"))["body"]
        assert body["available"] is True
        assert body["decoded"] is True


class TestLogCaptureSettings:
    def test_defaults_disabled(self) -> None:
        settings = LogCaptureSettings()
        assert settings.request is False
        assert settings.response is False
        assert settings.max_body_bytes == DEFAULT_MAX_BODY_BYTES
        assert settings.enabled is False

    def test_enabled_when_any_switch_on(self) -> None:
        assert LogCaptureSettings(request=True).enabled is True
        assert LogCaptureSettings(response=True).enabled is True

    def test_frozen(self) -> None:
        settings = LogCaptureSettings()
        with pytest.raises(Exception):
            settings.request = True  # type: ignore[misc]


class _ExplodingExchange:
    """Properties raise so a disabled capture path must not touch them."""

    @property
    def http_request(self) -> httpx.Request:
        raise AssertionError("http_request must not be touched")

    @property
    def http_response(self) -> httpx.Response:
        raise AssertionError("http_response must not be touched")


class TestDisabledShortCircuit:
    def test_exchange_disabled_returns_none_before_validation(self) -> None:
        record = capture_exchange(
            _ExplodingExchange(),  # type: ignore[arg-type]
            "id",
            "m",
            False,
            False,
            max_body_bytes=-1,
        )
        assert record is None

    def test_error_disabled_returns_none_before_validation(self) -> None:
        record = capture_error(
            RuntimeError("boom"),
            "id",
            "m",
            False,
            False,
            max_body_bytes=-1,
        )
        assert record is None


class TestCaptureExchangeExtras:
    def test_outcome_ok_always_present(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()), "id", "m", True, True
        )
        assert record is not None
        assert record["outcome"] == "ok"
        assert record["capture_ok"] is True
        assert "request_id" not in record

    def test_attempt_backend_duration_included(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()),
            "id",
            "m",
            True,
            False,
            attempt=3,
            backend="openai",
            duration_ms=12.5,
        )
        assert record is not None
        assert record["attempt"] == 3
        assert record["backend"] == "openai"
        assert record["duration_ms"] == 12.5

    def test_default_attempt_zero_included(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()), "id", "m", True, False
        )
        assert record is not None
        assert record["attempt"] == 0
        assert "backend" not in record
        assert "duration_ms" not in record

    def test_metadata_merged_nested(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()),
            "id",
            "m",
            True,
            False,
            metadata={"trace": "abc", "n": 1},
        )
        assert record is not None
        assert record["metadata"] == {"trace": "abc", "n": 1}

    def test_bad_metadata_never_raises(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()),
            "id",
            "m",
            True,
            False,
            metadata=["not", "a", "mapping"],  # type: ignore[arg-type]
        )
        assert record is not None
        assert "metadata" not in record
        json.dumps(record)

    def test_request_id_extracted_from_response(self) -> None:
        response = _response(headers={"x-request-id": "req-123"})
        record = capture_exchange(
            _Exchange(_request(), response), "id", "m", True, True
        )
        assert record is not None
        assert record["request_id"] == "req-123"

    def test_request_id_ignored_when_response_switch_off(self) -> None:
        response = _response(headers={"x-request-id": "req-123"})
        record = capture_exchange(
            _Exchange(_request(), response), "id", "m", True, False
        )
        assert record is not None
        assert "request_id" not in record

    def test_request_id_absent_when_header_missing(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()), "id", "m", False, True
        )
        assert record is not None
        assert "request_id" not in record


class TestCaptureError:
    def test_both_flags_false_returns_none(self) -> None:
        record = capture_error(RuntimeError("x"), "id", "m", False, False)
        assert record is None

    def test_error_record_shape_without_message(self) -> None:
        record = capture_error(ValueError("very secret detail"), "id", "m", True, True)
        assert record is not None
        assert record["outcome"] == "error"
        assert record["error"] == {"type": "ValueError"}
        assert "very secret detail" not in json.dumps(record)
        assert record["call_id"] == "id"
        assert record["model"] == "m"
        assert "timestamp" in record

    def test_missing_request_and_response_are_marked_absent(self) -> None:
        record = capture_error(KeyError("k"), "id", None, True, True)
        assert record is not None
        assert "request" not in record
        assert "response" not in record
        assert record["capture_ok"] is False
        assert record["errors"] == [
            {"part": "request", "error": "missing"},
            {"part": "response", "error": "missing"},
        ]
        json.dumps(record)

    def test_missing_request_only_switch_reported(self) -> None:
        record = capture_error(KeyError("k"), "id", None, True, False)
        assert record is not None
        assert record["capture_ok"] is False
        assert record["errors"] == [{"part": "request", "error": "missing"}]

    def test_missing_response_only_switch_reported(self) -> None:
        record = capture_error(KeyError("k"), "id", None, False, True)
        assert record is not None
        assert record["capture_ok"] is False
        assert record["errors"] == [{"part": "response", "error": "missing"}]

    def test_captures_provided_request_and_response(self) -> None:
        record = capture_error(
            RuntimeError("boom"),
            "id",
            "m",
            True,
            True,
            request=_request(content=b"req-body"),
            response=_response(status_code=500, content=b"resp-body"),
        )
        assert record is not None
        assert record["capture_ok"] is True
        assert record["request"]["body"]["data"] == "req-body"
        assert record["response"]["body"]["data"] == "resp-body"
        assert record["response"]["status_code"] == 500
        assert record["status_code"] == 500

    def test_only_switch_enabled_captures_only_that_part(self) -> None:
        record = capture_error(
            RuntimeError("boom"),
            "id",
            "m",
            False,
            True,
            request=_request(),
            response=_response(),
        )
        assert record is not None
        assert "request" not in record
        assert "response" in record

    def test_extras_and_metadata(self) -> None:
        record = capture_error(
            RuntimeError("boom"),
            "id",
            "m",
            True,
            False,
            attempt=2,
            backend="ollama",
            duration_ms=3.25,
            metadata={"k": "v"},
        )
        assert record is not None
        assert record["attempt"] == 2
        assert record["backend"] == "ollama"
        assert record["duration_ms"] == 3.25
        assert record["metadata"] == {"k": "v"}

    def test_invalid_limit_records_error_not_raise(self) -> None:
        record = capture_error(
            RuntimeError("boom"),
            "id",
            "m",
            True,
            True,
            request=_request(),
            response=_response(),
            max_body_bytes=-1,
        )
        assert record is not None
        assert record["outcome"] == "error"
        assert record["capture_ok"] is False
        assert record["errors"] == [{"part": "max_body_bytes", "error": "ValueError"}]
        assert "request" not in record
        assert "response" not in record
        json.dumps(record)

    def test_snapshot_failure_is_recorded_not_raised(self) -> None:
        class Broken:
            @property
            def content(self) -> Any:
                raise RuntimeError("secret details")

        broken = Broken()
        record = capture_error(
            RuntimeError("boom"),
            "id",
            "m",
            True,
            False,
            request=broken,  # type: ignore[arg-type]
        )
        assert record is not None
        assert "request" not in record
        assert record["capture_ok"] is False
        assert record["errors"] == [{"part": "request", "error": "RuntimeError"}]
        json.dumps(record)


class TestErrorRequestId:
    def test_error_record_includes_request_id(self) -> None:
        response = _response(status_code=500, headers={"X-Request-Id": "req-err"})
        record = capture_error(
            RuntimeError("boom"), "id", "m", False, True, response=response
        )
        assert record is not None
        assert record["request_id"] == "req-err"
        assert record["status_code"] == 500

    def test_error_request_id_with_response_switch_off(self) -> None:
        response = _response(headers={"x-request-id": "req-off"})
        record = capture_error(
            RuntimeError("boom"), "id", "m", True, False, response=response
        )
        assert record is not None
        assert record["request_id"] == "req-off"
        assert "response" not in record
        assert record["status_code"] == 200

    def test_error_without_response_has_no_request_id(self) -> None:
        record = capture_error(
            RuntimeError("boom"), "id", "m", True, False, request=_request()
        )
        assert record is not None
        assert "request_id" not in record
        assert "status_code" not in record

    def test_error_header_access_failure_guarded(self) -> None:
        class BadHeaders:
            def get(self, key: str) -> Any:
                raise RuntimeError("secret")

        class BadResponse:
            headers = BadHeaders()
            status_code = 500

        record = capture_error(
            RuntimeError("boom"), "id", "m", False, True, response=BadResponse()  # type: ignore[arg-type]
        )
        assert record is not None
        assert "request_id" not in record
        assert record["status_code"] == 500


class TestExpandedHeaderRedaction:
    def test_new_exact_sensitive_headers_redacted(self) -> None:
        request = _request(
            headers=[
                ("X-Auth-Token", "a"),
                ("X-Access-Token", "b"),
                ("X-Amz-Security-Token", "c"),
                ("X-Forwarded-Authorization", "d"),
                ("Proxy-Authenticate", "e"),
            ]
        )
        snap = snapshot_request(request)
        values = {h["name"]: h["value"] for h in snap["headers"]}
        for name in (
            "x-auth-token",
            "x-access-token",
            "x-amz-security-token",
            "x-forwarded-authorization",
            "proxy-authenticate",
        ):
            assert values[name] == "<redacted>"

    def test_suffix_matched_headers_redacted(self) -> None:
        request = _request(
            headers=[
                ("X-Custom-Api-Key", "1"),
                ("My-Service-Auth-Token", "2"),
                ("X-Plain", "keep"),
            ]
        )
        snap = snapshot_request(request)
        values = {h["name"]: h["value"] for h in snap["headers"]}
        assert values["x-custom-api-key"] == "<redacted>"
        assert values["my-service-auth-token"] == "<redacted>"
        assert values["x-plain"] == "keep"

    def test_duplicate_new_sensitive_header_preserved_and_redacted(self) -> None:
        request = _request(headers=[("X-Auth-Token", "one"), ("X-Auth-Token", "two")])
        snap = snapshot_request(request)
        values = [h["value"] for h in snap["headers"] if h["name"] == "x-auth-token"]
        assert values == ["<redacted>", "<redacted>"]


class TestMetadataJsonSafety:
    def test_non_string_keys_and_nested_values(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()),
            "id",
            "m",
            True,
            False,
            metadata={("tuple", "key"): 1, "nested": {"a": (1, 2)}},
        )
        assert record is not None
        json.dumps(record, allow_nan=False)
        assert record["metadata"]["('tuple', 'key')"] == 1
        assert record["metadata"]["nested"]["a"] == [1, 2]

    def test_nan_infinity_and_bytes(self) -> None:
        record = capture_exchange(
            _Exchange(_request(), _response()),
            "id",
            "m",
            True,
            False,
            metadata={
                "nan": float("nan"),
                "inf": float("inf"),
                "ninf": float("-inf"),
                "raw": b"\xff\x00",
                "obj": object(),
            },
        )
        assert record is not None
        assert record["metadata"]["nan"] is None
        assert record["metadata"]["inf"] is None
        assert record["metadata"]["ninf"] is None
        assert isinstance(record["metadata"]["raw"], str)
        assert isinstance(record["metadata"]["obj"], str)
        json.dumps(record, allow_nan=False)

    def test_custom_mapping_normalized(self) -> None:
        from collections.abc import Mapping as MappingABC

        class CustomMapping(MappingABC):
            def __init__(self) -> None:
                self._d = {1: "one", "two": [3, {4: "four"}]}

            def __getitem__(self, key: Any) -> Any:
                return self._d[key]

            def __iter__(self) -> Any:
                return iter(self._d)

            def __len__(self) -> int:
                return len(self._d)

        record = capture_exchange(
            _Exchange(_request(), _response()),
            "id",
            "m",
            True,
            False,
            metadata=CustomMapping(),
        )
        assert record is not None
        json.dumps(record, allow_nan=False)
        assert record["metadata"]["1"] == "one"
        assert record["metadata"]["two"] == [3, {"4": "four"}]

    def test_nested_mutation_does_not_affect_record(self) -> None:
        nested = {"inner": [1, 2]}
        metadata = {"nested": nested}
        record = capture_exchange(
            _Exchange(_request(), _response()),
            "id",
            "m",
            True,
            False,
            metadata=metadata,
        )
        assert record is not None
        original = record["metadata"]["nested"]["inner"]
        nested["inner"].append(99)
        metadata["nested"] = "changed"
        assert record["metadata"]["nested"]["inner"] == original
