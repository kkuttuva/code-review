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

_LOG_FORMAT = ("%(asctime)s level=%(levelname)s logger=%(name)s %(message)s")


def setup_logging(level: str | None = None) -> None:
    """Configure root logging once. Idempotent (basicConfig no-ops if already
    configured). Level from arg, else CRP_LOG_LEVEL, else INFO."""
    logging.basicConfig(
        level=level or os.environ.get("CRP_LOG_LEVEL", "INFO"),
        format=_LOG_FORMAT)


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
