"""Constraint-based weekly shift scheduler.

Hard rules (never broken; re-checked by ``validate_schedule``):
  * the employee has the required role
  * the shift lies inside the employee's availability that day
  * no approved time off that day
  * at most one shift per employee per day (so no overlaps)
  * weekly hours <= max_hours
  * at least ``min_rest_hours`` between the end of one shift and the start of the next

Soft goals (scored): bring everyone up to their minimum hours, spread hours fairly,
honour shift preferences, keep labour cost down.

Approach: expand requirements into single-person slots and fill the hardest slots
first (fewest eligible employees), choosing the best-scoring eligible employee.
Deterministic: the same inputs always produce the same schedule.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import Dict, List, Optional, Tuple

from models.schemas import (DAYS, Assignment, Employee, EmployeeSummary, ScheduleResult, ShiftRequirement,
                            TimeOff, UnfilledSlot)

DAY_INDEX = {d: i for i, d in enumerate(DAYS)}


def _abs(day: str, minute: int) -> int:
    return DAY_INDEX[day] * 1440 + minute


def _fits_window(window: Optional[Tuple[int, int]], start: int, end: int) -> bool:
    return window is not None and window[0] <= start and end <= window[1]


class _State:
    def __init__(self, employees: List[Employee], time_off: List[TimeOff], min_rest_hours: float):
        self.emps = {e.name: e for e in employees}
        self.off = {(t.employee, t.day) for t in time_off}
        self.min_rest = min_rest_hours * 60
        self.hours: Dict[str, float] = defaultdict(float)
        self.cost: Dict[str, float] = defaultdict(float)
        self.days: Dict[str, Dict[str, Tuple[int, int]]] = defaultdict(dict)  # name -> day -> (abs start, abs end)

    def blocker(self, e: Employee, req: ShiftRequirement) -> Optional[str]:
        """Reason this employee can't take the slot, or None if eligible."""
        if req.role not in e.roles:
            return "lacks role"
        if (e.name, req.day) in self.off:
            return "time off"
        if not _fits_window(e.availability.get(req.day), req.start, req.end):
            return "not available"
        if req.day in self.days[e.name]:
            return "already scheduled that day"
        if self.hours[e.name] + req.hours > e.max_hours + 1e-9:
            return "at max hours"
        s, t = _abs(req.day, req.start), _abs(req.day, req.end)
        for (os_, ot) in self.days[e.name].values():
            gap = s - ot if s >= os_ else os_ - t
            if gap < self.min_rest:
                return "insufficient rest"
        return None

    def assign(self, e: Employee, req: ShiftRequirement) -> None:
        self.hours[e.name] += req.hours
        self.cost[e.name] += req.hours * e.hourly_rate
        self.days[e.name][req.day] = (_abs(req.day, req.start), _abs(req.day, req.end))

    def unassign(self, e: Employee, req: ShiftRequirement) -> None:
        self.hours[e.name] -= req.hours
        self.cost[e.name] -= req.hours * e.hourly_rate
        del self.days[e.name][req.day]


def _score(st: _State, e: Employee, req: ShiftRequirement, remaining_demand: Dict[str, int]) -> Tuple[float, str]:
    h = st.hours[e.name]
    score, why = 0.0, []
    if h < e.min_hours:
        score += 40 * min(1.0, (e.min_hours - h) / max(req.hours, 1))
        why.append(f"below minimum hours ({h:g}/{e.min_hours:g}h)")
    score += 15 * (1 - h / e.max_hours)  # fairness: least-loaded first
    if req.shift_name in e.preferred_shifts:
        score += 10
        why.append(f"prefers {req.shift_name}")
    score -= 0.5 * e.hourly_rate  # cost
    # Keep multi-skilled staff for roles that are still hard to cover.
    for other in e.roles:
        if other != req.role and remaining_demand.get(other, 0) > 0:
            score -= 1.5
    if not why:
        why.append("available, qualified and least loaded")
    return score, "; ".join(why)


def _repair(st: _State, employees: List[Employee], req: ShiftRequirement,
            placed: List[Tuple[ShiftRequirement, Employee, str]]) -> bool:
    for idx, (other_req, mover, why) in enumerate(placed):
        if req.role not in mover.roles:
            continue
        st.unassign(mover, other_req)
        if st.blocker(mover, req) is None:
            st.assign(mover, req)
            for sub in sorted(employees, key=lambda e: e.name):
                if sub is not mover and st.blocker(sub, other_req) is None:
                    st.assign(sub, other_req)
                    placed[idx] = (other_req, sub, "covers a shift freed by a swap")
                    placed.append((req, mover, "moved here to close a coverage gap"))
                    return True
            st.unassign(mover, req)
        st.assign(mover, other_req)
    return False


def generate_schedule(employees: List[Employee], requirements: List[ShiftRequirement],
                      time_off: List[TimeOff], min_rest_hours: float = 10.0) -> ScheduleResult:
    st = _State(employees, time_off, min_rest_hours)
    slots = [r for r in requirements for _ in range(r.headcount)]

    def eligible_count(r: ShiftRequirement) -> int:
        return sum(1 for e in employees if st.blocker(e, r) is None)

    # Static hardness ordering: fewest qualified+available people first, then chronological.
    slots.sort(key=lambda r: (eligible_count(r), DAY_INDEX[r.day], r.start, r.role))
    remaining = Counter(r.role for r in slots)

    placed: List[Tuple[ShiftRequirement, Employee, str]] = []  # (slot, employee, rationale)
    open_slots: List[ShiftRequirement] = []
    for req in slots:
        remaining[req.role] -= 1
        candidates = [(*_score(st, e, req, remaining), e) for e in employees if st.blocker(e, req) is None]
        if not candidates:
            open_slots.append(req)
            continue
        candidates.sort(key=lambda c: (-c[0], c[2].name))
        _, why, best = candidates[0]
        st.assign(best, req)
        placed.append((req, best, why))

    # Repair pass: move someone already working into an open slot when a free colleague
    # can take over their original shift (one-step swap chain).
    still_open: List[ShiftRequirement] = []
    for req in open_slots:
        if not _repair(st, employees, req, placed):
            still_open.append(req)

    assignments = [Assignment(employee=e.name, day=r.day, shift_name=r.shift_name, role=r.role, start=r.start,
                              end=r.end, hours=r.hours, cost=round(r.hours * e.hourly_rate, 2), rationale=why)
                   for r, e, why in placed]
    unfilled: List[UnfilledSlot] = []
    for req in still_open:
        blockers: Counter = Counter(b for e in employees if (b := st.blocker(e, req)) not in (None, "lacks role"))
        qualified = sum(1 for e in employees if req.role in e.roles)
        if qualified == 0:
            reason = f"No employee has the role '{req.role}'."
        else:
            parts = ", ".join(f"{n} {b}" for b, n in blockers.most_common())
            reason = f"All {qualified} qualified {req.role.lower()}(s) are blocked: {parts}."
        candidates = [f"{e.name} ({st.blocker(e, req)}, {st.hours[e.name]:g}h of {e.max_hours:g}h scheduled)"
                      for e in sorted(employees, key=lambda e: st.hours[e.name]) if req.role in e.roles]
        unfilled.append(UnfilledSlot(day=req.day, shift_name=req.shift_name, role=req.role, start=req.start,
                                     end=req.end, reason=reason, blockers=dict(blockers), candidates=candidates))

    assignments.sort(key=lambda a: (DAY_INDEX[a.day], a.start, a.role, a.employee))
    unfilled.sort(key=lambda u: (DAY_INDEX[u.day], u.start, u.role))

    summaries = []
    for e in employees:
        mine = [a for a in assignments if a.employee == e.name]
        hours = sum(a.hours for a in mine)
        summaries.append(EmployeeSummary(
            name=e.name, roles=e.roles, shifts=len(mine), hours=round(hours, 2), min_hours=e.min_hours,
            max_hours=e.max_hours, cost=round(sum(a.cost for a in mine), 2),
            preferred_hits=sum(1 for a in mine if a.shift_name in e.preferred_shifts),
            below_min=hours + 1e-9 < e.min_hours, near_max=hours >= 0.9 * e.max_hours))

    with_prefs = [a for a in assignments if st.emps[a.employee].preferred_shifts]
    result = ScheduleResult(
        assignments=assignments,
        unfilled=unfilled,
        employees=summaries,
        required_slots=len(slots),
        filled_slots=len(assignments),
        coverage_pct=round(100 * len(assignments) / len(slots), 1) if slots else 100.0,
        total_hours=round(sum(a.hours for a in assignments), 2),
        total_cost=round(sum(a.cost for a in assignments), 2),
        preference_rate=round(100 * sum(1 for a in with_prefs if a.shift_name in st.emps[a.employee].preferred_shifts)
                              / len(with_prefs), 1) if with_prefs else None,
    )
    result.violations = validate_schedule(result.assignments, employees, time_off, min_rest_hours)
    known_roles = {r for e in employees for r in e.roles}
    for role in sorted({r.role for r in requirements} - known_roles):
        result.warnings.append(f"No employee is qualified as '{role}'.")
    return result


def validate_schedule(assignments: List[Assignment], employees: List[Employee], time_off: List[TimeOff],
                      min_rest_hours: float) -> List[str]:
    """Independently re-check every hard rule. Returns human-readable violations (empty = valid)."""
    emps = {e.name: e for e in employees}
    off = {(t.employee, t.day) for t in time_off}
    issues: List[str] = []
    by_emp: Dict[str, List[Assignment]] = defaultdict(list)
    for a in assignments:
        e = emps.get(a.employee)
        if e is None:
            issues.append(f"{a.employee} is not a known employee.")
            continue
        by_emp[a.employee].append(a)
        if a.role not in e.roles:
            issues.append(f"{a.employee} is not qualified as {a.role} ({a.day}).")
        if (a.employee, a.day) in off:
            issues.append(f"{a.employee} is scheduled on approved time off ({a.day}).")
        if not _fits_window(e.availability.get(a.day), a.start, a.end):
            issues.append(f"{a.employee} is scheduled outside availability ({a.day} {a.shift_name}).")
    for name, mine in by_emp.items():
        e = emps[name]
        total = sum(a.hours for a in mine)
        if total > e.max_hours + 1e-9:
            issues.append(f"{name} exceeds max hours ({total:g} > {e.max_hours:g}).")
        days = Counter(a.day for a in mine)
        for d, n in days.items():
            if n > 1:
                issues.append(f"{name} has {n} shifts on {d}.")
        spans = sorted((_abs(a.day, a.start), _abs(a.day, a.end)) for a in mine)
        for (s1, e1), (s2, e2) in zip(spans, spans[1:]):
            if s2 - e1 < min_rest_hours * 60:
                issues.append(f"{name} has less than {min_rest_hours:g}h rest between shifts.")
    return issues
