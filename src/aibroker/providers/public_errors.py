"""What a client may see about a failed provider call.

An exception from a provider transport can quote the upstream URL, a key fragment,
account or project ids and parts of the request. A client gets the facts it can act
on (`public_error`); where the provider's reason is the only way to fix a request,
the reason is kept with the private parts cut out (`public_detail`). The full text
stays in the server log.
"""
from __future__ import annotations

import re

from aibroker.providers.context_limits import is_too_large_error
from aibroker.providers.provider_errors import (
    classify_provider_error,
    http_status_of,
    is_model_unavailable,
    is_request_rejected,
    is_timeout,
    rejection_message,
)
from aibroker.telemetry.request_context import current_request_id

_DETAIL_LIMIT = 300

# Key-shaped substrings a provider may echo back in an error body. Also applied to
# what is persisted for the dashboard (services/attempt).
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),          # openai/anthropic/deepseek-style
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"),         # google
    re.compile(r"\bgsk_[A-Za-z0-9]{16,}"),             # groq
    re.compile(r"\bcsk-[A-Za-z0-9]{16,}"),             # cerebras
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"(?i)(api[_-]?key|token|key)=[^&\s\"']{8,}"),
)

# Wider net for text that leaves the broker: (pattern, replacement), in order.
_PRIVATE_PATTERNS = (
    (re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s\"'<>]+[^\s\"'<>.,;:)\]}]"), "[url]"),
    (re.compile(r"\b[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+"), "[redacted]"),
    (re.compile(r"(?i)\b(?:[a-z0-9\-]+\.)+(?:com|ai|io|net|org|dev|cloud)\b(?:/[^\s\"']*)?"),
     "[url]"),
    (re.compile(r"\b(?:sk|pk|rk|nvapi|hf)[-_][A-Za-z0-9_\-*.]{4,}"), "[redacted]"),
    (re.compile(r"\b(?:org|proj|acct|user|key|req)[-_](?=[A-Za-z_\-]*\d)[A-Za-z0-9_\-]{6,}"),
     "[redacted]"),
    (re.compile(r"(?i)\b((?:projects?|accounts?|organi[sz]ations?)(?:[_ ](?:id|number))?"
                r"[\s/:=]+)(?=[a-z\-_]*\d)[a-z0-9\-_]{5,}"), r"\1[redacted]"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "[redacted]"),
    (re.compile(r"\b(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{20,}\b"), "[redacted]"),
    (re.compile(r"\b\d{10,}\b"), "[redacted]"),
)

# "gemini-image HTTP 400: " — the head of a raw transport's message.
_TRANSPORT_HEAD = re.compile(r"^[\w\-]+ HTTP \d{3}: ")


def scrub_secrets(text: str) -> str:
    """Replace anything that looks like a credential with a fixed marker."""
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[redacted]", text)
    return text


def public_detail(exc: Exception) -> str:
    """The provider's own reason with URLs, keys and account ids cut out."""
    text = rejection_message(exc, limit=4_000)    # cut after scrubbing, never inside a secret
    for pat, mark in _PRIVATE_PATTERNS:
        text = pat.sub(mark, text)
    return scrub_secrets(text)[:_DETAIL_LIMIT]


def public_rejection(exc: Exception) -> str:
    """`public_detail`, keeping the transport's "<name> HTTP <status>: " head."""
    head = _TRANSPORT_HEAD.match(str(exc))
    body = public_detail(exc)
    if head is None or body.startswith(head.group(0)):
        return body
    return head.group(0) + body


def _category(exc: Exception, provider: str | None) -> tuple[str, bool]:
    """(what happened, can the same request succeed later)."""
    if is_timeout(exc):
        return "timeout", True
    if is_too_large_error(exc):
        return "request_too_large", False
    kind = classify_provider_error(exc, provider)
    if kind == "rate_limit":
        return "rate_limited", True
    if kind == "auth":
        return "provider_auth_error", True      # a broker key, not the caller's
    if is_model_unavailable(exc):
        return "model_unavailable", False
    if is_request_rejected(exc, provider):
        return "request_rejected", False
    return "provider_error", True


def public_error(exc: Exception, provider: str) -> str:
    """A failed call for a client: provider, class, status, retryable, request id. An error
    the broker wrote itself (`public_message`) is already safe and says what to fix."""
    if getattr(exc, "public_message", False):
        return str(exc)
    category, retryable = _category(exc, provider or None)
    status = http_status_of(exc)
    request_id = current_request_id()
    return (f"provider {provider}: " if provider else "provider: ") + category \
        + (f" (HTTP {status})" if status else "") \
        + (", retryable" if retryable else ", not retryable") \
        + (f", request_id={request_id}" if request_id else "")
