import threading
import time
from dataclasses import dataclass, field
from threading import Semaphore
from typing import Any, Dict, List, Optional, Protocol, Union

from openai import BadRequestError, OpenAI
from pydantic import BaseModel

from wichy.config import settings
from wichy.config.backend_resolver import resolve_config_backend
from wichy.console import user_console
from wichy.helpers.console import console
from wichy.llm_backend_log_config import LogRun, create_log_run
from wichy.llm_backend_log_writer import enqueue_exchange
from wichy.llm_backend_logging import capture_error, capture_exchange

# Global semaphore controlling concurrent call() invocations.
# Lazily initialized; None means "unlimited".
_semaphore: Optional[Semaphore] = None
_semaphore_lock = threading.Lock()

# Maximum retry attempts for transient LLM backend errors.
MAX_RETRIES = 3

# Allowlist of parameters safe to forward to the OpenAI API.
# Defined at module level so it is not rebuilt on every call.
ALLOWED_FORWARD_KEYS = {
    "max_tokens",
    "temperature",
    "top_p",
    "n",
    "stop",
    "presence_penalty",
    "frequency_penalty",
    "logit_bias",
    "timeout",
    "response_format",
}


class LLMBackendContextLimitReached(Exception):
    def __init__(
        self,
        allowed_max=None,
        current_count=None,
        message="current context exceeds LLM backend limits",
    ):
        self.allowed_max = allowed_max
        self.current_count = current_count
        self.message = message
        super().__init__(self.message)

    def __str__(self):
        m = f"{self.message}"
        if self.allowed_max:
            m += f" allowed_max_tokens={self.allowed_max}"

        if self.current_count:
            m += f" current_token_count={self.current_count}"
        return m


class LLMBackendMultimodalNotSupported(Exception):
    """Raised when the backend model doesn't support multimodal content."""

    def __init__(self, message="backend model does not support multimodal content"):
        self.message = message
        super().__init__(self.message)

    def __str__(self):
        return self.message


class LLMBackendUnhandledException(Exception):
    """Raised when the backend throws some error we have not handled"""

    def __init__(self, message="backend error that we have no handler for."):
        self.message = message
        super().__init__(self.message)

    def __str__(self):
        return self.message


class LLMBackendRateLimitExceeded(Exception):
    """Raised when the LLM backend rate limit is exceeded after maximum retries."""

    def __init__(
        self, message="rate limit exceeded after maximum retries", retry_count=None
    ):
        self.retry_count = retry_count
        self.message = message
        super().__init__(self.message)

    def __str__(self):
        m = self.message
        if self.retry_count is not None:
            m += f" (attempted {self.retry_count} retries)"
        return m


class LLMBackendServerOverloaded(Exception):
    """Raised when the LLM backend is overloaded after maximum retries."""

    def __init__(
        self, message="server overloaded after maximum retries", retry_count=None
    ):
        self.retry_count = retry_count
        self.message = message
        super().__init__(self.message)

    def __str__(self):
        m = self.message
        if self.retry_count is not None:
            m += f" (attempted {self.retry_count} retries)"
        return m


class function(BaseModel):
    arguments: str
    name: str


class called_tool(BaseModel):
    id: str
    type: str
    function: function


class Message(BaseModel):
    content: Union[str, List[Dict[str, Any]]]
    role: str
    tool_calls: Optional[List[called_tool]] = None
    finish_reason: str
    reasoning: Optional[str] = None

    @classmethod
    def from_choice(cls, c):
        m = c.message
        content = m.content
        if content is None:
            content = ""

        # Extract reasoning from model_extra — providers use "reasoning" or
        # "reasoning_content" depending on the backend.
        reasoning = None
        extra = getattr(m, "model_extra", None) or {}
        if extra:
            reasoning = (
                extra.get("reasoning")
                if extra.get("reasoning") is not None
                else extra.get("reasoning_content")
            )

        # When finish_reason == "stop" and content is empty but reasoning
        # exists, synthesize displayable content.
        if reasoning and not content.strip() and c.finish_reason == "stop":
            user_console.print(
                "[dim][bold]→[/bold] LLM backend:[/dim][yellow]warn:[/yellow] LLM returned empty content on stop, using reasoning as content."
            )
            content = reasoning
            if settings.show_reasoning_extract_prefix_and_suffix:
                content = f"REASONING EXTRACT\n\n{content}\n\nEND REASONING EXTRACT"

        x = []
        if m.tool_calls:
            for t in m.tool_calls:
                cid = t.id
                tool_type = t.type
                function_args = t.function.arguments
                function_name = t.function.name
                x.append(
                    called_tool(
                        id=cid,
                        type=tool_type,
                        function=function(name=function_name, arguments=function_args),
                    )
                )
        else:
            x = None

        return cls(
            content=content,
            role=m.role,
            tool_calls=x,
            finish_reason=c.finish_reason,
            reasoning=reasoning,
        )


class LLMResponse(BaseModel):
    """Container for LLM response including token usage data."""

    message: Message
    usage: Optional[Dict[str, int]] = (
        None  # contains prompt_tokens, completion_tokens, total_tokens
    )


def backend_and_model_from_model_str(model_str: str):
    """
    Takes a string on format <backend>/<model_path>/<longer_sub_path>

    Args:
        model_str: string containing both backend and model name

    Returns:
        tuple (backend,model)
    """
    parts = model_str.strip().split("/")
    backend = parts[0]
    model = "/".join(parts[1:])
    model = model.strip()
    return (backend, model)


def parse_generic_backend(model_str: str):
    """
    Parse generic backend string: generic/<host>[:<port>]##<model>

    Args:
        model_str: string in format "generic/<host>[:<port>]##<model>"

    Returns:
        tuple (base_url, model) where base_url includes the /v1 suffix

    Examples:
        "generic/localhost:8080##llama-3" -> ("http://localhost:8080/v1", "llama-3")
        "generic/api.myservice.com##gpt-4" -> ("https://api.myservice.com/v1", "gpt-4")
        "generic/192.168.1.10:9000##my-model" -> ("http://192.168.1.10:9000/v1", "my-model")
    """
    parts = model_str.strip().split("/")
    if len(parts) < 2:
        raise ValueError(
            f"Invalid generic backend format. Expected 'generic/<host>##<model>', got: {model_str}"
        )

    host_model_part = "/".join(parts[1:])
    if "##" not in host_model_part:
        raise ValueError(
            f"Invalid generic backend format. Expected 'generic/<host>##<model>', got: {model_str}"
        )

    host_part, model = host_model_part.split("##", 1)
    model = model.strip()

    if not host_part:
        raise ValueError(f"Host is empty in generic backend: {model_str}")

    if not model:
        raise ValueError(f"Model is empty in generic backend: {model_str}")

    # Determine protocol and build base_url
    # Default to http for localhost/local IPs, https otherwise
    if (
        host_part.startswith("localhost")
        or host_part.startswith("127.")
        or host_part.startswith("192.168.")
        or host_part.startswith("10.")
        or host_part.startswith("172.")
    ):
        base_url = f"http://{host_part}/v1"
    else:
        base_url = f"https://{host_part}/v1"

    return (base_url, model)


def message_indicates_context_length_reached(m: str) -> bool:
    m = m.lower()
    if "maximum" in m and "context" in m and "length" in m:
        return True

    if (
        "context" in m
        and ("exceeds" in m or "exceeded" in m)
        and ("limit" in m or "length" in m)
    ):
        return True

    # can be extended with more conditions

    return False


def message_indicates_server_overloaded(error) -> bool:
    m = str(error).lower()
    return "server overloaded" in m or ("503" in m and "overload" in m)


def message_indicates_timeout_error(error) -> bool:
    m = str(error).lower()
    return "timeout" in m or "timed out" in m or "408" in m or "504" in m


def message_indicates_rate_limit(error) -> bool:
    m = str(error).lower()
    if "temporarily rate-limited upstream" in m:
        return True

    if "Error code".lower() in m and "429" in m and "rate" in m and "limit" in m:
        return True

    return False


def error_indicates_multimodal_not_supported(error) -> bool:
    """
    Check if an error indicates the model doesn't support multimodal content.

    Args:
        error: The exception or error object

    Returns:
        True if the error indicates multimodal content is not supported
    """
    # Check for various error patterns that indicate multimodal not supported
    error_str = str(error).lower()

    # Patterns that indicate multimodal content involvement
    multimodal_patterns = [
        "image_url",  # OpenAI-style error
        "image",  # Generic image reference
        "multimodal",
        "content type",
        "invalid content",
        "unsupported content",
        "content_part",
        "does not support image",
        "vision",
    ]

    # Must also have some indication this is about content type not supported
    type_indicators = [
        "unsupported",
        "invalid",
        "not supported",
        "does not support",
        "does not have",
        "cannot process",
    ]

    # Specific error messages that definitively indicate multimodal not supported
    # These bypass the pattern + type_indicator requirement
    definitive_patterns = [
        "no endpoints found that support image input",  # OpenRouter-style 404
        "does not support image",
        "image input not supported",
        "vision not supported",
        "multimodal not supported",
    ]

    # Check definitive patterns first
    if any(p in error_str for p in definitive_patterns):
        return True

    has_pattern = any(p in error_str for p in multimodal_patterns)
    has_type_indicator = any(p in error_str for p in type_indicators)

    return has_pattern and has_type_indicator


def _get_backend_semaphore() -> Optional[Semaphore]:
    """
    Return the global backend semaphore, creating it if needed.

    Thread-safe via double-checked locking. Returns None when
    settings.max_backend_connections is None (no limit).
    """
    if settings.max_backend_connections is None:
        return None
    global _semaphore
    if _semaphore is None:
        with _semaphore_lock:
            if _semaphore is None:
                _semaphore = Semaphore(settings.max_backend_connections)
    return _semaphore


@dataclass
class CompletionRequest:
    """A single completion request handed to a transport."""

    model: str
    messages: Any
    tool_defs: Any = None
    forwarded: Dict[str, Any] = field(default_factory=dict)
    extra_body: Dict[str, Any] = field(default_factory=dict)


class Transport(Protocol):
    """Internal transport protocol for issuing completion requests."""

    backend: str
    model: str
    extra_body: Dict[str, Any]

    def create(self, request: CompletionRequest) -> Any: ...

    def create_raw(self, request: CompletionRequest) -> Any: ...


@dataclass
class OpenAITransport:
    """OpenAI-backed transport holding a single configured client."""

    client: OpenAI
    backend: str
    model: str
    extra_body: Dict[str, Any] = field(default_factory=dict)

    def create(self, request: CompletionRequest) -> Any:
        return self.client.chat.completions.create(
            model=request.model,
            messages=request.messages,
            tools=request.tool_defs,
            **request.forwarded,
            extra_body={**request.extra_body},
        )

    def create_raw(self, request: CompletionRequest) -> Any:
        return self.client.chat.completions.with_raw_response.create(
            model=request.model,
            messages=request.messages,
            tools=request.tool_defs,
            **request.forwarded,
            extra_body={**request.extra_body},
        )


def select_transport(model_str: str, settings: Any) -> OpenAITransport:
    """Resolve a model string to a configured :class:`OpenAITransport`.

    Mirrors the provider resolution performed by ``_call_impl`` without
    changing runtime behavior.
    """
    backend, model_name = backend_and_model_from_model_str(model_str)

    extra_body: Dict[str, Any] = {}
    model = None
    if backend == "ollama":
        client = OpenAI(
            base_url=settings.ollama_base_url,
            api_key="ollama",
        )
        if model_name is None:
            raise ValueError("parameter model_name is required for backend ollama.")
        model = model_name
    elif backend == "llama_cpp":
        client = OpenAI(base_url=settings.llama_cpp_base_url, api_key="sk-local")
        model = "model-set-by-llama-server"
    elif backend == "open_router":
        api_key = settings.openrouter_api_key
        if api_key is None:
            raise ValueError(
                "using backend open_router requires env variable OPEN_ROUTER_API_KEY, it is missing."
            )
        client = OpenAI(
            base_url=settings.openrouter_base_url,
            api_key=api_key,
        )
        model = model_name
        extra_body = {"provider": {"allow_fallbacks": True, "sort": "price"}}
    elif backend == "generic":
        base_url, model = parse_generic_backend(model_str)
        api_key = settings.openai_api_key or "sk-generic"
        client = OpenAI(base_url=base_url, api_key=api_key)
    elif backend == "config":
        base_url, api_key, model, cfg_extra_body = resolve_config_backend(model_str)
        client = OpenAI(base_url=base_url, api_key=api_key)
        if cfg_extra_body:
            extra_body = cfg_extra_body
    else:
        raise ValueError(
            f"Unknown backend: {backend}. Use 'ollama', 'llama_cpp', 'open_router', 'generic', or 'config', got model string: {model_str}"
        )

    return OpenAITransport(
        client=client,
        backend=backend,
        model=model,
        extra_body=extra_body,
    )


def call(context, tool_defs=None, model_str=None, extra_args=None, **extra_kwargs):
    """
    Call an LLM backend with the given context and tools.

    Acquires the global semaphore (if configured) before delegating to _call_impl.
    """
    # Create one logical logging run per call() and thread it through the
    # semaphore and every retry. create_log_run never raises, but stay defensive.
    try:
        log_run = create_log_run(settings)
    except Exception:
        log_run = None

    sem = _get_backend_semaphore()
    if sem is None:
        if model_str is None:
            raise ValueError("missing value for parameter model_str, cannot be None.")
        transport = select_transport(model_str, settings)
        return _call_impl(
            context,
            tool_defs,
            model_str,
            extra_args,
            _log_run=log_run,
            _transport=transport,
            **extra_kwargs,
        )
    with sem:
        if model_str is None:
            raise ValueError("missing value for parameter model_str, cannot be None.")
        transport = select_transport(model_str, settings)
        return _call_impl(
            context,
            tool_defs,
            model_str,
            extra_args,
            _log_run=log_run,
            _transport=transport,
            **extra_kwargs,
        )


def _call_impl(
    context,
    tool_defs=None,
    model_str=None,
    extra_args=None,
    *,
    _transport: Transport,
    retry_count: int = 0,
    _log_run: Optional[LogRun] = None,
    **extra_kwargs,
):
    """
    Internal implementation of LLM backend call.

    extra_args: optional dict of parameters to forward to client.chat.completions.create
    extra_kwargs: alternative way to pass forwarded parameters as kwargs
    _transport: required transport selected by call() (private)
    retry_count: explicit retry counter for rate limit handling
    _log_run: optional logging run threaded through retries (private)
    """
    backend = _transport.backend
    model = _transport.model

    # Build forwarded arguments
    forwarded = {}
    if extra_args:
        if not isinstance(extra_args, dict):
            raise TypeError("extra_args must be a dict if provided")
        forwarded.update(extra_args)
    forwarded.update(extra_kwargs)

    # keep only allowed keys to avoid invalid API errors
    forwarded = {k: v for k, v in forwarded.items() if k in ALLOWED_FORWARD_KEYS}

    request = CompletionRequest(
        model=model,
        messages=context,
        tool_defs=tool_defs,
        forwarded=forwarded,
        extra_body={**_transport.extra_body},
    )

    # Make the API call
    console.log(f"calling llm endpoint [backend={backend}, model={model}]")
    start_time = time.time()

    def _capture_success(raw: Any, response_obj: Any) -> None:
        """Best-effort capture+enqueue of a successful exchange.

        Never raises and never affects inference.
        """
        try:
            if _log_run is None:
                return
            capture = _log_run.capture
            metadata: Dict[str, Any] = {}
            response_model = getattr(response_obj, "model", None)
            if response_model is not None:
                metadata["response_model"] = response_model
            record = capture_exchange(
                raw,
                call_id=_log_run.call_id,
                model=model,
                log_request=capture.request,
                log_response=capture.response,
                max_body_bytes=capture.max_body_bytes,
                attempt=retry_count,
                backend=backend,
                duration_ms=(time.time() - start_time) * 1000,
                metadata=metadata or None,
            )
            if record is not None:
                enqueue_exchange(record, writer_settings=_log_run.writer)
        except Exception:
            return

    def _capture_failure(
        exc: Exception,
        request_obj: Any = None,
        response_obj: Any = None,
        metadata: Optional[Dict[str, Any]] = None,
        classified_as: Optional[str] = None,
    ) -> None:
        """Best-effort capture+enqueue of a failed attempt.

        Never raises and never affects inference. Exception messages are
        deliberately not recorded.
        """
        try:
            if _log_run is None:
                return
            capture = _log_run.capture
            if request_obj is None:
                request_obj = getattr(exc, "request", None)
            if response_obj is None:
                response_obj = getattr(exc, "response", None)
            if request_obj is None and raw is not None:
                try:
                    request_obj = raw.http_request
                except Exception:
                    request_obj = None
            if response_obj is None and raw is not None:
                try:
                    response_obj = raw.http_response
                except Exception:
                    response_obj = None
            merged_metadata: Dict[str, Any] = {
                "outcome": "error",
                "error_type": type(exc).__name__,
            }
            if metadata:
                merged_metadata.update(metadata)
            if classified_as is not None:
                merged_metadata["classified_as"] = classified_as
            record = capture_error(
                exc,
                call_id=_log_run.call_id,
                model=model,
                log_request=capture.request,
                log_response=capture.response,
                request=request_obj,
                response=response_obj,
                max_body_bytes=capture.max_body_bytes,
                attempt=retry_count,
                backend=backend,
                duration_ms=(time.time() - start_time) * 1000,
                metadata=merged_metadata,
            )
            if record is not None:
                enqueue_exchange(record, writer_settings=_log_run.writer)
        except Exception:
            return

    def _retry_with_backoff(
        backoff_base: int,
        exc_instance: Exception,
        log_prefix: str,
        user_msg: str,
    ):
        """Sleep with exponential backoff and recurse, or raise exc_instance.

        If the retry count is exhausted, raises *exc_instance*. Otherwise,
        sleeps for ``backoff_base * 2**retry_count`` seconds and recurses
        into ``_call_impl`` with an incremented retry count.
        """
        if retry_count >= MAX_RETRIES:
            raise exc_instance
        backoff = backoff_base * (2**retry_count)
        console.log(
            f"{log_prefix}, will retry in {backoff} seconds (attempt {retry_count + 1})"
        )
        user_console.print(
            f"[dim][bold]→[/bold] LLM backend:[/dim] {user_msg}, retrying in {backoff}s (attempt {retry_count + 1})"
        )
        time.sleep(backoff)
        return _call_impl(
            context=context,
            tool_defs=tool_defs,
            model_str=model_str,
            extra_args=extra_args,
            _transport=_transport,
            retry_count=retry_count + 1,
            _log_run=_log_run,
            **extra_kwargs,
        )

    raw: Any = None
    try:
        if _log_run is None:
            response = _transport.create(request)
        else:
            raw = _transport.create_raw(request)
            response = raw.parse()
    except BadRequestError as e:
        context_len_error = False
        if e.type == "exceed_context_size_error":
            context_len_error = True

        if e.message and message_indicates_context_length_reached(e.message):
            context_len_error = True

        # Check for multimodal not supported error
        if error_indicates_multimodal_not_supported(e):
            _capture_failure(e, classified_as="LLMBackendMultimodalNotSupported")
            raise LLMBackendMultimodalNotSupported(
                message=f"Model does not support multimodal content: {e.message or str(e)}"
            )

        if not context_len_error:
            _capture_failure(e, classified_as="BadRequestError")
            raise e

        b = e.body
        allowed_max = None
        current_count = None

        if b and isinstance(b, dict):
            allowed_max = b.get("n_ctx")
            current_count = b.get("n_prompt_tokens")

        _capture_failure(e, classified_as="LLMBackendContextLimitReached")
        raise LLMBackendContextLimitReached(
            allowed_max=allowed_max, current_count=current_count, message=e.message
        )

    except Exception as e:
        # Check for multimodal errors in other exception types
        if error_indicates_multimodal_not_supported(e):
            _capture_failure(e, classified_as="LLMBackendMultimodalNotSupported")
            raise LLMBackendMultimodalNotSupported(
                message=f"Model does not support multimodal content: {str(e)}"
            )
        if message_indicates_rate_limit(e):
            _capture_failure(e, classified_as="LLMBackendRateLimitExceeded")
            return _retry_with_backoff(
                backoff_base=3,
                exc_instance=LLMBackendRateLimitExceeded(retry_count=retry_count),
                log_prefix="got rate limited",
                user_msg="Rate limited",
            )
        if message_indicates_server_overloaded(e):
            _capture_failure(e, classified_as="LLMBackendServerOverloaded")
            return _retry_with_backoff(
                backoff_base=5,
                exc_instance=LLMBackendServerOverloaded(retry_count=retry_count),
                log_prefix="server overloaded",
                user_msg="Server overloaded",
            )
        if message_indicates_timeout_error(e):
            _capture_failure(e, classified_as="LLMBackendServerOverloaded")
            return _retry_with_backoff(
                backoff_base=5,
                exc_instance=LLMBackendServerOverloaded(retry_count=retry_count),
                log_prefix="request timed out",
                user_msg="Request timed out",
            )
        # something else is not right
        _capture_failure(e, classified_as="LLMBackendUnhandledException")
        raise LLMBackendUnhandledException(
            message=f"LLM Backend error: {getattr(e, 'message', None) or str(e)}"
        )

    elapsed_time = time.time() - start_time

    # Verify response.choices exists, default to empty list and len of it is > 0.
    choices = getattr(response, "choices", list())
    if len(choices) < 1:
        # Nope, no elements, likely due to choices missing from response,
        # but we handle that as missing either way. Lets do retries for this
        # now, similar to when server indicates overload.
        empty_choices_exc = LLMBackendUnhandledException(
            message=f"LLM Backend error: {getattr(response, 'error', None) or str('API did not return choices')}: attempts made {retry_count+1}"
        )
        _capture_failure(
            empty_choices_exc,
            metadata={"reason": "empty_choices"},
            classified_as="LLMBackendUnhandledException",
        )
        return _retry_with_backoff(
            backoff_base=5,
            exc_instance=empty_choices_exc,
            log_prefix="server returned no choices array",
            user_msg="Server returned no choices array",
        )

    # Unwrap response
    m = Message.from_choice(response.choices[0])

    # Extract usage data
    usage_data = None
    if hasattr(response, "usage") and response.usage:
        usage_data = {
            "prompt_tokens": getattr(response.usage, "prompt_tokens", 0),
            "completion_tokens": getattr(response.usage, "completion_tokens", 0),
            "total_tokens": getattr(response.usage, "total_tokens", 0),
        }

    log_msg = {
        "finish reason": m.finish_reason,
        "model": response.model,
        "elapsed time": f"{elapsed_time:.2f}s",
        "total tokens": f"{usage_data['total_tokens'] if usage_data else 'N/A'}",
    }
    # Pretty print similar to base.py
    total_tokens_str = str(usage_data["total_tokens"]) if usage_data else "N/A"
    user_console.print(
        f"[dim][bold]→[/bold] LLM response:[/dim] "
        f"[bold]{response.model}[/bold]"
        f"[dim] finish={m.finish_reason}, elapsed={elapsed_time:.2f}s, total_tokens={total_tokens_str}[/dim]"
    )
    console.log(log_msg)  # raw output

    _capture_success(raw, response)

    return LLMResponse(message=m, usage=usage_data)


def _reset_backend_semaphore():
    """
    Reset the global semaphore. Call between tests to ensure clean state.
    Not part of the public API.
    """
    global _semaphore, _semaphore_lock
    _semaphore = None
    _semaphore_lock = threading.Lock()
