"""Integration tests wiring opt-in logging into ``wichy.llm_backend.call``.

These tests patch out the real writer (``enqueue_exchange``) so nothing is
written to disk. They exercise the closed-scope plumbing: a single
``create_log_run`` per logical call threaded through retries, the raw-response
success path, and the best-effort error capture.
"""

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest
from openai import BadRequestError

import wichy.llm_backend_log_writer as log_writer
from wichy.llm_backend import (
    LLMBackendContextLimitReached,
    LLMBackendUnhandledException,
    LLMResponse,
    MAX_RETRIES,
    call,
)
from wichy.llm_backend_log_config import LogRun
from wichy.llm_backend_log_writer import WriterSettings
from wichy.llm_backend_logging import LogCaptureSettings

OLLAMA_URL = "http://localhost:11434/v1"


@pytest.fixture(autouse=True)
def _reset_writer() -> None:
    """Ensure the writer singleton never leaks between tests."""
    log_writer.reset_default_writer()
    yield
    log_writer.reset_default_writer()


def _http_request() -> httpx.Request:
    return httpx.Request(
        "POST",
        "http://example.test/v1/chat/completions",
        content=b'{"input": "hello"}',
    )


def _http_response(status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, content=b'{"output": "world"}')


class _FakeRaw:
    """Mimics the object returned by ``with_raw_response.create``."""

    def __init__(self, parsed: object) -> None:
        self._parsed = parsed
        self._request = _http_request()
        self._response = _http_response()

    @property
    def http_request(self) -> httpx.Request:
        return self._request

    @property
    def http_response(self) -> httpx.Response:
        return self._response

    def parse(self) -> object:
        return self._parsed


class _ParseRaisesRaw(_FakeRaw):
    """A raw response whose ``parse`` raises, like a malformed payload."""

    def parse(self) -> object:
        raise RuntimeError("could not parse payload")


def _mock_completion(
    content: str = "hello", model: str = "llama2", choices: object = None
) -> MagicMock:
    """Build a MagicMock ChatCompletion accepted by Message.from_choice."""
    message = MagicMock()
    message.content = content
    message.role = "assistant"
    message.tool_calls = None
    message.model_extra = {}

    choice = MagicMock()
    choice.message = message
    choice.finish_reason = "stop"

    response = MagicMock()
    response.choices = [choice] if choices is None else choices
    response.model = model
    response.usage = None
    response.error = None
    return response


def _make_log_run(
    *, request: bool = False, response: bool = False, call_id: str = "call-123"
) -> LogRun:
    return LogRun(
        call_id=call_id,
        capture=LogCaptureSettings(request=request, response=response),
        writer=WriterSettings(),
    )


def _configure_backend(mock_settings: MagicMock, mock_openai: MagicMock) -> MagicMock:
    mock_settings.ollama_base_url = OLLAMA_URL
    mock_settings.max_backend_connections = None
    client = MagicMock()
    mock_openai.return_value = client
    return client


@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run", return_value=None)
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_logging_disabled_uses_plain_create(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)
    completion = _mock_completion()
    client.chat.completions.create.return_value = completion

    result = call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    assert isinstance(result, LLMResponse)
    assert result.message.content == "hello"
    client.chat.completions.create.assert_called_once()
    client.chat.completions.with_raw_response.create.assert_not_called()
    mock_enqueue.assert_not_called()


@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run", return_value=None)
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_create_log_run_receives_module_settings(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)
    client.chat.completions.create.return_value = _mock_completion()

    call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    mock_create_log_run.assert_called_once_with(mock_settings)
    mock_enqueue.assert_not_called()


@pytest.mark.parametrize(
    "log_request, log_response, expect_request, expect_response",
    [
        (True, False, True, False),
        (False, True, False, True),
    ],
)
@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run")
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_capture_success_records_expected_fields(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
    log_request: bool,
    log_response: bool,
    expect_request: bool,
    expect_response: bool,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)
    completion = _mock_completion(content="ok")
    raw = _FakeRaw(completion)
    client.chat.completions.with_raw_response.create.return_value = raw

    log_run = _make_log_run(request=log_request, response=log_response)
    mock_create_log_run.return_value = log_run

    result = call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    assert isinstance(result, LLMResponse)
    assert result.message.content == "ok"
    client.chat.completions.with_raw_response.create.assert_called_once()
    client.chat.completions.create.assert_not_called()

    mock_enqueue.assert_called_once()
    record = mock_enqueue.call_args.args[0]
    assert record["call_id"] == "call-123"
    assert record["outcome"] == "ok"
    assert record["attempt"] == 0
    assert record["backend"] == "ollama"
    assert record["metadata"]["response_model"] == "llama2"
    assert ("request" in record) is expect_request
    assert ("response" in record) is expect_response
    assert mock_enqueue.call_args.kwargs["writer_settings"] is log_run.writer


@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run")
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_error_capture_preserves_public_error_and_omits_message(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)

    secret = "secret backend detail that must not leak"
    error = RuntimeError(secret)
    error.request = _http_request()  # type: ignore[attr-defined]
    error.response = _http_response(status_code=500)  # type: ignore[attr-defined]
    client.chat.completions.with_raw_response.create.side_effect = error

    log_run = _make_log_run(request=True, response=True)
    mock_create_log_run.return_value = log_run

    with pytest.raises(LLMBackendUnhandledException):
        call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    mock_enqueue.assert_called_once()
    record = mock_enqueue.call_args.args[0]
    assert record["call_id"] == "call-123"
    assert record["outcome"] == "error"
    assert record["error"]["type"] == "RuntimeError"
    assert record["attempt"] == 0
    assert record["backend"] == "ollama"
    assert record["metadata"]["classified_as"] == "LLMBackendUnhandledException"
    assert "request" in record
    assert "response" in record
    assert mock_enqueue.call_args.kwargs["writer_settings"] is log_run.writer

    serialized = json.dumps(record, default=str)
    assert secret not in serialized


@pytest.mark.parametrize(
    "with_request, with_response",
    [
        (True, False),
        (False, True),
    ],
)
@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run")
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_error_capture_request_and_response_independent(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
    with_request: bool,
    with_response: bool,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)

    error = RuntimeError("boom")
    if with_request:
        error.request = _http_request()  # type: ignore[attr-defined]
    if with_response:
        error.response = _http_response(status_code=503)  # type: ignore[attr-defined]
    client.chat.completions.with_raw_response.create.side_effect = error

    mock_create_log_run.return_value = _make_log_run(request=True, response=True)

    with pytest.raises(LLMBackendUnhandledException):
        call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    mock_enqueue.assert_called_once()
    record = mock_enqueue.call_args.args[0]
    assert record["outcome"] == "error"
    # Only the part present on the exception is captured; the missing part is
    # reported rather than invented. Request problems precede response ones.
    assert ("request" in record) is with_request
    assert ("response" in record) is with_response
    expected_errors = []
    if not with_request:
        expected_errors.append({"part": "request", "error": "missing"})
    if not with_response:
        expected_errors.append({"part": "response", "error": "missing"})
    assert record["errors"] == expected_errors
    assert record["capture_ok"] is False


@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run")
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_parse_failure_captures_raw_response(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)
    client.chat.completions.with_raw_response.create.return_value = _ParseRaisesRaw(
        parsed=None
    )

    log_run = _make_log_run(request=False, response=True)
    mock_create_log_run.return_value = log_run

    with pytest.raises(LLMBackendUnhandledException):
        call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    mock_enqueue.assert_called_once()
    record = mock_enqueue.call_args.args[0]
    assert record["outcome"] == "error"
    assert record["error"]["type"] == "RuntimeError"
    assert record["attempt"] == 0
    # parse() failed, so the response snapshot comes from raw.http_response.
    assert "response" in record
    assert record["capture_ok"] is True


@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run")
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_context_limit_classified_as(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)

    response = httpx.Response(400, request=_http_request(), content=b"{}")
    error = BadRequestError(
        "max context length exceeded",
        response=response,
        body={"n_ctx": 4096, "n_prompt_tokens": 5000},
    )
    client.chat.completions.with_raw_response.create.side_effect = error

    mock_create_log_run.return_value = _make_log_run(request=True, response=True)

    with pytest.raises(LLMBackendContextLimitReached):
        call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    mock_enqueue.assert_called_once()
    record = mock_enqueue.call_args.args[0]
    assert record["outcome"] == "error"
    assert record["metadata"]["classified_as"] == "LLMBackendContextLimitReached"


@patch("wichy.llm_backend.time.sleep")
@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run")
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_empty_choices_then_success_retry(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
    mock_sleep: MagicMock,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)

    empty_completion = _mock_completion(content="", choices=[])
    empty_raw = _FakeRaw(empty_completion)
    good_raw = _FakeRaw(_mock_completion(content="recovered"))
    client.chat.completions.with_raw_response.create.side_effect = [
        empty_raw,
        good_raw,
    ]

    mock_create_log_run.return_value = _make_log_run(
        request=True, response=True, call_id="empty-corr"
    )

    result = call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    assert isinstance(result, LLMResponse)
    assert result.message.content == "recovered"
    assert mock_sleep.call_count == 1
    assert mock_enqueue.call_count == 2
    assert client.chat.completions.with_raw_response.create.call_count == 2

    first = mock_enqueue.call_args_list[0].args[0]
    second = mock_enqueue.call_args_list[1].args[0]

    assert first["call_id"] == "empty-corr"
    assert second["call_id"] == "empty-corr"
    assert [first["attempt"], second["attempt"]] == [0, 1]
    assert [first["outcome"], second["outcome"]] == ["error", "ok"]
    assert first["metadata"]["reason"] == "empty_choices"
    assert first["metadata"]["classified_as"] == "LLMBackendUnhandledException"
    assert first["metadata"]["error_type"] == "LLMBackendUnhandledException"
    assert first["error"]["type"] == "LLMBackendUnhandledException"
    assert "message" not in first["error"]
    assert "response" in first
    # The empty attempt must never produce a success record.
    assert all(
        rec.args[0]["outcome"] == "error"
        for rec in mock_enqueue.call_args_list
        if rec.args[0].get("attempt") == 0
    )


@patch("wichy.llm_backend.time.sleep")
@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run")
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_empty_choices_exhaustion_raises_exact_message(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
    mock_sleep: MagicMock,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)

    # Fresh raw object per attempt: each is an independent empty completion.
    client.chat.completions.with_raw_response.create.side_effect = (
        lambda *args, **kwargs: _FakeRaw(_mock_completion(content="", choices=[]))
    )

    mock_create_log_run.return_value = _make_log_run(
        request=True, response=True, call_id="empty-exhausted"
    )

    with pytest.raises(LLMBackendUnhandledException) as exc_info:
        call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    expected_message = (
        "LLM Backend error: API did not return choices: "
        f"attempts made {MAX_RETRIES + 1}"
    )
    assert str(exc_info.value) == expected_message
    assert exc_info.value.message == expected_message

    assert (
        client.chat.completions.with_raw_response.create.call_count == MAX_RETRIES + 1
    )
    assert mock_enqueue.call_count == MAX_RETRIES + 1
    assert mock_sleep.call_count == MAX_RETRIES

    records = [rec.args[0] for rec in mock_enqueue.call_args_list]
    assert [rec["attempt"] for rec in records] == list(range(MAX_RETRIES + 1))
    assert all(rec["outcome"] == "error" for rec in records)
    assert all(rec["outcome"] != "ok" for rec in records)

    first = records[0]
    assert first["metadata"]["reason"] == "empty_choices"
    assert first["metadata"]["classified_as"] == "LLMBackendUnhandledException"
    assert first["metadata"]["error_type"] == "LLMBackendUnhandledException"
    assert first["error"]["type"] == "LLMBackendUnhandledException"
    # The logger records only the type, never the message.
    assert "message" not in first["error"]


@patch("wichy.llm_backend.time.sleep")
@patch("wichy.llm_backend.enqueue_exchange")
@patch("wichy.llm_backend.create_log_run")
@patch("wichy.llm_backend.OpenAI")
@patch("wichy.llm_backend.settings")
def test_retry_correlation_shares_call_id(
    mock_settings: MagicMock,
    mock_openai: MagicMock,
    mock_create_log_run: MagicMock,
    mock_enqueue: MagicMock,
    mock_sleep: MagicMock,
) -> None:
    client = _configure_backend(mock_settings, mock_openai)

    rate_limit_error = Exception("Error code: 429 - temporarily rate-limited upstream")
    completion = _mock_completion(content="recovered")
    raw = _FakeRaw(completion)
    client.chat.completions.with_raw_response.create.side_effect = [
        rate_limit_error,
        raw,
    ]

    log_run = _make_log_run(request=True, response=True, call_id="corr-1")
    mock_create_log_run.return_value = log_run

    result = call([{"role": "user", "content": "hi"}], model_str="ollama/llama2")

    assert isinstance(result, LLMResponse)
    assert result.message.content == "recovered"
    assert mock_sleep.call_count == 1
    assert mock_enqueue.call_count == 2

    first = mock_enqueue.call_args_list[0].args[0]
    second = mock_enqueue.call_args_list[1].args[0]

    assert first["call_id"] == "corr-1"
    assert second["call_id"] == "corr-1"
    assert first["attempt"] == 0
    assert second["attempt"] == 1
    assert first["outcome"] == "error"
    assert second["outcome"] == "ok"
    assert first["metadata"]["classified_as"] == "LLMBackendRateLimitExceeded"
