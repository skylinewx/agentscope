# -*- coding: utf-8 -*-
"""Classify a fatal reply exception into a UI-facing :class:`ErrorInfo`.

Provider-agnostic: classification keys off HTTP status codes and exception
class names, walking the ``__cause__`` / ``__context__`` chain (AgentScope
often wraps a provider error one layer deep). No provider SDK is imported;
matching is by class name so httpx / openai / anthropic / aiohttp are all
covered whether or not they are installed."""

from typing import Iterator

from pydantic import ValidationError

from ...exception import DeveloperOrientedException
from ...types import ErrorType, ErrorInfo
from ...model._diagnostics import error_diagnostics
from ..storage._errors import is_storage_unavailable

_STATUS_MAP: dict[int, ErrorType] = {
    401: ErrorType.AUTHENTICATION,
    403: ErrorType.PERMISSION,
    429: ErrorType.RATE_LIMIT,
    400: ErrorType.INVALID_REQUEST,
    404: ErrorType.INVALID_REQUEST,
    422: ErrorType.INVALID_REQUEST,
}

# Connection/timeout failures identified by MRO class name, so we catch
# httpx.TransportError subclasses and provider connection wrappers without
# importing (and thus requiring) those packages.
_NETWORK_EXC_NAMES: frozenset[str] = frozenset(
    {
        "TransportError",  # httpx base for Connect/Read/Write/Pool errors
        "APIConnectionError",  # openai / anthropic
        "APITimeoutError",  # openai / anthropic
        "ClientConnectionError",  # aiohttp
        "ClientConnectorError",  # aiohttp
    },
)

_GENERIC_MESSAGE: dict[ErrorType, str] = {
    ErrorType.AUTHENTICATION: (
        "Authentication failed — check the model's API key / credential."
    ),
    ErrorType.PERMISSION: (
        "Request not allowed — the credential lacks permission for this "
        "model or endpoint."
    ),
    ErrorType.RATE_LIMIT: "Rate limit or quota exceeded — try again later.",
    ErrorType.INVALID_REQUEST: (
        "The request to the model was rejected as invalid."
    ),
    ErrorType.CONTEXT_LENGTH: (
        "The conversation and tool results exceed the model's context "
        "capacity. The reply has stopped."
    ),
    ErrorType.UPSTREAM: "The upstream model service returned an error.",
    ErrorType.CONNECTION: (
        "Could not reach the model service — network error or timeout."
    ),
    ErrorType.INTERNAL: "An unexpected internal error occurred.",
    ErrorType.COMPLETION_CHECK: "The task has unresolved completion requirements.",
    ErrorType.SETUP: (
        "The session could not be prepared — check the agent's model, "
        "tools and knowledge bases."
    ),
    ErrorType.UNKNOWN: "The reply failed with an unknown error.",
    ErrorType.STORAGE_UNAVAILABLE: "Session storage is temporarily unavailable. Please retry.",
    ErrorType.STORAGE_CAPACITY: "Session storage is full. The reply could not be saved; previously persisted query results remain available. Free storage before resuming, without repeating completed source queries.",
}


def _causes(e: BaseException) -> Iterator[BaseException]:
    """Yield ``e`` then everything it wraps, guarding against cycles.

    Walks the ``__cause__`` / ``__context__`` chain and, for an
    ``ExceptionGroup``, its members: async transports run inside task
    groups, so a provider's 401 arrives as a leaf of a group whose own
    message is ``"unhandled errors in a TaskGroup"``. Without descending
    into it every such failure classifies as ``UNKNOWN``.
    """
    seen: set[int] = set()

    def walk(exc: BaseException | None) -> Iterator[BaseException]:
        while exc is not None and id(exc) not in seen:
            seen.add(id(exc))
            yield exc
            if isinstance(exc, BaseExceptionGroup):
                for sub in exc.exceptions:
                    yield from walk(sub)
            exc = exc.__cause__ or exc.__context__

    yield from walk(e)


def _extract_status(e: BaseException) -> int | None:
    """Pull an HTTP status code from anywhere in the exception chain.

    Different clients expose it differently: openai/anthropic promote
    ``status_code`` onto the exception, aiohttp uses ``status``, and raw
    httpx keeps it on ``response.status_code``.
    """
    for exc in _causes(e):
        for src in (
            getattr(exc, "status_code", None),
            getattr(exc, "status", None),
            getattr(getattr(exc, "response", None), "status_code", None),
        ):
            if isinstance(src, int):
                return src
    return None


def _is_network_error(e: BaseException) -> bool:
    """Detect a connection/timeout failure anywhere in the chain, by
    builtin type or by provider class name."""
    for exc in _causes(e):
        if isinstance(exc, (TimeoutError, ConnectionError)):
            return True
        if any(c.__name__ in _NETWORK_EXC_NAMES for c in type(exc).__mro__):
            return True
    return False


def _is_invalid_api_key(e: BaseException) -> bool:
    """Recognize malformed credentials, including legacy Bearer headers."""
    for exc in _causes(e):
        if isinstance(exc, ValidationError):
            errors = exc.errors(
                include_input=False,
                include_context=False,
                include_url=False,
            )
            if any(error["type"] == "invalid_api_key" for error in errors):
                return True
        if (
            isinstance(exc, UnicodeEncodeError)
            and exc.encoding == "ascii"
            and exc.object.startswith("Bearer ")
        ):
            return True
    return False


def _is_context_length_error(e: BaseException) -> bool:
    """Recognize provider overflow without forwarding raw error content."""
    markers = (
        "maximum context length",
        "context length exceeded",
        "context window exceeded",
        "exceeds the context window",
        "prompt is too long",
        "input is too long",
    )
    for exc in _causes(e):
        bodies = [getattr(exc, "body", None)]
        response = getattr(exc, "response", None)
        if response is not None:
            try:
                bodies.append(response.json())
            except (ValueError, AttributeError, RuntimeError):
                pass
        messages = [str(exc)]
        codes = [getattr(exc, "code", None)]
        for body in bodies:
            if not isinstance(body, dict):
                continue
            detail = body.get("error", body)
            if isinstance(detail, dict):
                codes.append(detail.get("code"))
                message = detail.get("message")
                if isinstance(message, str):
                    messages.append(message)
        if "context_length_exceeded" in codes:
            return True
        if any(
            marker in message.lower()
            for message in messages
            for marker in markers
        ):
            return True
    return False


def _classify_type(e: Exception) -> ErrorType:
    """Classify exceptions without requiring any provider SDK."""
    if any(type(cause).__module__.startswith('redis.') and type(cause).__name__ == 'OutOfMemoryError'
           for cause in _causes(e)):
        return ErrorType.STORAGE_CAPACITY
    if any(is_storage_unavailable(cause) for cause in _causes(e)):
        return ErrorType.STORAGE_UNAVAILABLE
    status = _extract_status(e)
    if status is not None:
        if status in (400, 413, 422) and _is_context_length_error(e):
            return ErrorType.CONTEXT_LENGTH
        if status in _STATUS_MAP:
            return _STATUS_MAP[status]
        if status >= 500:
            return ErrorType.UPSTREAM
        return ErrorType.INVALID_REQUEST

    if _is_invalid_api_key(e):
        return ErrorType.AUTHENTICATION
    if _is_network_error(e):
        return ErrorType.CONNECTION
    if isinstance(e, DeveloperOrientedException):
        return ErrorType.INTERNAL
    return ErrorType.UNKNOWN


def _classify_setup_error(e: Exception, *, stage: str | None = None) -> ErrorInfo:
    """Classify a failure that happened before the agent replied.

    Same rules as :func:`_classify_error`, except that what it cannot
    place falls to ``SETUP`` rather than ``UNKNOWN``: at this point the
    one thing known for certain is that preparing the run failed, and
    saying so beats saying nothing.

    Args:
        e (`Exception`):
            The exception raised while setting the run up.

    Returns:
        `ErrorInfo`:
            The structured, UI-facing error description.
    """
    info = _classify_error(e)
    if (info.type is ErrorType.UNKNOWN
            or info.type is ErrorType.CONNECTION and stage in {'PREPARING', 'WORKSPACE', 'CONTEXT', 'TOOLS'}):
        return ErrorInfo(
            type=ErrorType.SETUP,
            message=_GENERIC_MESSAGE[ErrorType.SETUP],
            diagnostics={**(info.diagnostics or {}), 'setupStage': stage} if stage else info.diagnostics,
        )
    return info


def _classify_error(e: Exception) -> ErrorInfo:
    """Classify a fatal reply exception into a structured
    :class:`ErrorInfo` for the frontend.

    The ``message`` is a generic per-type string (not the raw exception
    text) so no provider-internal details or credentials leak to the UI;
    the frontend localizes off the stable ``type`` key.

    Args:
        e (`Exception`):
            The exception that terminated the reply.

    Returns:
        `ErrorInfo`:
            The structured, UI-facing error description.
    """
    error_type = _classify_type(e)
    return ErrorInfo(
        type=error_type,
        message=_GENERIC_MESSAGE[error_type],
        diagnostics=error_diagnostics(e),
    )
