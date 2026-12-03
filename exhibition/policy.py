"""Shared policy for the primary-release eligibility lease.

The desk grants the venue a lease that expires on a monotonic tick clock.
While the two sides are in contact the venue asks the desk for a fresh lease
on every visitor decision, so the primary release stays readable for as long
as the exhibition is enabled.  After the desk accepts a withdrawal it stops
granting leases; from then on the venue can only serve the primary release
until the last granted deadline, and only while ``tick < deadline``.
"""

import re
import time
from pathlib import Path

DEFAULT_PRIMARY_TTL = 30
PUBLIC_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]+$')


def is_public_id(value: object) -> bool:
    return isinstance(value, str) and bool(PUBLIC_ID_PATTERN.fullmatch(value))


def read_tick(path, *, default: int = 0) -> int:
    """Read the shared monotonic tick.

    The fixture writes the clock file atomically, so a plain read is enough.
    A missing file or an unreadable value is treated as tick zero; the
    fixture itself refuses to move the clock backwards.
    """

    if path is None:
        return int(time.time())
    try:
        text = Path(path).read_text(encoding='ascii').strip()
    except FileNotFoundError:
        return default
    except OSError:
        return default
    try:
        value = int(text)
    except ValueError:
        return default
    return value if value >= 0 else default


def lease_deadline(tick: int, ttl: int = DEFAULT_PRIMARY_TTL) -> int:
    return tick + ttl
