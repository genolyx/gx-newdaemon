"""
Logging Configuration

기존 nipt-daemon의 logging_config.py를 일반화합니다.
"""

import collections
import logging
import threading
import time
from datetime import datetime
from colorlog import ColoredFormatter
from fastapi import Request

from .config import settings
from .datetime_kst import KST
from .http_trace import api_trace_enabled, trace_received_request, trace_sent_response

log = logging.getLogger(__name__)

# ─── In-memory ring buffer ────────────────────────────────────────────────────
_LOG_BUFFER_MAX = 500   # keep last N lines
_log_buffer: collections.deque = collections.deque(maxlen=_LOG_BUFFER_MAX)
_log_buffer_lock = threading.Lock()


class _MemoryLogHandler(logging.Handler):
    """Appends plain-text log lines to the in-memory ring buffer."""

    PLAIN_FMT = logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s ─ %(message)s",
        datefmt="%H:%M:%S",
    )
    PLAIN_FMT.converter = lambda s: datetime.fromtimestamp(s, tz=KST).timetuple()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.PLAIN_FMT.format(record)
            with _log_buffer_lock:
                _log_buffer.append(line)
        except Exception:
            pass


def get_log_lines(last_n: int | None = None, since_seq: int | None = None):
    """Return (lines, next_seq).

    *since_seq*: if given, only return entries appended after that sequence
    number (monotonic counter of total lines ever appended — approximated by
    buffer length + offset stored alongside).
    """
    with _log_buffer_lock:
        lines = list(_log_buffer)
    if last_n and last_n > 0:
        lines = lines[-last_n:]
    return lines



def _kst_log_converter(seconds: float):
    return datetime.fromtimestamp(seconds, tz=KST).timetuple()


def setup_logging():
    """로깅 설정 초기화"""
    logging_level = getattr(logging, settings.log_level.upper(), logging.INFO)

    formatter = ColoredFormatter(
        "%(log_color)s%(asctime)s %(levelname)s %(filename)s:%(lineno)d ─ %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        reset=True,
        log_colors={
            "DEBUG": "cyan",
            "INFO": "white",
            "WARNING": "yellow",
            "ERROR": "red",
            "CRITICAL": "red",
        },
        secondary_log_colors={},
        style="%",
    )
    formatter.converter = _kst_log_converter

    logging.basicConfig(
        level=logging_level,
        format="%(asctime)s %(levelname)s %(name)s [%(filename)s:%(lineno)d] %(message)s"
    )

    handler = logging.StreamHandler()
    handler.setLevel(logging_level)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging_level)
    root_logger.handlers = [handler]

    # In-memory buffer handler (for /daemon-log API)
    mem_handler = _MemoryLogHandler()
    mem_handler.setLevel(logging.DEBUG)
    root_logger.addHandler(mem_handler)

    # httpx 로그 레벨 설정
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if settings.verbose or settings.debug_http:
        log.info("API verbose logging enabled (outbound request and response headers and bodies)")


def setup_middleware(app):
    """HTTP 요청 로깅 미들웨어 (한 줄 요약)"""

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        skip_logging_paths = [
            "/health",
            "/queue/summary",
            "/queue/status",
            "/favicon.ico"
        ]

        skip_user_agents = [
            "Hello World", "curl", "wget", "bot", "crawler", "spider", "scanner"
        ]

        should_skip_path = any(request.url.path == path for path in skip_logging_paths)
        user_agent = request.headers.get("user-agent", "").lower()
        should_skip_ua = any(pattern.lower() in user_agent for pattern in skip_user_agents)
        is_external_root = (
            request.url.path == "/" and
            request.client.host not in ["127.0.0.1", "localhost", "::1"]
        )

        should_skip = should_skip_path or should_skip_ua or is_external_root
        trace_inbound = api_trace_enabled() and not should_skip_path
        # Read before call_next so Starlette caches the body and replays it downstream.
        # Reading after the handler runs raises "Stream consumed".
        request_body = await request.body() if trace_inbound else b""
        if trace_inbound:
            trace_received_request(
                request.method,
                str(request.url),
                request.headers,
                request_body,
                direction="Portal ---------> Daemon",
            )

        start_time = time.time()
        response = await call_next(request)
        process_time = time.time() - start_time

        if trace_inbound:
            response_body = await _read_response_body(response)
            trace_sent_response(
                _LoggedResponse(response.status_code, response.headers, response_body),
                direction="Portal ---------> Daemon",
            )

        if not should_skip:
            path_qs = request.url.path
            if request.url.query:
                # Query parameters may contain api_key or signed URL data.
                path_qs = f"{path_qs}?[REDACTED]"
            peer = (
                f"{request.client.host}:{request.client.port}"
                if request.client else "-"
            )
            log.info(
                "%s %s -> %s %.3fs %s",
                request.method,
                path_qs,
                response.status_code,
                process_time,
                peer,
            )
        else:
            log.debug(
                "skip access log: %s %s from %s",
                request.method,
                request.url.path,
                request.client.host if request.client else "-",
            )

        return response


class _LoggedResponse:
    def __init__(self, status_code: int, headers, content: bytes):
        self.status_code = status_code
        self.headers = headers
        self.content = content
        self.text = content.decode("utf-8", errors="replace")


async def _read_response_body(response) -> bytes:
    """Read the response once, then put the same bytes back for the client."""
    chunks = [chunk async for chunk in response.body_iterator]
    body = b"".join(chunks)

    async def replay():
        yield body

    response.body_iterator = replay()
    return body
