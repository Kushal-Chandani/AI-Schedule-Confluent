"""Verification of the scheduler, request assistant, AI layer and Kafka integration.

Run with:  python -m pytest -q      (or)      python tests/test_scheduler.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from models.schemas import Assignment, Employee, ShiftRequirement, TimeOff  # noqa: E402
from services.data_loader import (EMPLOYEE_COLUMNS, REQUIREMENT_COLUMNS, TIME_OFF_COLUMNS,  # noqa: E402
                                  build_inputs, load_sample)
from services.insights_generator import build_rule_based_insights  # noqa: E402
from services.request_parser import apply_changes, parse_request_rule_based  # noqa: E402
from services.scheduler import generate_schedule, validate_schedule  # noqa: E402
from utils.time_utils import find_days, parse_window  # noqa: E402


def _samples():
    return (load_sample("employees.csv", EMPLOYEE_COLUMNS), load_sample("shift_requirements.csv", REQUIREMENT_COLUMNS),
            load_sample("time_off.csv", TIME_OFF_COLUMNS))


def _schedule(emp, req, off, rest=10):
    inp = build_inputs(emp, req, off)
    assert inp.errors == []
    return inp, generate_schedule(inp.employees, inp.requirements, inp.time_off, min_rest_hours=rest)


def _emp(name, roles, max_h=40, min_h=0, rate=15, avail="any", prefs=()):
    return Employee(name=name, roles=roles, hourly_rate=rate, max_hours=max_h, min_hours=min_h,
                    preferred_shifts=list(prefs), availability={d: parse_window(avail) for d in
                                                                ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]})


def _req(day, role, start=600, end=960, n=1, name="Lunch"):
    return ShiftRequirement(day=day, shift_name=name, start=start, end=end, role=role, headcount=n)


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

def test_sample_schedule_is_valid_and_mostly_covered():
    inp, r = _schedule(*_samples())
    assert (len(inp.employees), r.required_slots) == (15, 65)
    assert r.violations == []
    assert r.filled_slots == 62 and r.coverage_pct == 95.4
    assert {(u.day, u.shift_name, u.role) for u in r.unfilled} == {("Fri", "Dinner", "Server"), ("Sun", "Lunch", "Server")}
    assert r.total_hours == sum(a.hours for a in r.assignments)
    assert round(r.total_cost, 2) == round(sum(a.cost for a in r.assignments), 2)
    # time off respected
    assert not any(a.employee == "Emma Dubois" and a.day == "Sat" for a in r.assignments)
    assert not any(a.employee == "Tom Becker" and a.day == "Wed" for a in r.assignments)
    # independent re-check from scratch
    assert validate_schedule(r.assignments, inp.employees, inp.time_off, 10) == []
    report = build_rule_based_insights(r)
    assert "95.4% coverage" in report and "Coverage gaps (3)" in report


def test_deterministic():
    _, a = _schedule(*_samples())
    _, b = _schedule(*_samples())
    assert [x.model_dump() for x in a.assignments] == [x.model_dump() for x in b.assignments]


def test_hard_rules_role_availability_max_hours():
    emps = [_emp("Ann", ["Server"], max_h=12), _emp("Bob", ["Cook"], avail="16:00-23:00")]
    reqs = [_req(d, "Server") for d in ["Mon", "Tue", "Wed"]] + [_req("Mon", "Cook")]
    r = generate_schedule(emps, reqs, [])
    assert r.violations == []
    assert sum(a.hours for a in r.assignments if a.employee == "Ann") == 12   # 2 x 6h, then capped
    cook_gap = next(u for u in r.unfilled if u.role == "Cook")
    assert "not available" in cook_gap.reason                               # Bob only works evenings
    assert len(r.unfilled) == 2


def test_rest_rule_blocks_close_then_open():
    emps = [_emp("Ann", ["Server"])]
    reqs = [_req("Mon", "Server", 16 * 60, 23 * 60, name="Dinner"), _req("Tue", "Server", 7 * 60, 12 * 60, name="Breakfast")]
    r = generate_schedule(emps, reqs, [], min_rest_hours=10)  # 23:00 -> 07:00 is only 8h
    assert r.filled_slots == 1 and "insufficient rest" in r.unfilled[0].reason
    assert generate_schedule(emps, reqs, [], min_rest_hours=8).filled_slots == 2


def test_overnight_shift_and_missing_role():
    emps = [_emp("Night", ["Security"], avail="20:00-08:00")]
    reqs = [_req("Fri", "Security", 22 * 60, 30 * 60, name="Night"), _req("Fri", "Sommelier")]
    r = generate_schedule(emps, reqs, [])
    assert r.filled_slots == 1 and r.assignments[0].hours == 8
    assert "No employee has the role 'Sommelier'" in r.unfilled[0].reason
    assert r.warnings == ["No employee is qualified as 'Sommelier'."]


def test_minimum_hours_prioritised_and_repair_swap():
    # Cara can only do Server; Dan can do Server or Bar. Greedy fills hardest first; the repair pass
    # must still find a full solution.
    emps = [_emp("Cara", ["Server"]), _emp("Dan", ["Server", "Bartender"])]
    reqs = [_req("Mon", "Server"), _req("Mon", "Bartender")]
    r = generate_schedule(emps, reqs, [])
    assert r.coverage_pct == 100 and r.violations == []
    assert {(a.employee, a.role) for a in r.assignments} == {("Cara", "Server"), ("Dan", "Bartender")}


def test_validator_catches_violations():
    emps = [_emp("Ann", ["Server"], max_h=6)]
    bad = [Assignment(employee="Ann", day="Mon", shift_name="Lunch", role="Cook", start=600, end=960, hours=6, cost=90),
           Assignment(employee="Ann", day="Mon", shift_name="Dinner", role="Server", start=1020, end=1380, hours=6, cost=90)]
    v = validate_schedule(bad, emps, [TimeOff(employee="Ann", day="Mon")], 10)
    text = " ".join(v)
    for needle in ["not qualified", "time off", "exceeds max hours", "2 shifts on Mon", "rest"]:
        assert needle in text


# ---------------------------------------------------------------------------
# Assistant (rule-based parsing + applying changes)
# ---------------------------------------------------------------------------

def test_find_days():
    assert find_days("off this weekend") == ["Sat", "Sun"]
    assert find_days("Monday and wed") == ["Mon", "Wed"]


def test_rule_based_requests_and_apply():
    emp, req, off = _samples()
    text = ("Maria is off on Thursday. Need 2 more servers Friday dinner. Noah max 16 hours. "
            "Chloe prefers dinner. Ben only 10:00-16:00 on Tuesday. Please water the plants")
    changes, rest = parse_request_rule_based(text, emp, req)
    assert [c.action for c in changes] == ["time_off", "add_shift_requirement", "set_max_hours", "add_preference",
                                           "set_availability"]
    assert rest == "Please water the plants"
    emp2, req2, off2, applied, rejected = apply_changes(changes, emp, req, off)
    assert rejected == [] and len(applied) == 5
    assert ((off2["employee"] == "Maria Rossi") & (off2["day"] == "Thu")).any()
    fri = req2[(req2["day"] == "Fri") & (req2["shift_name"] == "Dinner") & (req2["role"] == "Server")]
    assert fri["headcount"].iloc[0] == "5"
    row = emp2.set_index("name")
    assert row.at["Noah Schmidt", "max_hours"] == "16" and row.at["Ben Carter", "Tue"] == "10:00-16:00"
    assert "Dinner" in row.at["Chloe Nguyen", "preferred_shifts"]
    # rescheduling honours the new constraints
    _, r = _schedule(emp2, req2, off2)
    assert r.violations == []
    assert not any(a.employee == "Maria Rossi" and a.day == "Thu" for a in r.assignments)
    assert sum(a.hours for a in r.assignments if a.employee == "Noah Schmidt") <= 16


def test_rule_based_does_not_match_common_words_to_names():
    emp, req, _ = _samples()
    changes, rest = parse_request_rule_based("Need to plan more", emp, req)
    assert changes == [] and rest == "Need to plan more"


def test_apply_rejects_unknown_employee():
    from models.schemas import ScheduleChange
    emp, req, off = _samples()
    _, _, _, applied, rejected = apply_changes([ScheduleChange(action="time_off", employee="Zed", day="Mon")],
                                               emp, req, off)
    assert applied == [] and "unknown employee" in rejected[0]


# ---------------------------------------------------------------------------
# Gemini + Kafka integration paths (fakes, no network)
# ---------------------------------------------------------------------------

def test_gemini_request_parsing_and_fallback():
    from google import genai
    from google.genai import errors
    from services import request_parser

    emp, req, _ = _samples()
    payload = {"changes": [{"action": "time_off", "employee": "Maria Rossi", "day": "Sat", "start": None, "end": None,
                            "shift_name": None, "role": None, "headcount": None, "hours": None, "reason": "wedding"}],
               "not_understood": None}
    calls = []

    def fake(fail):
        class Models:
            def generate_content(self, model, contents, config):
                calls.append((model, config))
                if fail:
                    raise errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "q"}})
                return NS(prompt_feedback=None, candidates=[NS(finish_reason="STOP")], text=json.dumps(payload))
        return lambda **kw: NS(models=Models())

    real, old = genai.Client, os.environ.get("GEMINI_API_KEY")
    try:
        os.environ["GEMINI_API_KEY"] = "test"
        genai.Client = fake(False)
        changes, rest, method, notice = request_parser.parse_request("Maria has a wedding Saturday", emp, req)
        assert method == "ai" and notice is None and changes[0].employee == "Maria Rossi" and changes[0].day == "Sat"
        model, config = calls[0]
        assert model == "gemini-3.8-flash" and config.response_json_schema == request_parser.CHANGE_SCHEMA
        genai.Client = fake(True)
        changes, rest, method, notice = request_parser.parse_request("Maria is off on Saturday", emp, req)
        assert method == "rule-based" and "rate limit" in notice and changes[0].day == "Sat"
    finally:
        genai.Client = real
        os.environ.pop("GEMINI_API_KEY", None) if old is None else os.environ.__setitem__("GEMINI_API_KEY", old)


def test_kafka_publisher_with_fake_producer():
    import confluent_kafka
    from services import kafka_service

    sent = []

    class _Msg:
        def partition(self): return 0
        def offset(self): return 7

    class FakeProducer:
        def __init__(self, conf): self.conf, self.cbs = conf, []
        def list_topics(self, timeout=None):
            return NS(topics={kafka_service.DEFAULT_TOPIC: object()})
        def produce(self, topic, key, value, headers, on_delivery):
            sent.append((topic, json.loads(value))); self.cbs.append(on_delivery)
        def poll(self, _): return 0
        def flush(self, _=None):
            for cb in self.cbs: cb(None, _Msg())
            self.cbs.clear(); return 0

    env = {"CONFLUENT_BOOTSTRAP_SERVERS": "pkc:9092", "CONFLUENT_API_KEY": "k", "CONFLUENT_API_SECRET": "s"}
    old = {k: os.environ.get(k) for k in env}
    real = confluent_kafka.Producer
    try:
        os.environ.update(env)
        confluent_kafka.Producer = FakeProducer
        pub = kafka_service.EventPublisher.from_settings()
        assert pub.mode == "kafka" and pub._producer.conf["security.protocol"] == "SASL_SSL"
        run = pub.new_run_id()
        for et in kafka_service.EVENT_TYPES:
            pub.publish(et, run, {"ok": True})
        pub.flush()
    finally:
        confluent_kafka.Producer = real
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    assert [m["event_type"] for _, m in sent] == list(kafka_service.EVENT_TYPES)
    assert all(t == "employee-scheduling-events" for t, _ in sent)
    assert all(e.delivery.startswith("delivered") for e in pub.events)


def test_schema_registry_serialization_matches_registered_schema():
    """Events serialize against the JSON Schema via Schema Registry (in-memory mock) and decode back."""
    from services import kafka_service

    old = os.environ.get("SCHEMA_REGISTRY_URL")
    try:
        os.environ["SCHEMA_REGISTRY_URL"] = "mock://shiftwise-test"
        pub = kafka_service.EventPublisher(mode="kafka")
        pub._init_schema_registry()
        assert pub._serializer is not None, pub.schema_status
        rec = kafka_service.EventRecord("e1", "coverage_gap_detected", "run1", "2026-12-01T10:00:00.000+00:00",
                                        {"day": "Fri", "role": "Server", "candidates": ["Mia Wong (at max hours)"]})
        wire = pub._serialize(rec.to_message())
        assert wire[:1] == b"\x00"                                   # Schema Registry wire format
        decoded = kafka_service.decode_registry_json(wire)
        assert decoded["event_type"] == "coverage_gap_detected"
        assert json.loads(decoded["payload"])["candidates"] == ["Mia Wong (at max hours)"]
        # The schema rejects malformed events
        bad = {**rec.to_message(), "event_type": "not_a_real_event"}
        try:
            pub._serialize(bad)
            raise AssertionError("schema validation should have failed")
        except AssertionError:
            raise
        except Exception:
            pass
    finally:
        os.environ.pop("SCHEMA_REGISTRY_URL", None) if old is None else os.environ.__setitem__("SCHEMA_REGISTRY_URL", old)


def test_gap_payload_has_agent_context():
    _, r = _schedule(*_samples())
    gap = next(u for u in r.unfilled if u.day == "Sun")
    assert gap.candidates and all("h of" in c for c in gap.candidates)
    assert any("Mia Wong" in c for c in gap.candidates)


def test_flink_sql_files_reference_consistent_names():
    sql = {p.name: p.read_text(encoding="utf-8") for p in (ROOT / "confluent" / "flink").glob("*.sql")}
    assert "FROM `employee-scheduling-events`" in sql["01_open_shift_alerts.sql"]
    agent = sql["03_streaming_agent.sql"]
    for needle in ["CREATE CONNECTION gemini_connection", "CREATE MODEL gemini_scheduling_model",
                   "CREATE AGENT staffing_agent", "AI_RUN_AGENT(", "'staffing_agent'", "AS a(status, response)",
                   "CREATE TABLE staffing_recommendations"]:
        assert needle in agent, needle
    # columns the app reads back from staffing_recommendations
    for col in ["alert_id", "run_id", "shift_day", "shift_name", "role", "status", "recommendation"]:
        assert col in agent
    schema = json.loads((ROOT / "confluent" / "schemas" / "employee-scheduling-event.schema.json").read_text())
    from services.kafka_service import EVENT_TYPES
    assert schema["properties"]["event_type"]["enum"] == list(EVENT_TYPES)


def test_fetch_agent_recommendations_with_fake_consumer():
    import confluent_kafka
    from services import kafka_service

    rows = [{"alert_id": "a1", "run_id": "run1", "shift_day": "Fri", "shift_name": "Dinner", "role": "Server",
             "status": "SUCCESS", "recommendation": "Ask Mia Wong first."},
            {"alert_id": "zz", "run_id": "other-run", "shift_day": "Mon", "shift_name": "Lunch", "role": "Cook",
             "status": "SUCCESS", "recommendation": "ignore"}]
    msgs = [NS(error=lambda: None, value=lambda r=r: bytes([0, 0, 0, 0, 7]) + json.dumps(r).encode()) for r in rows]
    seen = {}

    class FakeConsumer:
        def __init__(self, conf): seen["conf"] = conf
        def list_topics(self, topic, timeout=None):
            return NS(topics={topic: NS(error=None, partitions={0: None})})
        def offsets_for_times(self, parts, timeout=None):
            seen["since"] = parts[0].offset; return parts
        def assign(self, parts): pass
        def poll(self, _): return msgs.pop(0) if msgs else None
        def close(self): pass

    real = confluent_kafka.Consumer
    try:
        confluent_kafka.Consumer = FakeConsumer
        pub = kafka_service.EventPublisher(mode="kafka", _conf={"bootstrap.servers": "x", "acks": "all"})
        recs = pub.fetch_recommendations("run1", since_ms=1234, timeout=1.5)
    finally:
        confluent_kafka.Consumer = real
    assert [r["recommendation"] for r in recs] == ["Ask Mia Wong first."]
    assert seen["since"] == 1234 and "acks" not in seen["conf"]


if __name__ == "__main__":
    fns = [v for k, v in dict(globals()).items() if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"\nAll {len(fns)} tests passed.")
