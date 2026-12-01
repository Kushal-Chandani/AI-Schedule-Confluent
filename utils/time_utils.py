"""Day / time parsing and formatting helpers."""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

from models.schemas import DAYS

_DAY_ALIASES = {
    "mon": "Mon", "monday": "Mon", "tue": "Tue", "tues": "Tue", "tuesday": "Tue",
    "wed": "Wed", "weds": "Wed", "wednesday": "Wed", "thu": "Thu", "thur": "Thu", "thurs": "Thu",
    "thursday": "Thu", "fri": "Fri", "friday": "Fri", "sat": "Sat", "saturday": "Sat",
    "sun": "Sun", "sunday": "Sun",
}
_DAY_GROUPS = {"weekend": ["Sat", "Sun"], "weekends": ["Sat", "Sun"],
               "weekday": DAYS[:5], "weekdays": DAYS[:5], "week": DAYS, "everyday": DAYS, "daily": DAYS}

UNAVAILABLE_TOKENS = {"", "-", "off", "no", "none", "n/a", "na", "unavailable", "x", "nan"}
ANY_TOKENS = {"any", "all", "all day", "anytime", "open", "yes"}


def parse_day(value: object) -> Optional[str]:
    if value is None:
        return None
    return _DAY_ALIASES.get(str(value).strip().lower().rstrip("."))


def find_days(text: str) -> List[str]:
    """All days mentioned in free text, in week order ('weekend' -> Sat, Sun)."""
    found = set()
    for word in re.findall(r"[a-z]+", text.lower()):
        if word in _DAY_ALIASES:
            found.add(_DAY_ALIASES[word])
        elif word in _DAY_GROUPS:
            found.update(_DAY_GROUPS[word])
    return [d for d in DAYS if d in found]


def parse_time(value: object) -> int:
    """'8', '8am', '08:30', '4:30 pm', '24:00' -> minutes from midnight."""
    s = str(value).strip().lower().replace(".", ":")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if not m:
        raise ValueError(f"Invalid time '{value}'. Use HH:MM, e.g. 09:00.")
    h, mins, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm == "pm" and h < 12:
        h += 12
    if ampm == "am" and h == 12:
        h = 0
    if h > 24 or mins > 59 or (h == 24 and mins):
        raise ValueError(f"Invalid time '{value}'.")
    return h * 60 + mins


def parse_window(value: object) -> Optional[Tuple[int, int]]:
    """'09:00-17:00' -> (540, 1020); 'off' -> None; 'any' -> whole day incl. overnight."""
    s = "" if value is None else str(value).strip().lower()
    if s in UNAVAILABLE_TOKENS:
        return None
    if s in ANY_TOKENS:
        return (0, 2 * 1440)
    parts = re.split(r"\s*(?:-|–|to)\s*", s)
    if len(parts) != 2:
        raise ValueError(f"Invalid time window '{value}'. Use e.g. 09:00-17:00, 'any' or 'off'.")
    start, end = parse_time(parts[0]), parse_time(parts[1])
    if end <= start:  # crosses midnight
        end += 1440
    return (start, end)


def fmt_time(minutes: int) -> str:
    minutes %= 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def fmt_window(start: int, end: int) -> str:
    if start == 0 and end >= 2 * 1440:
        return "any"
    return f"{fmt_time(start)}-{fmt_time(end)}"
