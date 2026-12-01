"""Natural-language scheduling requests -> structured ``ScheduleChange`` edits -> updated tables.

"Maria is off on Saturday", "We need 1 extra server Friday dinner", "Tom can work max 30 hours".
Gemini interprets the request (JSON schema output). Without an API key, or if the call fails, a
rule-based parser handles the common phrasings. Changes are validated before they're applied.
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

import pandas as pd
from pydantic import ValidationError

from models.schemas import DAYS, ScheduleChange
from services.data_loader import match_employee, normalize_role
from services.llm import call_llm_json, describe_llm_error, llm_available
from utils.time_utils import find_days, fmt_time, parse_day, parse_time

_NSTR = {"anyOf": [{"type": "string"}, {"type": "null"}]}
CHANGE_SCHEMA = {
    "type": "object",
    "properties": {
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["time_off", "set_availability", "add_shift_requirement",
                                                          "set_headcount", "set_max_hours", "add_preference"]},
                    "employee": _NSTR, "day": _NSTR, "start": _NSTR, "end": _NSTR, "shift_name": _NSTR,
                    "role": _NSTR, "reason": _NSTR,
                    "headcount": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                    "hours": {"anyOf": [{"type": "number"}, {"type": "null"}]},
                },
                "required": ["action", "employee", "day", "start", "end", "shift_name", "role", "headcount",
                             "hours", "reason"],
            },
        },
        "not_understood": _NSTR,
    },
    "required": ["changes", "not_understood"],
}

SYSTEM_PROMPT = """You convert a restaurant manager's scheduling request into structured edits.
Actions:
- time_off: employee is unavailable on a day (one change per day). Fields: employee, day, reason.
- set_availability: employee's availability window on a day. Fields: employee, day, start, end (HH:MM).
- add_shift_requirement: extra staff needed. Fields: day, shift_name, role, headcount (number of EXTRA people), \
start/end only if stated.
- set_headcount: total staff needed for a role in a shift. Fields: day, shift_name, role, headcount (0 removes it).
- set_max_hours: weekly hour cap. Fields: employee, hours.
- add_preference: employee prefers a shift. Fields: employee, shift_name.
Rules: days are Mon, Tue, Wed, Thu, Fri, Sat, Sun ("weekend" = Sat and Sun, one change each). Use the exact \
employee names, roles and shift names from the context. Use null for anything not stated; never guess. \
Put any part of the request you cannot express with these actions in not_understood."""


def parse_request(text: str, emp_df: pd.DataFrame, req_df: pd.DataFrame,
                  use_ai: bool = True) -> Tuple[List[ScheduleChange], Optional[str], str, Optional[str]]:
    """Return (changes, not_understood, method, fallback notice)."""
    if use_ai and llm_available():
        context = (f"Employees: {', '.join(emp_df['name'].astype(str))}\n"
                   f"Roles: {', '.join(sorted(set(req_df['role'].astype(str))))}\n"
                   f"Shifts: " + ", ".join(sorted({f'{r.shift_name} {r.start}-{r.end}' for r in req_df.itertuples()})))
        try:
            data = call_llm_json(SYSTEM_PROMPT, f"<context>\n{context}\n</context>\n\nRequest: {text}", CHANGE_SCHEMA)
            changes = [ScheduleChange.model_validate(c) for c in data.get("changes", [])]
            return changes, data.get("not_understood"), "ai", None
        except Exception as exc:
            notice = f"AI request parsing unavailable ({describe_llm_error(exc)}); used the rule-based parser."
            changes, rest = parse_request_rule_based(text, emp_df, req_df)
            return changes, rest, "rule-based", notice
    changes, rest = parse_request_rule_based(text, emp_df, req_df)
    return changes, rest, "rule-based", None


_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


def parse_request_rule_based(text: str, emp_df: pd.DataFrame, req_df: pd.DataFrame) -> Tuple[List[ScheduleChange], Optional[str]]:
    names = [str(n) for n in emp_df["name"] if str(n).strip()]
    roles = sorted({str(r).strip().lower() for r in req_df["role"] if str(r).strip()}, key=len, reverse=True)
    shifts = sorted({str(s).strip().lower() for s in req_df["shift_name"] if str(s).strip()})
    changes: List[ScheduleChange] = []
    not_understood: List[str] = []

    for sentence in [s.strip() for s in re.split(r"[.;\n]+|\band also\b", text) if s.strip()]:
        low = sentence.lower()
        days = find_days(low)
        shift = next((s.title() for s in shifts if re.search(rf"\b{s}\b", low)), None)
        # Exact full- or first-name mentions only (no fuzzy matching on arbitrary words).
        who = next((n for n in names if re.search(rf"\b{re.escape(n.lower())}\b", low)), None) or next(
            (n for n in names if re.search(rf"\b{re.escape(n.lower().split()[0])}\b", low)), None)

        m_max = re.search(r"(?:max(?:imum)?|at most|no more than|up to|cap)\D{0,12}(\d+(?:\.\d+)?)\s*(?:h|hours)", low)
        m_off = re.search(r"\b(off|unavailable|not available|can'?t work|cannot work|on vacation|on holiday|on leave|sick|away)\b", low)
        m_need = re.search(rf"\b(?:need|add|want|requires?)\s+(\d+|{'|'.join(_NUM)})\s+(?:extra\s+|more\s+|additional\s+)?({'|'.join(map(re.escape, roles))})s?\b", low) if roles else None
        m_pref = re.search(r"\bprefers?\b", low)
        m_window = re.search(r"(?:only\s+)?(?:from\s+)?(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s*(?:-|to|until)\s*(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)", low)

        if who and m_max:
            changes.append(ScheduleChange(action="set_max_hours", employee=who, hours=float(m_max.group(1))))
        elif who and m_off and days:
            changes += [ScheduleChange(action="time_off", employee=who, day=d, reason=sentence) for d in days]
        elif who and m_pref and shift:
            changes.append(ScheduleChange(action="add_preference", employee=who, shift_name=shift))
        elif who and m_window and days:
            changes += [ScheduleChange(action="set_availability", employee=who, day=d, start=m_window.group(1),
                                       end=m_window.group(2)) for d in days]
        elif m_need and days:
            n = m_need.group(1)
            count = int(n) if n.isdigit() else _NUM[n]
            role = normalize_role(m_need.group(2))
            changes += [ScheduleChange(action="add_shift_requirement", day=d, role=role, shift_name=shift,
                                       headcount=count) for d in days]
        else:
            not_understood.append(sentence)
    return changes, ("; ".join(not_understood) or None)


def apply_changes(changes: List[ScheduleChange], emp_df: pd.DataFrame, req_df: pd.DataFrame,
                  off_df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, List[str], List[str]]:
    """Apply validated changes to copies of the tables. Returns (emp, req, off, applied, rejected)."""
    emp, req, off = emp_df.copy(), req_df.copy(), off_df.copy()
    names = [str(n) for n in emp["name"]]
    applied, rejected = [], []

    for c in changes:
        try:
            who = match_employee(c.employee, names) if c.employee else None
            day = parse_day(c.day) if c.day else None
            if c.action in ("time_off", "set_availability", "set_max_hours", "add_preference") and not who:
                raise ValueError(f"unknown employee '{c.employee}'")
            if c.action in ("time_off", "set_availability", "add_shift_requirement", "set_headcount") and not day:
                raise ValueError(f"unknown day '{c.day}'")
            row = emp.index[emp["name"] == who][0] if who else None

            if c.action == "time_off":
                if ((off["employee"] == who) & (off["day"] == day)).any():
                    raise ValueError(f"{who} already has time off on {day}")
                off = pd.concat([off, pd.DataFrame([{"employee": who, "day": day, "reason": c.reason or ""}])],
                                ignore_index=True)
                applied.append(f"Time off: {who} on {day}")
            elif c.action == "set_availability":
                if not c.start or not c.end:
                    emp.at[row, day] = "off"
                    applied.append(f"Availability: {who} unavailable on {day}")
                else:
                    window = f"{fmt_time(parse_time(c.start))}-{fmt_time(parse_time(c.end))}"
                    emp.at[row, day] = window
                    applied.append(f"Availability: {who} on {day} set to {window}")
            elif c.action == "set_max_hours":
                if not c.hours or c.hours <= 0:
                    raise ValueError("max hours must be positive")
                emp.at[row, "max_hours"] = f"{c.hours:g}"
                applied.append(f"Max hours: {who} set to {c.hours:g}h/week")
            elif c.action == "add_preference":
                if not c.shift_name:
                    raise ValueError("no shift name given")
                current = [s.strip() for s in str(emp.at[row, "preferred_shifts"] or "").split(";") if s.strip()]
                if c.shift_name.title() not in [s.title() for s in current]:
                    current.append(c.shift_name.title())
                emp.at[row, "preferred_shifts"] = ";".join(current)
                applied.append(f"Preference: {who} prefers {c.shift_name.title()}")
            else:  # add_shift_requirement / set_headcount
                if not c.role:
                    raise ValueError("no role given")
                role = normalize_role(c.role)
                shift = (c.shift_name or "").title()
                day_rows = req[req["day"].map(parse_day) == day]
                if not shift:  # infer the shift if the role works exactly one shift that day
                    opts = day_rows[day_rows["role"].str.title() == role]["shift_name"].unique()
                    if len(opts) != 1:
                        raise ValueError(f"please name the shift for {role} on {day}")
                    shift = str(opts[0]).title()
                match = req.index[(req["day"].map(parse_day) == day) & (req["shift_name"].str.title() == shift)
                                  & (req["role"].str.title() == role)]
                n = int(c.headcount if c.headcount is not None else 1)
                if len(match):
                    i = match[0]
                    old = int(float(req.at[i, "headcount"] or 0))
                    new = old + n if c.action == "add_shift_requirement" else n
                    req.at[i, "headcount"] = str(max(new, 0))
                    applied.append(f"Staffing: {day} {shift} {role} {old} → {max(new, 0)}")
                else:
                    times = day_rows[day_rows["shift_name"].str.title() == shift][["start", "end"]]
                    if c.start and c.end:
                        start, end = fmt_time(parse_time(c.start)), fmt_time(parse_time(c.end))
                    elif len(times):
                        start, end = times.iloc[0]["start"], times.iloc[0]["end"]
                    else:
                        raise ValueError(f"unknown shift '{shift}' on {day}; give start and end times")
                    req = pd.concat([req, pd.DataFrame([{"day": day, "shift_name": shift, "start": start, "end": end,
                                                         "role": role, "headcount": str(n)}])], ignore_index=True)
                    applied.append(f"Staffing: added {n} {role} for {day} {shift} ({start}-{end})")
        except (ValueError, ValidationError, IndexError) as exc:
            rejected.append(f"{c.action}: {exc}")
    return emp, req, off, applied, rejected
