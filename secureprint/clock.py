"""Deterministic clock for replayable simulations.

The production service defaults to :func:`datetime.now`; the funding replay and
its tests drive a :class:`ScriptedClock` so that hand-over times, shift
boundaries and reconnection/settlement times are fixed and the verification
script is genuinely replayable.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional


class ScriptedClock:
    """A clock whose ``now()`` is a scripted, advanceable ISO-8601 instant."""

    def __init__(self, start: str = "2026-12-04T08:00:00+00:00"):
        self._t = datetime.fromisoformat(start)

    def __call__(self) -> str:
        return self.iso()

    def iso(self) -> str:
        return self._t.isoformat(timespec="seconds")

    @property
    def dt(self) -> datetime:
        return self._t

    def set(self, value: str) -> str:
        self._t = datetime.fromisoformat(value)
        return self.iso()

    def advance(self, seconds: float) -> str:
        self._t += timedelta(seconds=seconds)
        return self.iso()

    def advance_minutes(self, minutes: float) -> str:
        return self.advance(minutes * 60)

    def replace(self, **kwargs) -> "ScriptedClock":
        """Return a new clock at the same instant (or shifted by kwargs)."""
        c = ScriptedClock(self.iso())
        if kwargs.get("minutes"):
            c.advance_minutes(kwargs["minutes"])
        if kwargs.get("seconds"):
            c.advance(kwargs["seconds"])
        return c


def parse_instant(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)
