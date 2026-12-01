"""Pydantic models for ShiftWise AI.

Times are stored as minutes from midnight of the shift's day. An end time at or
before the start means the shift ends the next day (e.g. 22:00-06:00 -> 1320-1800).
"""
from __future__ import annotations

from typing import Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

Window = Tuple[int, int]


class Employee(BaseModel):
    name: str = Field(..., min_length=1)
    roles: List[str] = Field(..., min_length=1)
    hourly_rate: float = Field(..., ge=0)
    max_hours: float = Field(..., gt=0)
    min_hours: float = Field(default=0, ge=0)
    preferred_shifts: List[str] = Field(default_factory=list)
    # day -> available window; a missing day means unavailable
    availability: Dict[str, Window] = Field(default_factory=dict)


class ShiftRequirement(BaseModel):
    day: str
    shift_name: str
    start: int
    end: int
    role: str
    headcount: int = Field(..., ge=0)

    @property
    def hours(self) -> float:
        return (self.end - self.start) / 60


class TimeOff(BaseModel):
    employee: str
    day: str
    reason: Optional[str] = None


class Assignment(BaseModel):
    employee: str
    day: str
    shift_name: str
    role: str
    start: int
    end: int
    hours: float
    cost: float
    rationale: str = ""


class UnfilledSlot(BaseModel):
    day: str
    shift_name: str
    role: str
    start: int
    end: int
    reason: str
    blockers: Dict[str, int] = Field(default_factory=dict)
    # Qualified staff and why each is blocked — context for managers and the Streaming Agent.
    candidates: List[str] = Field(default_factory=list)


class EmployeeSummary(BaseModel):
    name: str
    roles: List[str]
    shifts: int
    hours: float
    min_hours: float
    max_hours: float
    cost: float
    preferred_hits: int
    below_min: bool
    near_max: bool


class ScheduleResult(BaseModel):
    assignments: List[Assignment]
    unfilled: List[UnfilledSlot]
    employees: List[EmployeeSummary]
    required_slots: int
    filled_slots: int
    coverage_pct: float
    total_hours: float
    total_cost: float
    preference_rate: Optional[float] = None  # share of assignments matching a preference
    violations: List[str] = Field(default_factory=list)  # from the independent validator
    warnings: List[str] = Field(default_factory=list)


ChangeAction = Literal["time_off", "set_availability", "add_shift_requirement", "set_headcount",
                       "set_max_hours", "add_preference"]


class ScheduleChange(BaseModel):
    """One structured edit produced from a natural-language request."""

    action: ChangeAction
    employee: Optional[str] = None
    day: Optional[str] = None
    start: Optional[str] = None
    end: Optional[str] = None
    shift_name: Optional[str] = None
    role: Optional[str] = None
    headcount: Optional[int] = None
    hours: Optional[float] = None
    reason: Optional[str] = None
