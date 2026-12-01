"""Convert the editable tables (pandas DataFrames / CSV files) into validated models."""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from difflib import get_close_matches
from pathlib import Path
from typing import List, Optional

import pandas as pd
from pydantic import ValidationError

from models.schemas import DAYS, Employee, ShiftRequirement, TimeOff
from utils.time_utils import parse_day, parse_time, parse_window

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"

EMPLOYEE_COLUMNS = ["name", "roles", "hourly_rate", "max_hours", "min_hours", "preferred_shifts", *DAYS]
REQUIREMENT_COLUMNS = ["day", "shift_name", "start", "end", "role", "headcount"]
TIME_OFF_COLUMNS = ["employee", "day", "reason"]


@dataclass
class Inputs:
    employees: List[Employee]
    requirements: List[ShiftRequirement]
    time_off: List[TimeOff]
    errors: List[str] = field(default_factory=list)


def _blank(v) -> bool:
    return v is None or (isinstance(v, float) and pd.isna(v)) or str(v).strip() == ""


def _split(v) -> List[str]:
    return [] if _blank(v) else [p.strip() for p in str(v).replace(",", ";").split(";") if p.strip()]


def normalize_role(role: str) -> str:
    return role.strip().title()


def read_csv(data: bytes, columns: List[str]) -> pd.DataFrame:
    df = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False)
    df.columns = [c.strip().lower() if c.strip().lower() not in {d.lower() for d in DAYS}
                  else c.strip().title() for c in df.columns]
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise ValueError(f"CSV is missing columns: {', '.join(missing)}")
    return df[columns]


def load_sample(name: str, columns: List[str]) -> pd.DataFrame:
    return read_csv((SAMPLE_DIR / name).read_bytes(), columns)


def match_employee(name: Optional[str], names: List[str]) -> Optional[str]:
    """Exact (case-insensitive), first-name, or close fuzzy match to a known employee."""
    if not name:
        return None
    n = name.strip().lower()
    for full in names:
        if full.lower() == n or full.lower().split()[0] == n:
            return full
    close = get_close_matches(n, [x.lower() for x in names] + [x.lower().split()[0] for x in names], n=1, cutoff=0.8)
    if close:
        for full in names:
            if close[0] in (full.lower(), full.lower().split()[0]):
                return full
    return None


def build_inputs(emp_df: pd.DataFrame, req_df: pd.DataFrame, off_df: pd.DataFrame) -> Inputs:
    errors: List[str] = []
    employees: List[Employee] = []
    for i, row in emp_df.iterrows():
        if _blank(row.get("name")):
            continue
        try:
            availability = {}
            for d in DAYS:
                w = parse_window(row.get(d))
                if w:
                    availability[d] = w
            employees.append(Employee(
                name=str(row["name"]).strip(),
                roles=[normalize_role(r) for r in _split(row.get("roles"))],
                hourly_rate=float(row.get("hourly_rate") or 0),
                max_hours=float(row.get("max_hours") or 40),
                min_hours=0 if _blank(row.get("min_hours")) else float(row.get("min_hours")),
                preferred_shifts=[s.title() for s in _split(row.get("preferred_shifts"))],
                availability=availability,
            ))
        except (ValueError, ValidationError) as exc:
            errors.append(f"Employees row {i + 1} ({row.get('name')}): {_err(exc)}")

    names = [e.name for e in employees]
    if len(set(n.lower() for n in names)) != len(names):
        errors.append("Employee names must be unique.")

    requirements: List[ShiftRequirement] = []
    for i, row in req_df.iterrows():
        if all(_blank(row.get(c)) for c in REQUIREMENT_COLUMNS):
            continue
        try:
            day = parse_day(row.get("day"))
            if not day:
                raise ValueError(f"unknown day '{row.get('day')}'")
            start, end = parse_time(row.get("start")), parse_time(row.get("end"))
            if end <= start:
                end += 1440
            requirements.append(ShiftRequirement(
                day=day, shift_name=str(row.get("shift_name") or "Shift").strip().title(), start=start, end=end,
                role=normalize_role(str(row.get("role") or "")), headcount=int(float(row.get("headcount") or 0))))
        except (ValueError, ValidationError) as exc:
            errors.append(f"Shift requirements row {i + 1}: {_err(exc)}")

    time_off: List[TimeOff] = []
    for i, row in off_df.iterrows():
        if _blank(row.get("employee")):
            continue
        who, day = match_employee(str(row.get("employee")), names), parse_day(row.get("day"))
        if not who or not day:
            errors.append(f"Time off row {i + 1}: unknown employee or day ('{row.get('employee')}', '{row.get('day')}').")
            continue
        time_off.append(TimeOff(employee=who, day=day, reason=None if _blank(row.get("reason")) else str(row["reason"])))

    return Inputs(employees, requirements, time_off, errors)


def _err(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
    return str(exc)
