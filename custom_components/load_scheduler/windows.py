"""Resolve a load's daily search window into concrete tz-aware datetimes.

A load runs within a recurring daily window described by two wall-clock times:
an ``earliest`` start and a ``deadline``. This module turns that into the
concrete ``(start, end)`` for the *upcoming* window, given ``now``.

Pure and **DST-safe**: windows are built by combining a calendar *date* with a
wall-clock *time* in ``now``'s timezone (``datetime.combine(date, time, tz)``),
and day rollovers add to the **date**, never ``timedelta(hours=24)`` to a
datetime. So on a 23h/25h DST day a "21:00 → 07:00" window correctly spans 9h
or 11h of real time, which is exactly the case the old Jinja templates got
wrong.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, tzinfo


def occurrences(day: date, at: time, tz: tzinfo) -> list[datetime]:
    """Real local instants in UTC order. Skipped times advance to the first valid minute."""
    wall = datetime.combine(day, at, tzinfo=None)
    while True:
        valid = []
        for fold in (0, 1):
            candidate = wall.replace(tzinfo=tz, fold=fold)
            restored = candidate.astimezone(UTC).astimezone(tz)
            if restored.replace(tzinfo=None) == wall and restored.fold == fold:
                valid.append(restored)
        if valid:
            return valid
        wall = wall.replace(second=0, microsecond=0) + timedelta(minutes=1)


def resolve_window(
    now: datetime,
    earliest: time | None,
    deadline: time | None,
    *,
    clamp_to_now: bool = True,
) -> tuple[datetime, datetime]:
    """Return ``(start, end)`` for the window ending at the next ``deadline``.

    * ``earliest`` / ``deadline`` are wall-clock ``datetime.time`` in ``now``'s
      timezone. ``earliest=None`` means "from now"; ``deadline=None`` means a
      rolling 24h horizon.
    * Daytime window (``deadline > earliest``) resolves within one calendar day;
      an overnight window (``deadline <= earliest``) puts ``earliest`` on the
      evening *before* the deadline day.
    * The deadline chosen is the next future occurrence of ``deadline``.
    * With ``clamp_to_now`` (default) the start is pulled forward to ``now`` so
      the engine never considers slots in the past.

    ``now`` must be timezone-aware.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    tz = now.tzinfo

    now_utc = now.astimezone(UTC)
    end = (
        next_time(now, deadline)
        if deadline is not None
        else (now_utc + timedelta(hours=24)).astimezone(tz)
    )
    if earliest is None:
        start = now
    else:
        day = end.date() if deadline else now.date()
        if deadline is not None and deadline <= earliest:
            day -= timedelta(days=1)
        options = occurrences(day, earliest, tz)
        # When both edges repeat, use the matching occurrence for this window.
        start = options[-1] if end.fold and deadline is not None else options[0]

    if clamp_to_now and start.astimezone(UTC) < now_utc:
        start = now
    return start, end


def next_time(now: datetime, at: time) -> datetime:
    """Next future occurrence, including the second fold of a repeated hour."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now_utc = now.astimezone(UTC)
    day = now.date()
    while True:
        for instant in occurrences(day, at, now.tzinfo):
            if instant.astimezone(UTC) > now_utc:
                return instant
        day += timedelta(days=1)
