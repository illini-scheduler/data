"""One way to retry a request that may work a moment later (#37).

The Course Explorer crawler (course_explorer.py) isn't a caller: its waits are shared by every request in flight and
stop at the read window, so they stay with it."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

MAX_WAIT = 120.0  # seconds: a longer Retry-After would hang the nightly run


def retryable(status: int) -> bool:
    """202 is Course Explorer still building a page (D10.3), 429 too many requests, 5xx the server failing."""
    return status in (202, 429) or status >= 500


def with_retries(send: Callable[[], Any], *, tries: int = 4, wait: float = 2.0,
                 sleep: Callable[[float], None] = time.sleep) -> Any:
    """`send()` until it answers with a status that isn't worth retrying, at most `tries` times.

    The pause doubles from `wait` seconds, or is the answer's Retry-After when that is longer. The last try's answer is
    returned whatever its status, and its connection error is raised, so callers keep their own handling."""
    for attempt in range(tries - 1):
        pause = wait * 2**attempt
        try:
            r = send()
        except httpx.TransportError:
            pass
        else:
            if not retryable(r.status_code):
                return r
            after = r.headers.get("Retry-After", "")
            if after.isdigit():
                pause = max(pause, float(after))
        sleep(min(pause, MAX_WAIT))
    return send()
