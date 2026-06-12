"""Structured logging + in-process metrics (design doc §8; T14 hardening).

Logs are key=value structured lines; **diff content is never logged** (governance
§7) — only metadata (ids, byte counts, finding counts). Metrics are simple
in-process counters: in Drop 1 each service holds its own (exposed at /metrics on
the HTTP services, logged by the worker loops); cross-process aggregation arrives
with Drop 2/3 behind the same names.
"""
import logging
import os
import threading
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar

# Every log line carries the trace key (mr_id + short sha) of the MR currently
# being processed, so one MR is greppable across every module of a service.
_LOG_FORMAT = ("%(asctime)s level=%(levelname)s logger=%(name)s "
               "mr=%(mr)s sha=%(sha)s %(message)s")

_mr: ContextVar[str] = ContextVar("crp_mr", default="-")
_sha: ContextVar[str] = ContextVar("crp_sha", default="-")


class _TraceFilter(logging.Filter):
    """Injects the bound trace context onto every record (so the formatter's
    mr=/sha= fields are always present, even for logs from core modules that
    know nothing about MRs)."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.mr = _mr.get()
        record.sha = _sha.get()
        return True


_TRACE_FILTER = _TraceFilter()


@contextmanager
def trace(mr_id: str | None = None, commit_hash: str | None = None):
    """Bind mr_id/commit_hash for the duration of the block — every log emitted
    on this thread/task inherits them. Reset on exit (nesting-safe)."""
    mt = _mr.set(mr_id or "-")
    st = _sha.set((commit_hash or "-")[:8])
    try:
        yield
    finally:
        _mr.reset(mt)
        _sha.reset(st)


def setup_logging(level: str | None = None) -> None:
    """Configure root logging once and attach the trace filter to every root
    handler. Idempotent. Level from arg, else CRP_LOG_LEVEL, else INFO."""
    logging.basicConfig(
        level=level or os.environ.get("CRP_LOG_LEVEL", "INFO"),
        format=_LOG_FORMAT)
    for handler in logging.getLogger().handlers:
        if _TRACE_FILTER not in handler.filters:
            handler.addFilter(_TRACE_FILTER)


# ---- metrics ------------------------------------------------------------
_lock = threading.Lock()
_counters: dict[str, float] = defaultdict(float)


def incr(name: str, n: float = 1) -> None:
    with _lock:
        _counters[name] += n


def counters() -> dict[str, float]:
    with _lock:
        return dict(_counters)


def reset() -> None:
    """Test hook."""
    with _lock:
        _counters.clear()


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else repr(v)


def render_prometheus() -> str:
    """Counters in Prometheus text exposition format (`crp_<name> <value>`)."""
    body = "".join(f"crp_{k} {_fmt(v)}\n" for k, v in sorted(counters().items()))
    return body or "# no counters\n"
