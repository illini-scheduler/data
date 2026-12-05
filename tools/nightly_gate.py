"""Should this nightly run read the sources? The first job of nightly.yml calls this and prints `go=true` or `go=false`.

    python -m tools.nightly_gate EVENT     # EVENT: github.event_name; prints go=... for $GITHUB_OUTPUT

GitHub starts scheduled workflows late, sometimes by hours: the 09:00 UTC nightly started at 17:49 UTC on 2026-12-05,
past Course Explorer's 3am to 7am Central window, so both terms came from Wade's mirror (#10). So nightly.yml is
scheduled once an hour across the window, and a scheduled run reads only when

- at least `MIN_LEFT` of the window is left (the ~9,330 requests take about 40 minutes at 4 a second), and
- `site-data` wasn't already built today (Central) with the next term from the API.

Otherwise it stops without publishing, and the site keeps the data it has. A run started by hand always reads.
"""
from __future__ import annotations

import sys
from datetime import UTC, datetime
from typing import Any

from pipeline.course_explorer import CENTRAL, window_seconds_left
from tools.check_export import API, current_meta, term_source

MIN_LEFT = 90 * 60  # seconds


def decide(event: str, now: datetime, served: dict[str, Any] | None) -> tuple[bool, str]:
    """(read?, why) for a run started by `event` at `now`, with `served` the meta.json the site has."""
    if event != "schedule":
        return True, f"started by {event}"
    left = window_seconds_left(now)
    if left < MIN_LEFT:
        here = now.astimezone(CENTRAL).strftime("%H:%M")
        return False, (f"{here} Central, with {left / 60:.0f} minutes of Course Explorer's 3am to 7am window left "
                       f"(a run needs {MIN_LEFT // 60})")
    if served:
        try:
            built = datetime.fromisoformat(str(served.get("built_at"))).astimezone(CENTRAL).date()
        except ValueError:
            built = None
        nxt = str(served.get("next_term") or "")
        if built == now.astimezone(CENTRAL).date() and nxt and term_source(served, nxt) == API:
            return False, f"site-data was already built today with {nxt} from {API}"
    return True, f"{left / 60:.0f} minutes of the window left"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    event = args[0] if args else "workflow_dispatch"
    go, why = decide(event, datetime.now(UTC), current_meta() if event == "schedule" else None)
    print(f"::notice::{'Reading the sources' if go else 'Not reading the sources'}: {why}", file=sys.stderr)
    print(f"go={'true' if go else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
