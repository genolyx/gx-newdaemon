"""Log outbound API headers and bodies when the daemon is started with verbose."""

import json
import logging
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit, urlunsplit

from .config import settings

logger = logging.getLogger(__name__)

_TEXT_MARKERS = ("json", "text/", "xml", "x-www-form-urlencoded")
_MAX_CHARS = 32000
_SENSITIVE_HEADERS = {
    "authorization",
    "cookie",
    "proxy-authorization",
    "set-cookie",
    "x-api-key",
}
_SENSITIVE_BODY_KEYS = {
    "access_token",
    "accesstoken",
    "api_access_key",
    "apikey",
    "authorization",
    "password",
    "refresh_token",
    "refreshtoken",
    "secret",
    "token",
}


def api_trace_enabled() -> bool:
    return bool(settings.verbose or settings.debug_http)


def trace_received_request(
    method: str,
    url: str,
    headers: Optional[Mapping[str, str]],
    request_body: Any,
    *,
    direction: str,
) -> None:
    """Log an inbound request before the handler runs, so it appears before nested calls."""
    if not api_trace_enabled():
        return
    logger.info(
        "\n[%s]\n\nAPI %s %s\nrequest headers:\n%s\nrequest body:\n%s",
        direction,
        method.upper(),
        _redact_url(url),
        _format_headers(headers),
        _format_body(request_body),
    )


def trace_sent_response(response, *, direction: str) -> None:
    """Log the inbound response after nested platform calls have been logged."""
    if not api_trace_enabled():
        return
    logger.info(
        "\n[%s]\n\nresponse %s\nresponse headers:\n%s\nresponse body:\n%s",
        direction,
        getattr(response, "status_code", "-"),
        _format_headers(getattr(response, "headers", None)),
        _format_response_body(response),
    )


def trace_api_exchange(
    method: str,
    url: str,
    headers: Optional[Mapping[str, str]],
    request_body: Any,
    response,
    *,
    direction: str,
) -> None:
    if not api_trace_enabled():
        return
    logger.info(
        "\n[%s]\n\nAPI %s %s\nrequest headers:\n%s\nrequest body:\n%s\nresponse %s\nresponse headers:\n%s\nresponse body:\n%s",
        direction,
        method.upper(),
        _redact_url(url),
        _format_headers(headers),
        _format_body(request_body),
        getattr(response, "status_code", "-"),
        _format_headers(getattr(response, "headers", None)),
        _format_response_body(response),
    )


def _format_headers(headers: Optional[Mapping[str, str]]) -> str:
    if not headers:
        return "  (none)"
    return "\n".join(
        f"  {key}: {'[REDACTED]' if key.lower() in _SENSITIVE_HEADERS else value}"
        for key, value in headers.items()
    )


def _format_body(body: Any) -> str:
    if body is None or body == "":
        return "  (empty)"
    if isinstance(body, (bytes, bytearray)):
        try:
            decoded = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            decoded = ""
        parsed = _parse_json(decoded)
        if parsed is not None:
            return _indent(
                _clip(
                    json.dumps(
                        _redact_json(parsed),
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
            )
        return _indent(_format_bytes(body))
    parsed = _parse_json(body)
    if parsed is not None:
        return _indent(
            _clip(
                json.dumps(
                    _redact_json(parsed),
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
        )
    if isinstance(body, str):
        return _indent(_clip(body))
    return _indent(_clip(str(body)))


def _format_response_body(response) -> str:
    headers = getattr(response, "headers", {}) or {}
    content_type = str(headers.get("content-type", ""))
    if not any(marker in content_type.lower() for marker in _TEXT_MARKERS):
        size = headers.get("content-length")
        if size is None:
            content = getattr(response, "content", b"") or b""
            size = len(content)
        return f"  <{size} bytes {content_type or 'unknown'}>"
    text = getattr(response, "text", "") or ""
    return _format_body(text)


def _parse_json(body: Any):
    if isinstance(body, (dict, list)):
        return body
    if isinstance(body, str):
        text = body.strip()
        if text[:1] in "{[":
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return None
    return None


def _redact_json(value: Any) -> Any:
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            normalized = str(key).replace("-", "").lower()
            if normalized in _SENSITIVE_BODY_KEYS:
                redacted[key] = "[REDACTED]"
            else:
                redacted[key] = _redact_json(item)
        return redacted
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    if isinstance(value, str) and "://" in value:
        return _redact_url(value)
    return value


def _redact_url(url: str) -> str:
    try:
        parts = urlsplit(str(url))
    except (TypeError, ValueError):
        return str(url)
    if not parts.query:
        return str(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "[REDACTED]", parts.fragment))


def _indent(text: str) -> str:
    if not text:
        return "  (empty)"
    return "\n".join(f"  {line}" for line in text.splitlines())


def _format_bytes(body: bytes) -> str:
    sample = body[:200]
    if b"\x00" in sample or any(byte < 9 for byte in sample):
        return f"<{len(body)} bytes>"
    return _clip(body.decode("utf-8", errors="replace"))


def _clip(text: str) -> str:
    if len(text) <= _MAX_CHARS:
        return text
    return text[:_MAX_CHARS] + f"... <{len(text)} chars>"
