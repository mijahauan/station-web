"""Read sigmond's snapshots: ``<snapshot_dir>/<name>.json``, and ask for
fresh ones while someone is looking.

sigmond, as root, runs each read-only ``smd`` command and writes its output,
in an envelope, to these files (see sigmond's ``lib/sigmond/snapshot.py``).
station-web computes no station fact of its own.  A missing, unparseable or
malformed file answers ``available: false`` with the reason, never an empty
pass.

sigmond writes the ``STATIC_NAMES`` at boot, after each install or update,
and every 6 h; they read ``stale`` after ``STATIC_STALE_S``.  It writes the
``DEMAND_NAMES`` only when asked: request_refresh() drops a ``page`` request
while someone views a page and those snapshots are over ``REFRESH_AFTER_S``
old.  They read ``stale`` after ``STALE_S``.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
import os
from typing import Any, Dict, Iterable, Optional, Tuple

from station_web.config import Settings

#: A station-state snapshot older than this counts as stale.
STALE_S = 900.0
#: A static snapshot older than this counts as stale (sigmond writes them
#: every 6 h at the latest).
STATIC_STALE_S = 86400.0
#: A page view asks for fresh station-state snapshots once they are older
#: than this.  The status pages reload every 60 s, so an open page asks
#: about every second reload.
REFRESH_AFTER_S = 90.0
#: The request file a page view drops (sigmond's PAGE_REQUEST).
PAGE_REQUEST = "page"
#: Bytes read of one snapshot file, at most.
#: A ran_at further ahead of the clock than this reads as stale.
FUTURE_SKEW_S = 60.0
MAX_BYTES = 4 * 1024 * 1024

#: Name -> command, matching sigmond's ``SNAPSHOT_COMMANDS``.  Used when the
#: file is absent, so the page can still say what it waits for.
COMMANDS: Dict[str, str] = {
    "check": "smd check --json",
    "components": "smd component list --json --no-fetch",
    "catalog": "smd component list --catalog --json",
    "instances": "smd admin instance list --json",
    "validate": "smd admin validate --json",
    "viewers": "smd admin viewers --json",
    "manifest": "smd admin manifest status --json",
    "heartbeat": "smd admin heartbeat show --json",
    "docs": "smd admin docs index --json",
    "cli-reference": "smd admin cli-reference show --json",
    "storage": "smd storage status --json",
}
NAMES = tuple(COMMANDS)
#: Snapshots that change only with the install (sigmond's STATIC_NAMES).
STATIC_NAMES = ("catalog", "docs", "cli-reference")
#: Snapshots of the station as it runs, written when a page asks.
DEMAND_NAMES = tuple(n for n in NAMES if n not in STATIC_NAMES)


def _absent(name: str, why: str) -> Dict[str, Any]:
    return {"available": False, "name": name, "command": COMMANDS.get(name),
            "ran_at": None, "age_s": None, "stale": False, "exit": None,
            "data": None, "error": why}


def _parse_ts(text: Any) -> Optional[float]:
    if not isinstance(text, str):
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def staleness(ran: float, now: Optional[float] = None,
              limit: float = STALE_S) -> Tuple[float, bool]:
    """``(age_s, stale)`` for a snapshot that ran at epoch ``ran``."""
    raw_age = (time.time() if now is None else now) - ran
    # A ran_at well ahead of the clock cannot be trusted to be fresh.
    return max(0.0, raw_age), raw_age > limit or raw_age < -FUTURE_SKEW_S


def stale_limit(name: str) -> float:
    return STATIC_STALE_S if name in STATIC_NAMES else STALE_S


def read_snapshot(name: str, settings: Settings,
                  now: Optional[float] = None) -> Dict[str, Any]:
    if name not in COMMANDS:
        raise KeyError(name)
    path = settings.snapshot_dir / f"{name}.json"
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return _absent(name, "snapshot not written yet")
    except OSError as e:
        return _absent(name, f"snapshot unreadable ({e.__class__.__name__})")
    if len(raw) > MAX_BYTES:
        return _absent(name, "snapshot too large to read")
    try:
        env = json.loads(raw)
    except ValueError:
        return _absent(name, "snapshot is not valid JSON")
    if not isinstance(env, dict):
        return _absent(name, "snapshot is not an envelope")
    ran = _parse_ts(env.get("ran_at"))
    if ran is None:
        return _absent(name, "snapshot has no usable ran_at")
    age, stale = staleness(ran, now, stale_limit(name))
    return {"available": True, "name": name,
            "command": env.get("command") or COMMANDS[name],
            "ran_at": env.get("ran_at"), "age_s": age, "stale": stale,
            "exit": env.get("exit"), "data": env.get("data"),
            "error": env.get("error")}


def request_refresh(settings: Settings, envs: Iterable[Dict[str, Any]]) -> bool:
    """Ask sigmond for fresh station-state snapshots when any of `envs`
    (read_snapshot results) is a DEMAND_NAMES one that is missing or older
    than REFRESH_AFTER_S.  Returns whether a request now waits.

    One fixed file name, created with O_EXCL: any number of viewers leave
    one request, and sigmond answers at most once per 30 s.  A request
    directory that is missing or unwritable costs the refresh, never the
    page.
    """
    due = any(e.get("name") in DEMAND_NAMES
              and (not e.get("available")
                   or (e.get("age_s") or 0.0) > REFRESH_AFTER_S)
              for e in envs)
    if not due:
        return False
    path = settings.snapshot_request_dir / PAGE_REQUEST
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660)
        os.close(fd)
    except FileExistsError:
        return True
    except OSError:
        return False
    return True
