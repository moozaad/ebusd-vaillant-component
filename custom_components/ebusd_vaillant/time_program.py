"""Read-only weekly timers, based on the message layouts in citoki's PR #18."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, time, timedelta, tzinfo
from functools import lru_cache
from typing import Any, NotRequired, TypedDict

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class Slot(TypedDict):
    start: str
    end: str
    temperature: NotRequired[float]


type Schedule = dict[str, list[Slot] | None]


def _value(payload: Any, name: str, index: int) -> Any:
    """Handle named and indexed ebusd JSON fields without relying on key order."""
    if isinstance(payload, dict):
        value = payload.get(name, payload.get(str(index)))
    elif isinstance(payload, list) and index < len(payload):
        value = payload[index]
    else:
        return None
    return value.get("value") if isinstance(value, dict) else value


def _slot(payload: Any, heating: bool) -> Slot | None:
    start = _value(payload, "htm", 0)
    end = _value(payload, "htm_1", 1)
    for value in (start, end):
        if not isinstance(value, str) or not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d|24:00", value
        ):
            return None
    if start >= end:
        return None
    slot: Slot = {"start": start, "end": end}
    if heating:
        try:
            temp = float(_value(payload, "slottemp", 2))
        except TypeError, ValueError:
            return None
        if not math.isfinite(temp):
            return None
        slot["temperature"] = temp
    return slot


def _count(counts: Any, index: int) -> int | None:
    value = _value(counts, f"slotcount_{index}" if index else "slotcount", index)
    return int(value) if str(value) in {"0", "1", "2", "3"} else None


def discard_removed_slots(messages: dict[str, Any], timer: str, counts: Any) -> None:
    """Prevent a later count increase from reviving a removed period."""
    prefix = timer.rsplit("_", 1)[0]
    if not re.fullmatch(r"(?:Z[0-9]+|Hwc)Timer", prefix):
        return
    for i, day in enumerate(DAYS):
        count = _count(counts, i)
        if count is not None:
            for index in range(count, 3):
                messages.pop(f"{prefix}_{day}{index}", None)


def weekly_schedule(messages: dict[str, Any], timer: str) -> Schedule:
    """Require all advertised slots. A missing day differs from a known empty day."""
    prefix = timer.rsplit("_", 1)[0]
    counts = messages.get(timer)
    schedule: Schedule = {}
    for i, day in enumerate(DAYS):
        schedule[day.lower()] = None
        count = _count(counts, i)
        if count is None:
            continue
        slots = []
        for index in range(count):
            slot = _slot(messages.get(f"{prefix}_{day}{index}"), prefix.startswith("Z"))
            if slot is None or (slots and slots[-1]["end"] > slot["start"]):
                break
            slots.append(slot)
        else:
            schedule[day.lower()] = slots
    return schedule


@lru_cache(maxsize=64)
def _boundaries(
    day: date, zone: tzinfo | None, windows: tuple[tuple[int, int], ...]
) -> tuple[datetime, ...]:
    """Return real changes in chronological order, including repeated local times."""
    midnight = datetime.combine(day, time.min, tzinfo=zone)
    tomorrow = midnight + timedelta(days=1)
    if midnight.utcoffset() == tomorrow.utcoffset():
        return tuple(midnight + timedelta(minutes=m) for window in windows for m in window)

    # Only clock-change days need a walk through real minutes. A skipped
    # window has no boundary. A repeated hour can enter the same window twice.
    changes = []
    previous = None
    for stamp in range(int(midnight.timestamp()), int(tomorrow.timestamp()), 60):
        local = datetime.fromtimestamp(stamp, midnight.tzinfo)
        minute = local.hour * 60 + local.minute
        current = next((w for w in windows if w[0] <= minute < w[1]), None)
        if current != previous:
            changes.append(local)
            previous = current
    if previous is not None:
        changes.append(tomorrow)
    return tuple(changes)


def _minute(value: str) -> int:
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


def evaluate(schedule: Schedule, now: datetime) -> tuple[str | None, Slot | None, str | None]:
    """Use HA local wall time. Never predict across a missing day."""
    today = schedule[DAYS[now.weekday()].lower()]
    if today is None:
        return None, None, None
    clock = now.strftime("%H:%M")
    current = next((slot for slot in today if slot["start"] <= clock < slot["end"]), None)
    state = "active" if current else "inactive"
    stamp = now.timestamp()
    for offset in range(8):
        day = now.date() + timedelta(days=offset)
        slots = schedule[DAYS[day.weekday()].lower()]
        if slots is None:
            break
        if not slots:
            continue
        windows = tuple((_minute(slot["start"]), _minute(slot["end"])) for slot in slots)
        for change in _boundaries(day, now.tzinfo, windows):
            if change.timestamp() > stamp:
                return state, current, change.isoformat()
    return state, current, None
