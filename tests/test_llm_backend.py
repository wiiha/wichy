"""
Test cases for llm_backend module functions.
"""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from wichy.llm_backend import (
    parse_generic_backend,
    LLMResponse,
    Message,
    call,
    _get_backend_semaphore,
    _reset_backend_semaphore,
    LLMBackendUnhandledException,
    LLMBackendRateLimitExceeded,
    LLMBackendServerOverloaded,
    message_indicates_timeout_error,
    CompletionRequest,
    OpenAITransport,
    select_transport,
    MAX_RETRIES,
)
from wichy.llm_backend_log_config import LogRun
from wichy.llm_backend_log_writer import WriterSettings
from wichy.llm_backend_logging import LogCaptureSettings


def _make_completion_response(content: str = "ok") -> MagicMock:
    """Build a mock SDK completion response with one choice and usage."""
    response = MagicMock()
    message = MagicMock()
    message.content = content
    message.role = "assistant"
    message.tool_calls = None
    message.model_extra = {}
    choice = MagicMock()
    choice.message = message
    choice.finish_reason = "stop"
    usage = MagicMock()
    usage.prompt_tokens = 5
    usage.completion_tokens = 5
    usage.total_tokens = 10
    response.choices = [choice]
    response.model = "test-model"
    response.usage = usage
    return response


def _make_empty_choices_response() -> MagicMock:
    """Build a mock SDK response with no choices so retry logic engages."""
    response = MagicMock()
    response.choices = []
    response.model = "test-model"
    response.usage = None
    response.error = None
    return response


class TestParseGenericBackend:
    """Tests for parse_generic_backend function."""

    # Basic parsing tests
    def test_localhost_with_port(self):
        result = parse_generic_backend("generic/localhost:8080##llama-3")
        assert result == ("http://localhost:8080/v1", "llama-3")

    def test_localhost_no_port(self):
        result = parse_generic_backend("generic/localhost##model-name")
        assert result == ("http://localhost/v1", "model-name")

    def test_remote_host_https(self):
        result = parse_generic_backend("generic/api.myservice.com##gpt-4")
        assert result == ("https://api.myservice.com/v1", "gpt-4")

    def test_remote_host_with_port(self):
        result = parse_generic_backend("generic/api.example.com:9000##my-model")
        assert result == ("https://api.example.com:9000/v1", "my-model")

    # Local/private IP tests (should use http)
    def test_127_loopback(self):
        result = parse_generic_backend("generic/127.0.0.1:8080##test-model")
        assert result == ("http://127.0.0.1:8080/v1", "test-model")

    def test_192_168_private_ip(self):
        result = parse_generic_backend("generic/192.168.1.10:9000##my-model")
        assert result == ("http://192.168.1.10:9000/v1", "my-model")

    def test_10_private_ip(self):
        result = parse_generic_backend("generic/10.0.0.5##internal-model")
        assert result == ("http://10.0.0.5/v1", "internal-model")

    def test_172_private_ip(self):
        result = parse_generic_backend("generic/172.16.0.1##private-model")
        assert result == ("http://172.16.0.1/v1", "private-model")

    # Model name variations
    def test_model_with_slashes(self):
        result = parse_generic_backend("generic/api.openai.com##org/model-name")
        assert result == ("https://api.openai.com/v1", "org/model-name")

    def test_model_with_multiple_slashes(self):
        result = parse_generic_backend("generic/api.provider.com##org/team/model-v2")
        assert result == ("https://api.provider.com/v1", "org/team/model-v2")

    def test_model_with_dashes_and_underscores(self):
        result = parse_generic_backend("generic/myserver.com##my_awesome-model_v2")
        assert result == ("https://myserver.com/v1", "my_awesome-model_v2")

    def test_model_with_colon_version(self):
        result = parse_generic_backend("generic/localhost:8080##llama-3:8b")
        assert result == ("http://localhost:8080/v1", "llama-3:8b")

    # Whitespace handling
    def test_leading_trailing_whitespace(self):
        result = parse_generic_backend("  generic/localhost:8080##model  ")
        assert result == ("http://localhost:8080/v1", "model")

    def test_whitespace_around_model(self):
        result = parse_generic_backend("generic/localhost:8080##  model-name  ")
        assert result == ("http://localhost:8080/v1", "model-name")

    # Error cases
    def test_missing_double_hash(self):
        with pytest.raises(ValueError, match="Expected 'generic/<host>##<model>'"):
            parse_generic_backend("generic/localhost:8080/model")

    def test_empty_host(self):
        with pytest.raises(ValueError, match="Host is empty"):
            parse_generic_backend("generic/##model")

    def test_empty_model(self):
        with pytest.raises(ValueError, match="Model is empty"):
            parse_generic_backend("generic/localhost:8080##")

    def test_missing_backend_prefix(self):
        with pytest.raises(ValueError, match="Invalid generic backend format"):
            parse_generic_backend("localhost:8080##model")

    def test_only_backend_prefix(self):
        with pytest.raises(ValueError, match="Invalid generic backend format"):
            parse_generic_backend("generic/")

    def test_empty_string(self):
        with pytest.raises(ValueError, match="Invalid generic backend format"):
            parse_generic_backend("")


class TestLLMResponse:
    """Tests for LLMResponse class."""

    def test_llm_response_creation(self):
        """Test creating an LLMResponse with message and usage."""
        msg = Message(content="Hello", role="assistant", finish_reason="stop")
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        response = LLMResponse(message=msg, usage=usage)

        assert response.message == msg
        assert response.usage == usage

    def test_llm_response_with_none_usage(self):
        """Test creating an LLMResponse with None usage."""
        msg = Message(content="Hello", role="assistant", finish_reason="stop")
        response = LLMResponse(message=msg, usage=None)

        assert response.message == msg
        assert response.usage is None


class TestMessageReasoning:
    """Tests for reasoning extraction in Message.from_choice()."""

    def _make_mock_message(self, content, tool_calls=None, model_extra=None):
        """Helper to create a mock message with controlled model_extra."""
        msg = MagicMock()
        msg.content = content
        msg.role = "assistant"
        msg.tool_calls = tool_calls
        # Must explicitly set model_extra to avoid MagicMock's auto-mocking
        msg.model_extra = model_extra if model_extra is not None else {}
        return msg

    def _make_mock_choice(self, message, finish_reason="stop"):
        choice = MagicMock()
        choice.message = message
        choice.finish_reason = finish_reason
        return choice

    def test_no_model_extra_no_reasoning(self):
        """When model_extra is empty dict, reasoning is None."""
        msg = self._make_mock_message(content="Hello")
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.content == "Hello"
        assert result.reasoning is None

    def test_model_extra_reasoning_present(self):
        """When model_extra has 'reasoning', it is extracted."""
        msg = self._make_mock_message(
            content="Final answer", model_extra={"reasoning": "I think step by step..."}
        )
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.content == "Final answer"
        assert result.reasoning == "I think step by step..."

    def test_model_extra_reasoning_content_present(self):
        """When model_extra has 'reasoning_content' (DeepSeek-style), it is extracted."""
        msg = self._make_mock_message(
            content="Final answer",
            model_extra={"reasoning_content": "Chain of thought..."},
        )
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.content == "Final answer"
        assert result.reasoning == "Chain of thought..."

    def test_empty_content_with_reasoning_synthesizes(self):
        """When content is empty and reasoning exists with finish_reason=stop, synthesize content."""
        msg = self._make_mock_message(
            content="", model_extra={"reasoning": "The answer is 4."}
        )
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.content == "The answer is 4."
        assert result.reasoning == "The answer is 4."

    def test_empty_content_with_reasoning_tool_calls_no_synthesis(self):
        """When finish_reason is 'tool_calls', do not synthesize (tool calls take priority)."""
        mock_func = MagicMock()
        mock_func.name = "test"
        mock_func.arguments = "{}"
        tool_calls = [MagicMock(id="call_1", type="function", function=mock_func)]
        msg = self._make_mock_message(
            content="",
            tool_calls=tool_calls,
            model_extra={"reasoning": "some reasoning"},
        )
        choice = self._make_mock_choice(msg, finish_reason="tool_calls")
        result = Message.from_choice(choice)
        assert result.content == ""
        assert result.tool_calls is not None
        assert result.reasoning == "some reasoning"

    def test_model_extra_is_none(self):
        """When model_extra is None, no reasoning is extracted."""
        msg = MagicMock()
        msg.content = "Hello"
        msg.role = "assistant"
        msg.tool_calls = None
        msg.model_extra = None
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.reasoning is None

    def test_content_whitespace_with_reasoning_synthesizes(self):
        """When content is whitespace-only and reasoning exists, synthesize."""
        msg = self._make_mock_message(
            content="   ", model_extra={"reasoning": "Thinking step..."}
        )
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.content == "Thinking step..."
        assert result.reasoning == "Thinking step..."

    def test_empty_content_without_reasoning_stays_empty(self):
        """When content is empty and no reasoning, content stays empty."""
        msg = self._make_mock_message(content=None, model_extra={})
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.content == ""
        assert result.reasoning is None

    def test_call_through_llm_backend_propagates_reasoning(self):
        """End-to-end: call() returns LLMResponse with reasoning propagated."""
        with (
            patch("wichy.llm_backend.OpenAI") as mock_openai,
            patch("wichy.llm_backend.settings") as mock_settings,
        ):
            mock_settings.ollama_base_url = "http://localhost:11434/v1"
            mock_settings.max_backend_connections = None
            mock_settings.show_reasoning_extract_prefix_and_suffix = False
            mock_client = MagicMock()
            mock_openai.return_value = mock_client

            mock_message = MagicMock()
            mock_message.content = ""
            mock_message.role = "assistant"
            mock_message.tool_calls = None
            mock_message.model_extra = {"reasoning": "Hidden chain of thought."}

            mock_choice = MagicMock()
            mock_choice.message = mock_message
            mock_choice.finish_reason = "stop"

            mock_response = MagicMock()
            mock_response.choices = [mock_choice]
            mock_response.model = "test-model"
            mock_response.usage = None

            mock_client.chat.completions.create.return_value = mock_response

            result = call(
                context=[{"role": "user", "content": "Think about X"}],
                model_str="ollama/test-model",
            )

            assert isinstance(result, LLMResponse)
            assert result.message.reasoning == "Hidden chain of thought."
            assert result.message.content == "Hidden chain of thought."

    def test_dual_field_precedence_reasoning_wins(self):
        """When both 'reasoning' and 'reasoning_content' exist, 'reasoning' takes precedence."""
        msg = self._make_mock_message(
            content="Final answer",
            model_extra={"reasoning": "Preferred", "reasoning_content": "Fallback"},
        )
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.reasoning == "Preferred"

    def test_empty_string_reasoning_prefers_reasoning_content(self):
        """When 'reasoning' is empty string, it is still preferred over 'reasoning_content'."""
        msg = self._make_mock_message(
            content="Final answer",
            model_extra={"reasoning": "", "reasoning_content": "Fallback"},
        )
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        # With hardened logic: empty string is not None so reasoning wins
        assert result.reasoning == ""

    def test_empty_content_no_reasoning_content(self):
        """When reasoning is None and no reasoning_content, empty content stays empty, reasoning None."""
        msg = self._make_mock_message(content="", model_extra={})
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.content == ""
        assert result.reasoning is None

    def test_reasoning_present_with_nonempty_content_no_synthesis(self):
        """When content is non-empty and reasoning exists, content is not synthesized."""
        msg = self._make_mock_message(
            content="Direct answer",
            model_extra={"reasoning": "Thinking..."},
        )
        choice = self._make_mock_choice(msg)
        result = Message.from_choice(choice)
        assert result.content == "Direct answer"
        assert result.reasoning == "Thinking..."


class TestCallFunction:
    """Tests for the call() function - token usage tracking."""

    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.settings")
    def test_call_returns_llm_response_with_usage(self, mock_settings, mock_openai):
        """Test that call() returns an LLMResponse with usage data."""
        # Setup mock settings
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None  # No semaphore limit

        # Setup mock client and response
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        # Mock usage object
        mock_usage = MagicMock()
        mock_usage.prompt_tokens = 15
        mock_usage.completion_tokens = 25
        mock_usage.total_tokens = 40

        # Mock choice and message
        mock_message = MagicMock()
        mock_message.content = "Test response"
        mock_message.role = "assistant"
        mock_message.tool_calls = None
        mock_message.model_extra = {}

        mock_choice = MagicMock()
        mock_choice.message = mock_message
        mock_choice.finish_reason = "stop"

        # Mock response
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.model = "test-model"
        mock_response.usage = mock_usage

        mock_client.chat.completions.create.return_value = mock_response

        # Call function
        context = [{"role": "user", "content": "Hello"}]
        result = call(context, model_str="ollama/llama2")

        # Verify result is LLMResponse
        assert isinstance(result, LLMResponse)
        assert isinstance(result.message, Message)
        assert result.usage is not None
        assert result.usage["prompt_tokens"] == 15
        assert result.usage["completion_tokens"] == 25
        assert result.usage["total_tokens"] == 40

    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.settings")
    def test_call_handles_missing_usage(self, mock_settings, mock_openai):
        """Test that call() handles response without usage data gracefully."""
        # Setup mock settings
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None  # No semaphore limit

        # Setup mock client and response
        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        # Mock response without usage
        mock_message = MagicMock()
        mock_message.content = "Test response"
        mock_message.role = "assistant"
        mock_message.tool_calls = None
        mock_message.model_extra = {}

        mock_choice = MagicMock()
        mock_choice.message = mock_message
        mock_choice.finish_reason = "stop"

        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.model = "test-model"
        mock_response.usage = None  # No usage data

        mock_client.chat.completions.create.return_value = mock_response

        # Call function
        context = [{"role": "user", "content": "Hello"}]
        result = call(context, model_str="ollama/llama2")

        # Verify result is LLMResponse with None usage
        assert isinstance(result, LLMResponse)
        assert result.usage is None
        assert result.message.content == "Test response"

    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.settings")
    def test_call_with_partial_usage_attributes(self, mock_settings, mock_openai):
        """Test handling of usage object with missing attributes (defaults to 0)."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None  # No semaphore limit

        mock_client = MagicMock()
        mock_openai.return_value = mock_client

        # Mock usage with only total_tokens, missing others
        mock_usage = MagicMock(spec=[])  # No attributes by default
        del mock_usage.prompt_tokens  # Ensure AttributeError if accessed
        del mock_usage.completion_tokens
        mock_usage.total_tokens = 30

        mock_message = MagicMock()
        mock_message.content = "Test"
        mock_message.role = "assistant"
        mock_message.tool_calls = None
        mock_message.model_extra = {}

        mock_choice = MagicMock()
        mock_choice.message = mock_message
        mock_choice.finish_reason = "stop"

        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.model = "test-model"
        mock_response.usage = mock_usage

        mock_client.chat.completions.create.return_value = mock_response

        context = [{"role": "user", "content": "Hello"}]
        result = call(context, model_str="ollama/llama2")

        assert isinstance(result, LLMResponse)
        assert result.usage is not None
        assert result.usage["prompt_tokens"] == 0
        assert result.usage["completion_tokens"] == 0
        assert result.usage["total_tokens"] == 30

    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.enqueue_exchange")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.create_log_run")
    @patch("wichy.llm_backend.settings")
    def test_call_none_model_str_raises_before_select_transport(
        self,
        mock_settings,
        mock_create_log_run,
        mock_select_transport,
        mock_enqueue_exchange,
        mock_openai,
    ):
        """A None model_str is rejected before any transport is selected.

        call() still creates one logical log run for the call, then fails the
        model_str validation without selecting a transport, so no exchange is
        enqueued and no client is ever constructed.
        """
        mock_settings.max_backend_connections = None

        with pytest.raises(ValueError) as exc_info:
            call([{"role": "user", "content": "hi"}], model_str=None)

        assert (
            str(exc_info.value)
            == "missing value for parameter model_str, cannot be None."
        )
        mock_create_log_run.assert_called_once_with(mock_settings)
        mock_select_transport.assert_not_called()
        mock_enqueue_exchange.assert_not_called()
        mock_openai.assert_not_called()


class TestMaxBackendConnections:
    """Tests for the max_backend_connections semaphore."""

    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.settings")
    def test_no_semaphore_when_limit_is_none(self, mock_settings, mock_openai):
        """When max_backend_connections is None, no semaphore is created."""
        mock_settings.max_backend_connections = None
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        _reset_backend_semaphore()
        assert _get_backend_semaphore() is None

    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.settings")
    def test_semaphore_created_when_limit_is_set(self, mock_settings, mock_openai):
        """When a limit is set, a Semaphore with that count is created."""
        mock_settings.max_backend_connections = 2
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        _reset_backend_semaphore()
        sem = _get_backend_semaphore()
        assert sem is not None
        assert sem._value == 2  # Semaphore internal counter

    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.settings")
    def test_second_caller_blocks_until_slot_frees(self, mock_settings, mock_openai):
        """Second caller blocks while first holds the semaphore; proceeds when freed."""
        mock_settings.max_backend_connections = 1
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_client = MagicMock()
        mock_openai.return_value = mock_client
        call_times = []

        def track_time(**kw):
            call_times.append(time.time())
            time.sleep(0.3)
            return self._mock_response("ok")

        mock_client.chat.completions.create.side_effect = track_time
        _reset_backend_semaphore()

        secondStarted = threading.Event()
        second_done = threading.Event()

        def second_caller():
            secondStarted.set()
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")
            second_done.set()

        t = threading.Thread(target=second_caller)
        t.start()
        secondStarted.wait()  # wait for thread to start and block on semaphore
        time.sleep(0.05)

        # First call is still running; second is blocked
        assert len(call_times) == 1

        _ = call([{"role": "user", "content": "hi"}], model_str="ollama/test")

        second_done.wait()
        # Second call happened after first finished
        assert len(call_times) == 2
        assert call_times[1] >= call_times[0] + 0.3

    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.settings")
    def test_semaphore_released_on_exception(self, mock_settings, mock_openai):
        """Semaphore is released even when call() raises, allowing next call to proceed."""
        mock_settings.max_backend_connections = 1
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_client = MagicMock()
        mock_openai.return_value = mock_client
        mock_client.chat.completions.create.side_effect = RuntimeError("boom")
        _reset_backend_semaphore()

        with pytest.raises(LLMBackendUnhandledException):
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")

        # Slot is free; second call succeeds (would deadlock if semaphore not released)
        mock_client.chat.completions.create.side_effect = None
        mock_client.chat.completions.create.return_value = self._mock_response("ok")
        result = call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert result.message.content == "ok"

    # --- shared helper ---
    def _mock_response(self, content: str):
        mock_usage = MagicMock()
        mock_usage.prompt_tokens = 5
        mock_usage.completion_tokens = 5
        mock_usage.total_tokens = 10
        mock_message = MagicMock()
        mock_message.content = content
        mock_message.role = "assistant"
        mock_message.tool_calls = None
        mock_message.model_extra = {}
        mock_choice = MagicMock()
        mock_choice.message = mock_message
        mock_choice.finish_reason = "stop"
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.model = "test-model"
        mock_response.usage = mock_usage
        return mock_response


class TestRetryLogic:
    """Tests for the _retry_with_backoff helper and retry paths in _call_impl."""

    def setup_method(self):
        """Reset the global semaphore before each test to avoid cross-test contamination."""
        _reset_backend_semaphore()

    def _mock_response(self, content: str = "ok"):
        mock_usage = MagicMock()
        mock_usage.prompt_tokens = 5
        mock_usage.completion_tokens = 5
        mock_usage.total_tokens = 10
        mock_message = MagicMock()
        mock_message.content = content
        mock_message.role = "assistant"
        mock_message.tool_calls = None
        mock_message.model_extra = {}
        mock_choice = MagicMock()
        mock_choice.message = mock_message
        mock_choice.finish_reason = "stop"
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.model = "test-model"
        mock_response.usage = mock_usage
        return mock_response

    def _empty_choices_response(self):
        """A response with an empty choices list (triggers empty-choices retry).

        Returns a factory so each side_effect call gets a fresh mock instance.
        """

        def _make(*args, **kwargs):
            mock_response = MagicMock()
            mock_response.choices = []
            mock_response.model = "test-model"
            mock_response.usage = None
            mock_response.error = None
            return mock_response

        return _make

    def _fake_transport(self, side_effect=None):
        """Build a local fake transport for the retry seam.

        ``select_transport`` is patched to return this, so retries can only
        succeed by reusing the same instance rather than reselecting.
        """
        transport = MagicMock()
        transport.backend = "ollama"
        transport.model = "test-model"
        transport.extra_body = {}
        transport.create = MagicMock()
        if side_effect is not None:
            transport.create.side_effect = side_effect
        transport.create_raw = MagicMock()
        return transport

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_rate_limit_retries_then_succeeds(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Rate-limit error on first two calls, success on third."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        rate_limit_error = Exception(
            "Error code: 429 - temporarily rate-limited upstream"
        )
        transport = self._fake_transport(
            [
                rate_limit_error,
                rate_limit_error,
                self._mock_response("success"),
            ]
        )
        mock_select_transport.return_value = transport

        result = call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert result.message.content == "success"
        assert transport.create.call_count == 3
        assert mock_sleep.call_count == 2
        mock_select_transport.assert_called_once_with("ollama/test", mock_settings)

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_rate_limit_exhausts_retries(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Rate-limit on every call exhausts retries and raises LLMBackendRateLimitExceeded."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        rate_limit_error = Exception(
            "Error code: 429 - temporarily rate-limited upstream"
        )
        transport = self._fake_transport(rate_limit_error)
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendRateLimitExceeded) as exc_info:
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert exc_info.value.retry_count == 3
        # MAX_RETRIES + 1 initial = 4 total calls
        assert transport.create.call_count == 4
        assert mock_sleep.call_count == 3
        assert mock_select_transport.call_count == 1

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_server_overloaded_retries_then_succeeds(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Server-overloaded error on first call, success on second."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        overloaded_error = Exception("503 - server overloaded")
        transport = self._fake_transport(
            [
                overloaded_error,
                self._mock_response("recovered"),
            ]
        )
        mock_select_transport.return_value = transport

        result = call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert result.message.content == "recovered"
        assert transport.create.call_count == 2
        assert mock_sleep.call_count == 1
        mock_select_transport.assert_called_once_with("ollama/test", mock_settings)

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_server_overloaded_exhausts_retries(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Server-overloaded on every call exhausts retries and raises LLMBackendServerOverloaded."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        overloaded_error = Exception("503 - server overloaded")
        transport = self._fake_transport(overloaded_error)
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendServerOverloaded) as exc_info:
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert exc_info.value.retry_count == 3
        assert transport.create.call_count == 4
        assert mock_sleep.call_count == 3
        assert mock_select_transport.call_count == 1

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_empty_choices_retries_then_succeeds(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Empty choices on first call, success on second."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        transport = self._fake_transport(
            [
                self._empty_choices_response()(),
                self._mock_response("got choices"),
            ]
        )
        mock_select_transport.return_value = transport

        result = call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert result.message.content == "got choices"
        assert transport.create.call_count == 2
        assert mock_sleep.call_count == 1
        mock_select_transport.assert_called_once_with("ollama/test", mock_settings)

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_empty_choices_exhausts_retries(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Empty choices on every call exhausts retries and raises LLMBackendUnhandledException."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        transport = self._fake_transport(self._empty_choices_response())
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendUnhandledException):
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert transport.create.call_count == 4
        assert mock_sleep.call_count == 3
        assert mock_select_transport.call_count == 1

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_rate_limit_backoff_values(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Rate-limit backoff uses base 3: 3, 6, 12 seconds."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        rate_limit_error = Exception(
            "Error code: 429 - temporarily rate-limited upstream"
        )
        transport = self._fake_transport(rate_limit_error)
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendRateLimitExceeded):
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")

        assert transport.create.call_count == 4
        assert mock_select_transport.call_count == 1
        sleep_args = [call.args[0] for call in mock_sleep.call_args_list]
        assert sleep_args == [3, 6, 12]

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_server_overloaded_backoff_values(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Server-overloaded backoff uses base 5: 5, 10, 20 seconds."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        overloaded_error = Exception("503 - server overloaded")
        transport = self._fake_transport(overloaded_error)
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendServerOverloaded):
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")

        assert transport.create.call_count == 4
        assert mock_select_transport.call_count == 1
        sleep_args = [call.args[0] for call in mock_sleep.call_args_list]
        assert sleep_args == [5, 10, 20]

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_empty_choices_backoff_values(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Empty-choices backoff uses base 5: 5, 10, 20 seconds."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        transport = self._fake_transport(self._empty_choices_response())
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendUnhandledException):
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")

        assert transport.create.call_count == 4
        assert mock_select_transport.call_count == 1
        sleep_args = [call.args[0] for call in mock_sleep.call_args_list]
        assert sleep_args == [5, 10, 20]

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_non_retryable_error_does_not_retry(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """A generic non-retryable error raises immediately without sleeping."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        transport = self._fake_transport(RuntimeError("unexpected boom"))
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendUnhandledException):
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert transport.create.call_count == 1
        assert mock_sleep.call_count == 0
        mock_select_transport.assert_called_once_with("ollama/test", mock_settings)

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_mixed_retry_then_unhandled(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Rate-limit on first call, then a non-retryable error on retry."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        rate_limit_error = Exception(
            "Error code: 429 - temporarily rate-limited upstream"
        )
        transport = self._fake_transport(
            [
                rate_limit_error,
                RuntimeError("different error"),
            ]
        )
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendUnhandledException):
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert transport.create.call_count == 2
        assert mock_sleep.call_count == 1
        mock_select_transport.assert_called_once_with("ollama/test", mock_settings)

    @pytest.mark.parametrize(
        "error_msg",
        [
            "timeout",
            "Request timed out",
            "Error code: 408 - Request Timeout",
            "Error code: 504 - Gateway Timeout",
            "operation timed out",
        ],
    )
    def test_message_indicates_timeout_error(self, error_msg):
        """message_indicates_timeout_error detects various timeout phrasings."""
        assert message_indicates_timeout_error(Exception(error_msg)) is True

    @pytest.mark.parametrize(
        "error_msg",
        [
            "server overloaded",
            "rate limit exceeded",
            "unexpected error",
            "connection refused",
            "",
        ],
    )
    def test_message_indicates_timeout_error_negative(self, error_msg):
        """message_indicates_timeout_error does not match non-timeout errors."""
        assert message_indicates_timeout_error(Exception(error_msg)) is False

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_timeout_retries_then_succeeds(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Timeout error on first call, success on second."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        timeout_error = Exception("Error code: 504 - Gateway Timeout")
        transport = self._fake_transport(
            [
                timeout_error,
                self._mock_response("recovered"),
            ]
        )
        mock_select_transport.return_value = transport

        result = call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert result.message.content == "recovered"
        assert transport.create.call_count == 2
        assert mock_sleep.call_count == 1
        mock_select_transport.assert_called_once_with("ollama/test", mock_settings)

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_timeout_exhausts_retries(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Timeout on every call exhausts retries and raises LLMBackendServerOverloaded."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        timeout_error = Exception("Request timed out")
        transport = self._fake_transport(timeout_error)
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendServerOverloaded) as exc_info:
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")
        assert exc_info.value.retry_count == 3
        assert transport.create.call_count == 4
        assert mock_sleep.call_count == 3
        assert mock_select_transport.call_count == 1

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.select_transport")
    @patch("wichy.llm_backend.settings")
    def test_timeout_backoff_values(
        self, mock_settings, mock_select_transport, mock_sleep
    ):
        """Timeout backoff uses base 5: 5, 10, 20 seconds (same as server-overloaded)."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None

        timeout_error = Exception("Error code: 408 - Request Timeout")
        transport = self._fake_transport(timeout_error)
        mock_select_transport.return_value = transport

        with pytest.raises(LLMBackendServerOverloaded):
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")

        assert transport.create.call_count == 4
        assert mock_select_transport.call_count == 1
        sleep_args = [call.args[0] for call in mock_sleep.call_args_list]
        assert sleep_args == [5, 10, 20]


class TestSelectTransportProviders:
    """Provider selection through the real select_transport function."""

    @patch("wichy.llm_backend.OpenAI")
    def test_ollama_selection_builds_client_and_transport(self, mock_openai):
        """Ollama uses the configured base URL with the literal 'ollama' key."""
        settings_obj = SimpleNamespace(ollama_base_url="http://localhost:11434/v1")

        transport = select_transport("ollama/llama-3.2", settings_obj)

        mock_openai.assert_called_once_with(
            base_url="http://localhost:11434/v1",
            api_key="ollama",
        )
        assert isinstance(transport, OpenAITransport)
        assert transport.client is mock_openai.return_value
        assert transport.backend == "ollama"
        assert transport.model == "llama-3.2"
        assert transport.extra_body == {}

    @patch("wichy.llm_backend.OpenAI")
    def test_llama_cpp_selection_uses_fixed_model(self, mock_openai):
        """llama_cpp ignores the model suffix and uses the fixed server model."""
        settings_obj = SimpleNamespace(llama_cpp_base_url="http://localhost:8080")

        transport = select_transport("llama_cpp/ignored-model", settings_obj)

        mock_openai.assert_called_once_with(
            base_url="http://localhost:8080",
            api_key="sk-local",
        )
        assert transport.backend == "llama_cpp"
        assert transport.model == "model-set-by-llama-server"
        assert transport.extra_body == {}

    @patch("wichy.llm_backend.OpenAI")
    def test_open_router_selection_sets_provider_extra_body(self, mock_openai):
        """OpenRouter forwards the price-sorted router body and the API key."""
        settings_obj = SimpleNamespace(
            openrouter_base_url="https://openrouter.ai/api/v1",
            openrouter_api_key="sk-or-test",
        )

        transport = select_transport("open_router/meta/llama", settings_obj)

        mock_openai.assert_called_once_with(
            base_url="https://openrouter.ai/api/v1",
            api_key="sk-or-test",
        )
        assert transport.backend == "open_router"
        assert transport.model == "meta/llama"
        assert transport.extra_body == {
            "provider": {"allow_fallbacks": True, "sort": "price"}
        }

    @patch("wichy.llm_backend.OpenAI")
    def test_open_router_missing_key_raises_exact_value_error(self, mock_openai):
        """A missing OpenRouter key fails before any client is constructed."""
        settings_obj = SimpleNamespace(
            openrouter_base_url="https://openrouter.ai/api/v1",
            openrouter_api_key=None,
        )

        with pytest.raises(ValueError) as exc_info:
            select_transport("open_router/meta/llama", settings_obj)

        assert (
            str(exc_info.value) == "using backend open_router requires env variable "
            "OPEN_ROUTER_API_KEY, it is missing."
        )
        mock_openai.assert_not_called()

    @patch("wichy.llm_backend.OpenAI")
    def test_generic_selection_parses_url_and_uses_openai_key(self, mock_openai):
        """generic/<host>##<model> builds the URL and honours openai_api_key."""
        settings_obj = SimpleNamespace(openai_api_key="sk-generic-test")

        transport = select_transport("generic/localhost:8080##llama-3", settings_obj)

        mock_openai.assert_called_once_with(
            base_url="http://localhost:8080/v1",
            api_key="sk-generic-test",
        )
        assert transport.backend == "generic"
        assert transport.model == "llama-3"
        assert transport.extra_body == {}

    @patch("wichy.llm_backend.OpenAI")
    def test_generic_selection_falls_back_to_sk_generic(self, mock_openai):
        """Without openai_api_key the generic backend uses 'sk-generic'."""
        settings_obj = SimpleNamespace(openai_api_key=None)

        transport = select_transport("generic/api.example.com##gpt-4", settings_obj)

        mock_openai.assert_called_once_with(
            base_url="https://api.example.com/v1",
            api_key="sk-generic",
        )
        assert transport.backend == "generic"
        assert transport.model == "gpt-4"

    @patch("wichy.llm_backend.OpenAI")
    def test_config_selection_without_extra_body(self, mock_openai, tmp_path):
        """A real config file without extra_body resolves to an empty body."""
        config_file = tmp_path / "plain.json"
        config_file.write_text(
            json.dumps(
                {
                    "base_url": "http://localhost:9000/v1",
                    "model": "config-model",
                    "api_key": "sk-config",
                }
            )
        )

        transport = select_transport(f"config/{config_file}", SimpleNamespace())

        mock_openai.assert_called_once_with(
            base_url="http://localhost:9000/v1",
            api_key="sk-config",
        )
        assert transport.backend == "config"
        assert transport.model == "config-model"
        assert transport.extra_body == {}

    @patch("wichy.llm_backend.OpenAI")
    def test_config_selection_with_truthy_extra_body(self, mock_openai, tmp_path):
        """A real config file's extra_body mapping is forwarded unchanged."""
        config_file = tmp_path / "with-extra.json"
        config_file.write_text(
            json.dumps(
                {
                    "base_url": "http://localhost:9100/v1",
                    "model": "config-extra-model",
                    "api_key": "sk-config-extra",
                    "extra_body": {"provider": {"allow_fallbacks": True}},
                }
            )
        )

        transport = select_transport(f"config/{config_file}", SimpleNamespace())

        mock_openai.assert_called_once_with(
            base_url="http://localhost:9100/v1",
            api_key="sk-config-extra",
        )
        assert transport.backend == "config"
        assert transport.model == "config-extra-model"
        assert transport.extra_body == {"provider": {"allow_fallbacks": True}}

    @patch("wichy.llm_backend.OpenAI")
    def test_unknown_backend_raises_exact_value_error(self, mock_openai):
        """Unknown provider prefixes raise the exact documented message."""
        with pytest.raises(ValueError) as exc_info:
            select_transport("bogus/model", SimpleNamespace())

        assert (
            str(exc_info.value)
            == "Unknown backend: bogus. Use 'ollama', 'llama_cpp', 'open_router', "
            "'generic', or 'config', got model string: bogus/model"
        )
        mock_openai.assert_not_called()


class TestProviderBodyMatrix:
    """Exact provider bodies through public call() with real selection."""

    _SETTINGS_BY_PROVIDER = {
        "ollama": {"ollama_base_url": "http://localhost:11434/v1"},
        "llama_cpp": {"llama_cpp_base_url": "http://localhost:8080"},
        "open_router": {
            "openrouter_base_url": "https://openrouter.ai/api/v1",
            "openrouter_api_key": "sk-or-test",
        },
        "generic": {"openai_api_key": "sk-generic-test"},
        "config": {},
    }

    @pytest.mark.parametrize(
        "provider,model_str,expected_body",
        [
            ("ollama", "ollama/llama-3.2", {}),
            ("llama_cpp", "llama_cpp/ignored-model", {}),
            (
                "open_router",
                "open_router/meta/llama",
                {"provider": {"allow_fallbacks": True, "sort": "price"}},
            ),
            ("generic", "generic/localhost:8080##llama-3", {}),
            ("config", None, {}),
            ("config", None, {"provider": {"allow_fallbacks": True}}),
        ],
    )
    @pytest.mark.parametrize("raw", [False, True], ids=["plain", "raw"])
    @patch("wichy.llm_backend.enqueue_exchange")
    @patch("wichy.llm_backend.create_log_run")
    @patch("wichy.llm_backend.OpenAI")
    def test_provider_body_matrix(
        self,
        mock_openai,
        mock_create_log_run,
        mock_enqueue_exchange,
        provider,
        model_str,
        expected_body,
        raw,
        tmp_path,
    ):
        """Each provider forwards its exact body through the selected method."""
        if provider == "config":
            config_file = tmp_path / "backend.json"
            config_data = {
                "base_url": "http://localhost:9200/v1",
                "model": "config-model",
                "api_key": "sk-config",
            }
            if expected_body:
                config_data["extra_body"] = expected_body
            config_file.write_text(json.dumps(config_data))
            model_str = f"config/{config_file}"

        settings_obj = SimpleNamespace(
            max_backend_connections=None,
            show_reasoning_extract_prefix_and_suffix=False,
            **self._SETTINGS_BY_PROVIDER[provider],
        )
        mock_create_log_run.side_effect = lambda _settings: (
            LogRun(
                call_id="matrix",
                capture=LogCaptureSettings(),
                writer=WriterSettings(),
            )
            if raw
            else None
        )

        captured = {}
        method_name = "create_raw" if raw else "create"

        def capture(selected_transport, request):
            captured["request"] = request
            if raw:
                raw_response = MagicMock()
                raw_response.parse.return_value = _make_completion_response("matrix")
                return raw_response
            return _make_completion_response("matrix")

        with patch("wichy.llm_backend.settings", settings_obj):
            transport = select_transport(model_str, settings_obj)
            with patch.object(OpenAITransport, method_name, capture):
                result = call(
                    [{"role": "user", "content": "hi"}],
                    model_str=model_str,
                )

        assert result.message.content == "matrix"
        request = captured["request"]
        assert isinstance(request, CompletionRequest)
        assert request.model == transport.model
        assert request.extra_body == expected_body
        if raw:
            mock_openai.return_value.chat.completions.create.assert_not_called()
        else:
            mock_openai.return_value.chat.completions.with_raw_response.create.assert_not_called()
        mock_create_log_run.assert_called_once_with(settings_obj)


class TestOpenAITransport:
    """Unit tests for the OpenAITransport SDK call surface."""

    def _transport(self, extra_body=None):
        return OpenAITransport(
            client=MagicMock(),
            backend="ollama",
            model="ollama-model",
            extra_body=extra_body if extra_body is not None else {},
        )

    def test_create_forwards_exact_sdk_keywords(self):
        """create() forwards model/messages/tools/allowlisted args/extra_body."""
        transport = self._transport(extra_body={"provider": {"sort": "price"}})
        request = CompletionRequest(
            model="request-model",
            messages=[{"role": "user", "content": "hi"}],
            tool_defs=[{"type": "function"}],
            forwarded={"temperature": 0.2, "max_tokens": 32},
            extra_body={"provider": {"sort": "price"}},
        )

        result = transport.create(request)

        transport.client.chat.completions.create.assert_called_once_with(
            model="request-model",
            messages=[{"role": "user", "content": "hi"}],
            tools=[{"type": "function"}],
            temperature=0.2,
            max_tokens=32,
            extra_body={"provider": {"sort": "price"}},
        )
        assert result is transport.client.chat.completions.create.return_value

    def test_create_copies_extra_body_for_each_call(self):
        """Each create() call gets an independent extra_body copy, even when {}."""
        transport = self._transport()
        transport.client.chat.completions.create.side_effect = [
            _make_completion_response("first"),
            _make_completion_response("second"),
        ]
        first_request = CompletionRequest(model="m", messages=[], extra_body={})
        second_request = CompletionRequest(model="m", messages=[], extra_body={})

        transport.create(first_request)
        transport.create(second_request)

        calls = transport.client.chat.completions.create.call_args_list
        first_body = calls[0].kwargs["extra_body"]
        second_body = calls[1].kwargs["extra_body"]
        assert first_body == {}
        assert second_body == {}
        assert first_body is not first_request.extra_body
        assert second_body is not second_request.extra_body
        assert first_body is not second_body

    def test_create_raw_forwards_exact_sdk_keywords(self):
        """create_raw() uses with_raw_response and forwards the same keywords."""
        transport = self._transport(extra_body={"flag": True})
        request = CompletionRequest(
            model="raw-model",
            messages=[{"role": "user", "content": "raw"}],
            tool_defs=None,
            forwarded={"top_p": 0.5},
            extra_body={"flag": True},
        )
        raw = MagicMock()
        transport.client.chat.completions.with_raw_response.create.return_value = raw

        result = transport.create_raw(request)

        transport.client.chat.completions.with_raw_response.create.assert_called_once_with(
            model="raw-model",
            messages=[{"role": "user", "content": "raw"}],
            tools=None,
            top_p=0.5,
            extra_body={"flag": True},
        )
        assert result is raw
        raw.parse.assert_not_called()

    def test_create_raw_copies_extra_body(self):
        """create_raw() also hands the SDK a fresh copy of the body."""
        transport = self._transport()
        request = CompletionRequest(model="m", messages=[], extra_body={})

        transport.create_raw(request)

        kwargs = (
            transport.client.chat.completions.with_raw_response.create.call_args.kwargs
        )
        assert kwargs["extra_body"] == {}
        assert kwargs["extra_body"] is not request.extra_body


class TestSubstitutedTransportRequestBuilding:
    """Request construction through public call() with a fake transport."""

    @patch("wichy.llm_backend.settings")
    @patch("wichy.llm_backend.select_transport")
    def test_call_builds_request_and_merges_forwarded_args(
        self, mock_select_transport, mock_settings
    ):
        """call() filters args, merges kwargs last, and copies transport body."""
        mock_settings.max_backend_connections = None
        mock_settings.show_reasoning_extract_prefix_and_suffix = False

        transport = MagicMock()
        transport.backend = "ollama"
        transport.model = "transport-model"
        transport.extra_body = {"provider": {"allow_fallbacks": True}}
        transport.create.return_value = _make_completion_response("done")
        mock_select_transport.return_value = transport

        captured = {}

        def capture(request):
            captured["request"] = request
            return _make_completion_response("done")

        transport.create.side_effect = capture

        context = [{"role": "user", "content": "hi"}]
        tool_defs = [{"type": "function", "function": {"name": "f"}}]
        result = call(
            context,
            tool_defs=tool_defs,
            model_str="ollama/ignored",
            extra_args={"temperature": 0.1, "not_allowed": True},
            temperature=0.9,
            top_p=0.5,
            bogus_arg="dropped",
            extra_body={"caller": True},
        )

        assert result.message.content == "done"
        transport.create.assert_called_once()
        request = captured["request"]
        assert isinstance(request, CompletionRequest)
        assert request.model == "transport-model"
        assert request.messages == context
        assert request.tool_defs == tool_defs
        assert request.forwarded == {"temperature": 0.9, "top_p": 0.5}
        assert request.extra_body == {"provider": {"allow_fallbacks": True}}
        assert request.extra_body is not transport.extra_body

    @patch("wichy.llm_backend.settings")
    @patch("wichy.llm_backend.select_transport")
    def test_call_falsy_non_dict_extra_args_is_ignored(
        self, mock_select_transport, mock_settings
    ):
        """A falsy non-dict extra_args skips dict validation and adds nothing."""
        mock_settings.max_backend_connections = None
        mock_settings.show_reasoning_extract_prefix_and_suffix = False

        transport = MagicMock()
        transport.backend = "ollama"
        transport.model = "m"
        transport.extra_body = {}
        transport.create.return_value = _make_completion_response()
        mock_select_transport.return_value = transport

        call(
            [{"role": "user", "content": "hi"}],
            model_str="ollama/ignored",
            extra_args=[],
            max_tokens=11,
        )

        request = transport.create.call_args.args[0]
        assert request.forwarded == {"max_tokens": 11}
        assert request.extra_body == {}

    @patch("wichy.llm_backend.settings")
    @patch("wichy.llm_backend.select_transport")
    def test_call_truthy_non_dict_extra_args_raises_exact_type_error(
        self, mock_select_transport, mock_settings
    ):
        """A truthy non-dict extra_args raises before the transport is used."""
        mock_settings.max_backend_connections = None
        mock_settings.show_reasoning_extract_prefix_and_suffix = False

        transport = MagicMock()
        transport.backend = "ollama"
        transport.model = "m"
        transport.extra_body = {}
        mock_select_transport.return_value = transport

        with pytest.raises(TypeError) as exc_info:
            call(
                [{"role": "user", "content": "hi"}],
                model_str="ollama/ignored",
                extra_args="not-a-dict",
            )

        assert str(exc_info.value) == "extra_args must be a dict if provided"
        transport.create.assert_not_called()


class TestRealPathRetries:
    """Retry coverage through real selection and real OpenAITransport."""

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.settings")
    def test_rate_limit_retries_then_succeeds_with_real_transport(
        self, mock_settings, mock_openai, mock_sleep
    ):
        """Rate-limit errors retry the same real transport until success."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None
        mock_settings.show_reasoning_extract_prefix_and_suffix = False

        rate_limit_error = Exception(
            "Error code: 429 - temporarily rate-limited upstream"
        )
        client = MagicMock()
        mock_openai.return_value = client
        client.chat.completions.create.side_effect = [
            rate_limit_error,
            rate_limit_error,
            _make_completion_response("recovered"),
        ]

        result = call([{"role": "user", "content": "hi"}], model_str="ollama/test")

        assert result.message.content == "recovered"
        mock_openai.assert_called_once_with(
            base_url="http://localhost:11434/v1",
            api_key="ollama",
        )
        assert client.chat.completions.create.call_count == 3
        assert mock_sleep.call_count == 2

    @patch("wichy.llm_backend.time.sleep")
    @patch("wichy.llm_backend.OpenAI")
    @patch("wichy.llm_backend.settings")
    def test_empty_choices_exhausts_with_single_real_client(
        self, mock_settings, mock_openai, mock_sleep
    ):
        """Empty choices exhaust retries on one client and raise a typed error."""
        mock_settings.ollama_base_url = "http://localhost:11434/v1"
        mock_settings.max_backend_connections = None
        mock_settings.show_reasoning_extract_prefix_and_suffix = False

        client = MagicMock()
        mock_openai.return_value = client
        client.chat.completions.create.side_effect = (
            lambda *args, **kwargs: _make_empty_choices_response()
        )

        with pytest.raises(LLMBackendUnhandledException) as exc_info:
            call([{"role": "user", "content": "hi"}], model_str="ollama/test")

        assert "API did not return choices" in str(exc_info.value)
        mock_openai.assert_called_once_with(
            base_url="http://localhost:11434/v1",
            api_key="ollama",
        )
        assert client.chat.completions.create.call_count == MAX_RETRIES + 1
        assert mock_sleep.call_count == MAX_RETRIES
