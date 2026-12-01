"""Scheduling insights, always grounded in the computed schedule.

``build_rule_based_insights`` writes the report straight from the numbers; ``generate_insights``
optionally has Gemini rephrase the same facts, with instructions to use only the given figures.
"""
from __future__ import annotations

import json
from typing import Optional, Tuple

from models.schemas import ScheduleResult
from services.llm import call_llm_text, describe_llm_error, llm_available
from utils.time_utils import fmt_time


def build_rule_based_insights(r: ScheduleResult, currency: str = "€") -> str:
    out = []
    gaps = len(r.unfilled)
    out.append(
        f"**Summary:** {r.filled_slots} of {r.required_slots} shift slots are staffed "
        f"(**{r.coverage_pct:g}% coverage**) for {r.total_hours:g} scheduled hours and an estimated labour "
        f"cost of **{currency}{r.total_cost:,.2f}**. "
        + ("No hard rule is broken: availability, time off, max hours and rest periods are all respected."
           if not r.violations else f"⚠️ {len(r.violations)} rule violation(s) need attention.")
    )
    if gaps:
        lines = [f"- **{u.day} {u.shift_name} ({fmt_time(u.start)}-{fmt_time(u.end)}) – {u.role}**: {u.reason}"
                 for u in r.unfilled]
        out.append(f"**Coverage gaps ({gaps}):**\n" + "\n".join(lines))
    below = [e for e in r.employees if e.below_min]
    if below:
        out.append("**Below contracted minimum hours:**\n" + "\n".join(
            f"- {e.name}: {e.hours:g}h scheduled vs. {e.min_hours:g}h minimum" for e in below))
    near = [e for e in r.employees if e.near_max]
    if near:
        out.append("**At or near their weekly limit (burnout / overtime risk):**\n" + "\n".join(
            f"- {e.name}: {e.hours:g}h of {e.max_hours:g}h" for e in near))
    if r.preference_rate is not None:
        out.append(f"**Preferences:** {r.preference_rate:g}% of shifts for staff with a stated preference match it.")

    actions = []
    if gaps:
        roles = sorted({u.role for u in r.unfilled})
        actions.append(f"Fill the {gaps} open slot(s) ({', '.join(roles)}): ask part-timers with spare hours, "
                       "raise a max-hours cap, or hire/borrow cover for the busiest days.")
    if below:
        actions.append(f"Offer extra shifts to {', '.join(e.name for e in below)} to meet contracted hours.")
    if near:
        actions.append("Watch fatigue for staff at their limit; avoid adding more hours to them.")
    if not actions:
        actions.append("The schedule is complete. Publish it to the team.")
    out.append("**Recommended actions:**\n" + "\n".join(f"{i}. {a}" for i, a in enumerate(actions, 1)))
    return "\n\n".join(out)


_SYSTEM = """You are a workforce-planning assistant writing for a restaurant manager. You receive the JSON \
result of a deterministic scheduler and a draft report. Write a concise Markdown report (under 220 words) with \
**Summary**, **Coverage gaps**, **Staff hours** and **Recommended actions** (numbered), omitting empty sections.
Use only facts and numbers present in the JSON; do not invent employees, causes or figures, and do not \
compute new totals."""


def generate_insights(r: ScheduleResult, use_ai: bool = True) -> Tuple[str, str, Optional[str]]:
    draft = build_rule_based_insights(r)
    if not use_ai or not llm_available():
        return draft, "rule-based", None
    facts = r.model_dump(exclude={"assignments"})
    facts["assignments_count"] = len(r.assignments)
    user = f"<schedule_json>\n{json.dumps(facts, default=str)}\n</schedule_json>\n\n<draft>\n{draft}\n</draft>"
    try:
        return call_llm_text(_SYSTEM, user), "ai", None
    except Exception as exc:
        return draft, "rule-based", f"AI insights unavailable ({describe_llm_error(exc)}); showing rule-based insights."
