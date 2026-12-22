"""Time helpers."""
from __future__ import annotations

from datetime import datetime, timezone


def as_utc(when: datetime) -> datetime:
    """SQLite drops the timezone; stored times are always UTC."""
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def utc_iso(when: datetime | None) -> str | None:
    """For the dashboard: browsers read a time without a zone as local time."""
    return as_utc(when).isoformat() if when else None
