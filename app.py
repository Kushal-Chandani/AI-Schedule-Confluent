"""ShiftWise AI — AI employee scheduling assistant (Streamlit UI).

UI only: scheduling, request parsing, insights and event publishing live in ``services/``.
Run with:  streamlit run app.py
"""
from __future__ import annotations

import html
import time

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from models.schemas import DAYS, ScheduleResult
from services.data_loader import (EMPLOYEE_COLUMNS, REQUIREMENT_COLUMNS, SAMPLE_DIR, TIME_OFF_COLUMNS,
                                  build_inputs, load_sample, read_csv)
from services.insights_generator import generate_insights
from services.kafka_service import EventPublisher
from services.llm import llm_available, model_name
from services.request_parser import apply_changes, parse_request
from services.scheduler import generate_schedule
from utils.time_utils import fmt_time

TEXT_PRIMARY, TEXT_SECONDARY, BORDER, CRITICAL = "#191919", "#666666", "#e6e8ec", "#dc3c3d"
CATEGORICAL = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
CURRENCY = "€"

st.set_page_config(page_title="ShiftWise AI", page_icon="🗓️", layout="wide")
st.markdown(f"""
<style>
.block-container {{ padding-top: 2rem; max-width: 1350px; }}
.sw-header {{ display:flex; justify-content:space-between; align-items:flex-end; flex-wrap:wrap; gap:1rem;
             padding-bottom:1rem; border-bottom:1px solid {BORDER}; margin-bottom:1.25rem; }}
.sw-title {{ font-size:2.1rem; font-weight:750; color:{TEXT_PRIMARY}; margin:0; line-height:1.1; }}
.sw-title span {{ color:#257de0; }}
.sw-sub {{ color:{TEXT_SECONDARY}; font-size:1.02rem; margin-top:.3rem; }}
.sw-pill {{ display:inline-block; padding:.28rem .7rem; border-radius:999px; font-size:.8rem; font-weight:600;
           border:1px solid {BORDER}; background:#fafbfc; color:{TEXT_PRIMARY}; margin-left:.4rem; }}
.sw-dot {{ display:inline-block; width:.5rem; height:.5rem; border-radius:50%; margin-right:.4rem; }}
.sw-card {{ background:#fff; border:1px solid {BORDER}; border-radius:14px; padding:1.1rem 1.25rem;
           box-shadow:0 1px 2px rgba(16,24,40,.04); height:100%; }}
.sw-kpi-label {{ color:{TEXT_SECONDARY}; font-size:.8rem; font-weight:600; text-transform:uppercase; letter-spacing:.04em; }}
.sw-kpi-value {{ color:{TEXT_PRIMARY}; font-size:1.9rem; font-weight:750; margin-top:.35rem; line-height:1.15; }}
.sw-kpi-value.critical {{ color:{CRITICAL}; }}
.sw-kpi-sub {{ color:{TEXT_SECONDARY}; font-size:.85rem; margin-top:.3rem; }}
.sw-section {{ font-size:1.25rem; font-weight:700; color:{TEXT_PRIMARY}; margin:1.8rem 0 .7rem 0; }}
</style>""", unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
if "publisher" not in st.session_state:
    with st.spinner("Checking Confluent Kafka connection…"):
        st.session_state.publisher = EventPublisher.from_settings()
publisher: EventPublisher = st.session_state.publisher


def reset_to_samples() -> None:
    st.session_state.emp_df = load_sample("employees.csv", EMPLOYEE_COLUMNS)
    st.session_state.req_df = load_sample("shift_requirements.csv", REQUIREMENT_COLUMNS)
    st.session_state.off_df = load_sample("time_off.csv", TIME_OFF_COLUMNS)
    st.session_state.editor_version = st.session_state.get("editor_version", 0) + 1
    st.session_state.result = None
    st.session_state.change_log = []
    st.session_state.flash = []


if "emp_df" not in st.session_state:
    reset_to_samples()

# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### ⚙️ Scheduling rules")
    min_rest = st.slider("Minimum rest between shifts (hours)", 8, 14, 10)
    st.markdown("### 🤖 AI")
    ai_ok = llm_available()
    use_ai_parse = st.toggle("AI request understanding", value=ai_ok, disabled=not ai_ok)
    use_ai_insights = st.toggle("AI-written insights", value=ai_ok, disabled=not ai_ok)
    if ai_ok:
        st.caption(f"Model: `{model_name()}`")
    else:
        st.info("No `GEMINI_API_KEY` configured: requests use the rule-based parser and insights are "
                "rule-based. Scheduling works fully.", icon="ℹ️")
    st.markdown("### 📡 Event streaming")
    if publisher.mode == "kafka":
        st.success(publisher.status_message)
    else:
        st.caption(publisher.status_message)
    st.caption(f"Topic: `{publisher.topic}`")
    if publisher.mode == "kafka":
        st.caption(publisher.schema_status)
    st.markdown("### 📄 Sample data")
    if st.button("Reset to sample data", use_container_width=True):
        reset_to_samples()
        st.rerun()
    for f in ("employees.csv", "shift_requirements.csv", "time_off.csv"):
        st.download_button(f"Download {f}", (SAMPLE_DIR / f).read_bytes(), file_name=f, mime="text/csv",
                           use_container_width=True, key=f"dl_{f}")


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------
def pill(label: str, ok: bool) -> str:
    color = "#0aac23" if ok else "#9aa0a6"
    return f'<span class="sw-pill"><span class="sw-dot" style="background:{color}"></span>{label}</span>'


st.markdown(f"""<div class="sw-header"><div><p class="sw-title">ShiftWise <span>AI</span></p>
<div class="sw-sub">Your AI employee scheduling assistant</div></div>
<div>{pill('AI: Gemini' if ai_ok else 'AI: rule-based mode', ai_ok)}
{pill('Kafka: connected' if publisher.mode == 'kafka' else 'Kafka: local mode', publisher.mode == 'kafka')}</div></div>""",
            unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------
st.markdown('<div class="sw-section">1 · Team & staffing needs</div>', unsafe_allow_html=True)
ver = st.session_state.editor_version
tab_emp, tab_req, tab_off = st.tabs(["👥 Employees", "📋 Shift requirements", "🌴 Time off"])
TABLES = [
    (tab_emp, "emp_df", EMPLOYEE_COLUMNS,
     "Roles and preferred shifts are separated by `;`. Availability per day: `09:00-17:00`, `any` or `off`."),
    (tab_req, "req_df", REQUIREMENT_COLUMNS, "One row per day, shift and role. `headcount` = people needed."),
    (tab_off, "off_df", TIME_OFF_COLUMNS, "Approved time off. The scheduler never assigns these days."),
]
edited = {}
for tab, key, cols, hint in TABLES:
    with tab:
        c1, c2 = st.columns([3, 1])
        c1.caption(hint)
        up = c2.file_uploader("Replace with CSV", type=["csv"], key=f"up_{key}_{ver}", label_visibility="collapsed")
        if up is not None:
            try:
                st.session_state[key] = read_csv(up.getvalue(), cols)
                st.session_state.editor_version += 1
                st.session_state.result = None
                st.rerun()
            except Exception as exc:
                st.error(f"Could not read {up.name}: {exc}")
        edited[key] = st.data_editor(st.session_state[key], key=f"ed_{key}_{ver}", num_rows="dynamic",
                                     use_container_width=True, hide_index=True)


def run_schedule(trigger: str) -> None:
    inputs = build_inputs(edited["emp_df"], edited["req_df"], edited["off_df"])
    st.session_state.input_errors = inputs.errors
    if not inputs.employees or not inputs.requirements:
        st.session_state.result = None
        return
    run_id = publisher.new_run_id()
    publisher.publish("schedule_inputs_loaded", run_id, {
        "trigger": trigger, "employees": len(inputs.employees), "requirements": len(inputs.requirements),
        "time_off": len(inputs.time_off), "validation_errors": inputs.errors})
    result = generate_schedule(inputs.employees, inputs.requirements, inputs.time_off, min_rest_hours=min_rest)
    publisher.publish("schedule_generated", run_id, {
        "coverage_pct": result.coverage_pct, "filled_slots": result.filled_slots,
        "required_slots": result.required_slots, "total_hours": result.total_hours,
        "total_cost": result.total_cost, "violations": result.violations,
        "assignments": [a.model_dump() for a in result.assignments]})
    for u in result.unfilled:
        publisher.publish("coverage_gap_detected", run_id, {
            **u.model_dump(), "time": f"{fmt_time(u.start)}-{fmt_time(u.end)}"})
    for e in result.employees:
        if e.near_max:
            publisher.publish("overtime_risk_detected", run_id, {
                "employee": e.name, "hours": e.hours, "max_hours": e.max_hours})
    insights, method, notice = generate_insights(result, use_ai=use_ai_insights)
    publisher.flush()
    st.session_state.update(result=result, insights=insights, insights_method=method, run_id=run_id,
                            insights_notice=notice, run_started_ms=int(time.time() * 1000) - 5000,
                            agent_recommendations=None)


# ---------------------------------------------------------------------------
# Assistant
# ---------------------------------------------------------------------------
st.markdown('<div class="sw-section">2 · Ask the assistant</div>', unsafe_allow_html=True)
with st.container(border=True):
    with st.form("assistant", clear_on_submit=True, border=False):
        fc1, fc2 = st.columns([5, 1])
        request = fc1.text_input("Request", label_visibility="collapsed",
                                 placeholder="e.g. Maria is off on Thursday. We need 1 extra server on Saturday dinner.")
        submitted = fc2.form_submit_button("✨ Apply & reschedule", type="primary", use_container_width=True)
    st.caption("Try: *Sofia can't work on Monday* · *Need 2 more servers Friday dinner* · *Noah max 16 hours* · "
               "*Chloe prefers dinner* · *Ben only 10:00-16:00 on Tuesday*")
    if submitted and request.strip():
        run_id = publisher.new_run_id()
        publisher.publish("change_request_received", run_id, {"text": request})
        with st.spinner("Understanding your request…"):
            changes, not_understood, method, notice = parse_request(
                request, edited["emp_df"], edited["req_df"], use_ai=use_ai_parse)
        emp, req, off, applied, rejected = apply_changes(changes, edited["emp_df"], edited["req_df"],
                                                         edited["off_df"])
        publisher.publish("change_request_parsed", run_id, {
            "text": request, "method": method, "changes": [c.model_dump() for c in changes],
            "applied": applied, "rejected": rejected, "not_understood": not_understood})
        flash = [("warning", notice)] if notice else []
        flash += [("success", f"Applied: {a}") for a in applied]
        flash += [("error", f"Could not apply {x}") for x in rejected]
        if not_understood:
            flash.append(("warning", f"Not understood: “{not_understood}”"))
        if not changes and not not_understood:
            flash.append(("warning", "No scheduling change was recognised in that request."))
        st.session_state.flash = flash
        if applied:
            st.session_state.update(emp_df=emp, req_df=req, off_df=off)
            st.session_state.editor_version += 1
            st.session_state.change_log = st.session_state.change_log + applied
            st.session_state.pending_trigger = "assistant request"
        st.rerun()
    for kind, msg in st.session_state.flash:
        getattr(st, kind)(msg)
    if st.session_state.change_log:
        with st.expander(f"Change history ({len(st.session_state.change_log)})"):
            for c in st.session_state.change_log:
                st.markdown(f"- {c}")

gen = st.button("🗓️ Generate schedule", type="primary")
pending = st.session_state.pop("pending_trigger", None)
if gen or pending or st.session_state.result is None:
    run_schedule("manual" if gen else (pending or "initial load"))

for err in st.session_state.get("input_errors", []):
    st.warning(err, icon="⚠️")
r: ScheduleResult | None = st.session_state.result
if r is None:
    st.info("Add at least one employee and one shift requirement to generate a schedule.")
    st.stop()

# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------
st.markdown('<div class="sw-section">3 · Weekly schedule</div>', unsafe_allow_html=True)
avg = r.total_hours / max(len(r.employees), 1)
kpis = [
    ("Shift coverage", f"{r.coverage_pct:g}%", f"{r.filled_slots} of {r.required_slots} slots staffed", False),
    ("Labour cost", f"{CURRENCY}{r.total_cost:,.2f}", "Estimated for the week", False),
    ("Scheduled hours", f"{r.total_hours:g} h", f"{avg:.1f} h average per employee", False),
    ("Open shifts", f"{len(r.unfilled)}", "Need cover" if r.unfilled else "Fully staffed", bool(r.unfilled)),
]
for col, (label, value, sub, crit) in zip(st.columns(4, gap="medium"), kpis):
    col.markdown(f"""<div class="sw-card"><div class="sw-kpi-label">{label}</div>
        <div class="sw-kpi-value {'critical' if crit else ''}">{value}</div>
        <div class="sw-kpi-sub">{html.escape(sub)}</div></div>""", unsafe_allow_html=True)

st.write("")
if r.violations:
    st.error("Rule violations found:\n" + "\n".join(f"- {v}" for v in r.violations))
else:
    st.success("✓ All hard rules satisfied: roles, availability, time off, max hours and "
               f"{min_rest}h minimum rest (independently re-validated).")
for w in r.warnings:
    st.warning(w)

roster = pd.DataFrame("", index=[e.name for e in r.employees], columns=DAYS)
for a in r.assignments:
    roster.at[a.employee, a.day] = f"{a.shift_name} {fmt_time(a.start)}-{fmt_time(a.end)} · {a.role}"
roster["Hours"] = [f"{e.hours:g} / {e.max_hours:g}" for e in r.employees]
if r.unfilled:
    open_row = {d: "; ".join(f"{u.shift_name} {u.role}" for u in r.unfilled if u.day == d) for d in DAYS}
    roster.loc["⚠ OPEN SHIFTS"] = [f"⚠ {open_row[d]}" if open_row[d] else "" for d in DAYS] + [""]

t1, t2, t3, t4 = st.tabs(["📅 Roster", "⏱️ Timeline", "📊 Staff hours", f"⚠️ Coverage gaps ({len(r.unfilled)})"])
with t1:
    def _style(v: str) -> str:
        if v.startswith("⚠"):
            return "background-color:#fdecec; color:#c42e2f; font-weight:600"
        if v.startswith("Lunch"):
            return "background-color:#eaf3fd"
        if v:
            return "background-color:#fff1e8"
        return ""
    st.dataframe(roster.style.map(_style, subset=DAYS), use_container_width=True, height=36 * (len(roster) + 1) + 4)
    st.caption("Blue: lunch shifts · Peach: other shifts · Red: open shifts that still need cover")
    assignments_df = pd.DataFrame([{**a.model_dump(exclude={"start", "end"}), "start": fmt_time(a.start),
                                    "end": fmt_time(a.end)} for a in r.assignments])
    d1, d2, _ = st.columns([1, 1, 3])
    if d1.download_button("⬇️ Assignments CSV", assignments_df.to_csv(index=False).encode("utf-8-sig"),
                          "schedule_assignments.csv", "text/csv", use_container_width=True):
        publisher.publish("schedule_exported", st.session_state.run_id, {"format": "assignments_csv"})
        publisher.flush()
    if d2.download_button("⬇️ Roster CSV", roster.to_csv().encode("utf-8-sig"), "schedule_roster.csv", "text/csv",
                          use_container_width=True):
        publisher.publish("schedule_exported", st.session_state.run_id, {"format": "roster_csv"})
        publisher.flush()
    with st.expander("Why was each person assigned?"):
        st.dataframe(assignments_df[["day", "shift_name", "role", "employee", "rationale"]], hide_index=True,
                     use_container_width=True)

with t2:
    roles = sorted({a.role for a in r.assignments})
    colors = {role: CATEGORICAL[i % len(CATEGORICAL)] for i, role in enumerate(roles)}
    names = [e.name for e in r.employees][::-1]
    fig = go.Figure()
    for role in roles:
        mine = [a for a in r.assignments if a.role == role]
        fig.add_bar(
            y=[a.employee for a in mine], x=[a.hours for a in mine],
            base=[DAYS.index(a.day) * 24 + a.start / 60 for a in mine], orientation="h", name=role,
            marker_color=colors[role], marker_line=dict(color="#ffffff", width=1),
            customdata=[[a.day, a.shift_name, fmt_time(a.start), fmt_time(a.end)] for a in mine],
            hovertemplate="<b>%{y}</b><br>%{customdata[0]} %{customdata[1]} · " + role
                          + "<br>%{customdata[2]}–%{customdata[3]}<extra></extra>")
    fig.update_layout(
        barmode="overlay", template="plotly_white", height=110 + 30 * len(names),
        margin=dict(l=10, r=10, t=40, b=10), legend=dict(orientation="h", y=1.08, x=0),
        xaxis=dict(range=[0, 168], tickvals=[i * 24 + 12 for i in range(7)], ticktext=DAYS,
                   showgrid=False, tickfont=dict(color=TEXT_SECONDARY)),
        yaxis=dict(categoryorder="array", categoryarray=names, tickfont=dict(color=TEXT_PRIMARY)),
        shapes=[dict(type="line", x0=i * 24, x1=i * 24, y0=0, y1=1, yref="paper",
                     line=dict(color="#e6e8ec", width=1)) for i in range(1, 7)],
        bargap=0.35, font=dict(family="Inter, Segoe UI, sans-serif"),
        hoverlabel=dict(bgcolor="#ffffff", font_color=TEXT_PRIMARY))
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})

with t3:
    emps = sorted(r.employees, key=lambda e: e.hours)
    fig = go.Figure()
    fig.add_bar(y=[e.name for e in emps], x=[e.hours for e in emps], orientation="h", name="Scheduled hours",
                marker_color="#257de0", hovertemplate="<b>%{y}</b><br>%{x:g} h scheduled<extra></extra>")
    fig.add_scatter(y=[e.name for e in emps], x=[e.min_hours for e in emps], mode="markers", name="Minimum hours",
                    marker=dict(symbol="line-ns-open", size=18, line=dict(width=3, color="#191919")),
                    hovertemplate="<b>%{y}</b><br>Minimum %{x:g} h<extra></extra>")
    fig.add_scatter(y=[e.name for e in emps], x=[e.max_hours for e in emps], mode="markers", name="Maximum hours",
                    marker=dict(symbol="line-ns-open", size=18, line=dict(width=3, color="#9aa0a6")),
                    hovertemplate="<b>%{y}</b><br>Maximum %{x:g} h<extra></extra>")
    fig.update_layout(template="plotly_white", height=110 + 32 * len(emps), margin=dict(l=10, r=10, t=40, b=10),
                      legend=dict(orientation="h", y=1.08, x=0), bargap=0.4,
                      xaxis=dict(title=None, ticksuffix="h", gridcolor="#eef0f3", tickfont=dict(color=TEXT_SECONDARY)),
                      font=dict(family="Inter, Segoe UI, sans-serif"), hoverlabel=dict(bgcolor="#ffffff"))
    st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})
    st.dataframe(pd.DataFrame([{
        "Employee": e.name, "Roles": ", ".join(e.roles), "Shifts": e.shifts, "Hours": e.hours,
        "Min": e.min_hours, "Max": e.max_hours, "Cost": f"{CURRENCY}{e.cost:,.2f}",
        "Preferred shifts": e.preferred_hits,
        "Flag": "Below minimum" if e.below_min else ("Near max" if e.near_max else "")} for e in r.employees]),
        hide_index=True, use_container_width=True)

with t4:
    if r.unfilled:
        st.dataframe(pd.DataFrame([{"Day": u.day, "Shift": u.shift_name,
                                    "Time": f"{fmt_time(u.start)}-{fmt_time(u.end)}", "Role": u.role,
                                    "Why it couldn't be filled": u.reason} for u in r.unfilled]),
                     hide_index=True, use_container_width=True)
    else:
        st.success("Every required shift is staffed.")

st.markdown('<div class="sw-section">4 · AI scheduling insights</div>', unsafe_allow_html=True)
if st.session_state.get("insights_notice"):
    st.warning(st.session_state.insights_notice)
with st.container(border=True):
    st.caption(f"Generated by Gemini (`{model_name()}`) from the schedule results"
               if st.session_state.insights_method == "ai" else "Generated from the schedule results (rule-based mode)")
    st.markdown(st.session_state.insights)

st.markdown('<div class="sw-section">5 · Confluent Streaming Agent recommendations</div>', unsafe_allow_html=True)
with st.container(border=True):
    st.caption("Each `coverage_gap_detected` event is processed in Confluent Cloud for Apache Flink: "
               "`open_shift_alerts` → Streaming Agent `staffing_agent` (Gemini) → topic `staffing_recommendations`. "
               "See `confluent/flink/`.")
    if publisher.mode != "kafka":
        st.info("Connect Confluent Cloud (see README) to receive real-time recommendations from the Streaming Agent.")
    elif not r.unfilled:
        st.success("No open shifts in this run, so the agent has nothing to recommend.")
    else:
        if st.button("📥 Fetch agent recommendations"):
            with st.spinner("Reading staffing_recommendations from Confluent…"):
                st.session_state.agent_recommendations = publisher.fetch_recommendations(
                    st.session_state.run_id, st.session_state.run_started_ms)
        recs = st.session_state.get("agent_recommendations")
        if recs is None:
            st.caption(f"{len(r.unfilled)} open shift(s) were streamed to the agent. Click to fetch its answers.")
        elif not recs:
            st.warning("No recommendations yet for this run. The Flink statements may still be starting, "
                       "or haven't been deployed (see `confluent/flink/`). Try again in a few seconds.")
        else:
            for rec in sorted(recs, key=lambda x: (DAYS.index(x.get("shift_day", "Mon")) if x.get("shift_day") in DAYS else 9)):
                st.markdown(f"**{rec.get('shift_day')} {rec.get('shift_name')} · {rec.get('role')}** "
                            f"({rec.get('status', '')})")
                st.markdown(rec.get("recommendation") or "_(empty response)_")

with st.expander(f"📡 Event stream ({len(publisher.events)} events · "
                 f"{'Confluent Kafka' if publisher.mode == 'kafka' else 'local mode'})"):
    st.dataframe(pd.DataFrame([{"Time (UTC)": e.timestamp, "Event": e.event_type, "Run": e.run_id,
                                "Delivery": e.delivery} for e in reversed(publisher.events)]),
                 hide_index=True, use_container_width=True)
