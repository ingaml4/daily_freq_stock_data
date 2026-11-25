"""Low-cost stage observations in the existing log; no database or background sampler."""

import json
import logging
import sys
import time
from functools import wraps
from pathlib import Path

log = logging.getLogger("emscan")


def snapshot():
    result = {}
    try:
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        result["process_peak_rss_bytes"] = int(peak if sys.platform == "darwin" else peak * 1024)
    except (ImportError, OSError):
        pass
    try:
        for line in Path("/proc/self/io").read_text().splitlines():
            key, value = line.split(":", 1)
            if key in ("read_bytes", "write_bytes", "rchar", "wchar"):
                result[key] = int(value)
    except (OSError, ValueError):
        pass
    return result


def measured(stage):
    """Log both boundaries, including failure; a missing end identifies interrupted work."""
    def decorate(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            before, started = snapshot(), time.monotonic()
            log.info("stage_metrics %s", json.dumps({"stage": stage, "event": "start", **before}))
            outcome = "error"
            try:
                result = fn(*args, **kwargs)
                outcome = "ok"
                return result
            finally:
                after = snapshot()
                delta = {key: after[key] - before[key] for key in
                         ("read_bytes", "write_bytes", "rchar", "wchar")
                         if key in after and key in before}
                log.info("stage_metrics %s", json.dumps({
                    "stage": stage, "event": "end", "outcome": outcome,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    **after, "io_delta": delta,
                }))
        return run
    return decorate
