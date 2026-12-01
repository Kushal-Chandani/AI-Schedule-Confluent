# ShiftWise AI

**Your AI employee scheduling assistant**, built for restaurants and other shift-based teams.

Give ShiftWise your team (roles, pay rates, min/max weekly hours, availability, shift preferences), the
staffing you need for each shift, and approved time off. It builds a weekly roster that never breaks a hard
rule, explains every decision, shows which shifts can't be covered and why, and lets you adjust the plan in
plain English:

> *"Maria is off on Thursday. We need 2 more servers Friday dinner. Noah max 16 hours."*

- Works out of the box with sample data: no API key and no Kafka cluster needed.
- With a `GEMINI_API_KEY`, Google Gemini interprets free-text requests (JSON-schema output, validated) and
  writes the insights report. Without one, a rule-based parser handles common phrasings.
- With Confluent credentials, scheduling events are published (JSON Schema via Schema Registry) to
  `employee-scheduling-events`. Flink SQL and a **Confluent Streaming Agent** turn every open shift into a
  staffing recommendation, which the app shows in real time.

---

## Quick start

Requires Python 3.11+.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate     macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # optional: add GEMINI_API_KEY / Confluent credentials
streamlit run app.py
```

The app opens with a sample 15-person restaurant team and generates a schedule immediately.

```bash
python -m pytest -q          # or: python tests/test_scheduler.py
```

---

## How to use it

1. **Team & staffing needs.** Edit the three tables in place, or replace them with CSV uploads (download the
   samples from the sidebar to see the format).
   - *Employees:* `name, roles, hourly_rate, max_hours, min_hours, preferred_shifts, Mon … Sun`.
     Roles and preferences are `;`-separated. Each day is `09:00-17:00`, `any` or `off`. Overnight windows
     like `22:00-06:00` work.
   - *Shift requirements:* `day, shift_name, start, end, role, headcount`.
   - *Time off:* `employee, day, reason`.
2. **Ask the assistant.** Type a change and click **Apply & reschedule**. Supported requests:
   time off, availability windows, extra or fewer staff for a shift, weekly hour caps, and shift preferences.
   Anything it can't map to an edit is shown as *not understood* and never guessed.
3. **Review the schedule.** KPIs, a weekly roster grid, a timeline, staff hours vs. min/max, coverage gaps
   with reasons, and a per-assignment "why" table. Download the roster or the assignments as CSV.

## Scheduling engine

**Hard rules.** These are never broken, and an independent validator re-checks every generated schedule:

- the employee holds the required role
- the shift lies inside their availability that day
- no approved time off
- at most one shift per day
- weekly hours ≤ max hours
- a minimum rest period between shifts (configurable, default 10h)

**Soft goals (scored).** Bring everyone up to their contracted minimum hours, spread hours fairly, honour
shift preferences, keep labour cost down, and keep multi-skilled staff free for hard-to-cover roles.

**Algorithm.** Requirements are expanded into single-person slots and filled hardest-first (fewest eligible
people), choosing the best-scoring eligible employee. A repair pass then closes gaps: it moves someone into
an open slot when a free colleague can take over their original shift. Results are deterministic.

**Unfilled shifts** are reported with the reason, e.g. *"All 8 qualified server(s) are blocked:
4 already scheduled that day, 3 at max hours, 1 not available."*

With the sample data: 62 of 65 slots are filled (95.4%), with 0 rule violations.

---

## Configuration

Secrets come from `.env` (local) or Streamlit secrets (cloud). `.env` and `.streamlit/secrets.toml` are
git-ignored.

| Variable | Purpose |
|---|---|
| `GEMINI_API_KEY` | Enables Gemini request understanding + AI-written insights. Get one at https://aistudio.google.com/apikey |
| `GEMINI_MODEL` | Defaults to `gemini-3.8-flash` |
| `CONFLUENT_BOOTSTRAP_SERVERS` | e.g. `pkc-xxxxx.eu-central-1.aws.confluent.cloud:9092` |
| `CONFLUENT_API_KEY` / `CONFLUENT_API_SECRET` | Confluent Cloud cluster API key (SASL/PLAIN over SSL) |
| `KAFKA_TOPIC` | Defaults to `employee-scheduling-events` |
| `KAFKA_SECURITY_PROTOCOL` | `SASL_SSL` (default with an API key) or `PLAINTEXT` for a local broker |
| `SCHEMA_REGISTRY_URL` / `SCHEMA_REGISTRY_API_KEY` / `SCHEMA_REGISTRY_API_SECRET` | Registers the event JSON Schema (needed for Flink) |
| `RECOMMENDATIONS_TOPIC` | Streaming Agent output topic, default `staffing_recommendations` |

If Gemini is unreachable or returns invalid output, the app falls back to the rule-based parser and shows a
notice.

### Confluent Cloud: events, Schema Registry, Flink and a Streaming Agent

```
ShiftWise app ──produce (JSON Schema)──▶ employee-scheduling-events
                                              │  Flink SQL (01)
                                              ▼
                                        open_shift_alerts ──(02)──▶ open_shifts_by_role_hourly
                                              │  Streaming Agent `staffing_agent` (Gemini) via AI_RUN_AGENT (03)
                                              ▼
ShiftWise app ◀──consume───────────── staffing_recommendations
```

1. **Cluster & topic.** In [Confluent Cloud](https://confluent.cloud), create an environment, a cluster and the
   topic `employee-scheduling-events`. Create a cluster API key.
2. **Schema Registry.** Under *Environment → Schema Registry*, copy the endpoint and create a Schema Registry API key.
   The app registers `confluent/schemas/employee-scheduling-event.schema.json` as subject
   `employee-scheduling-events-value` on first publish.
3. **`.env`.** Fill in `CONFLUENT_BOOTSTRAP_SERVERS`, `CONFLUENT_API_KEY`, `CONFLUENT_API_SECRET`,
   `SCHEMA_REGISTRY_URL`, `SCHEMA_REGISTRY_API_KEY` and `SCHEMA_REGISTRY_API_SECRET`. Restart the app and
   generate a schedule so events (and the schema) exist.
4. **Flink.** Create a Flink compute pool in the same region, open a SQL workspace, and run in order:
   - `confluent/flink/01_open_shift_alerts.sql`: a typed table of open shifts from `coverage_gap_detected` events
   - `confluent/flink/02_open_shifts_by_role.sql`: hourly open-shift counts per role (optional analytics)
   - `confluent/flink/03_streaming_agent.sql`: Gemini connection, model, the **`staffing_agent` Streaming Agent**,
     and a continuous `AI_RUN_AGENT` query writing to `staffing_recommendations`. Put your Gemini key in the
     `CREATE CONNECTION` statement first. Confluent's docs show no Google AI `CREATE MODEL` example, so check
     that statement in the workspace. The file includes a Confluent-managed Gemini alternative.
5. **See it in the app.** Generate a schedule, then in **5 · Confluent Streaming Agent recommendations** click
   **Fetch agent recommendations**.
6. Optional: tail the raw events with `python scripts/consume_events.py --from-beginning`.

**Event schema** (`employee-scheduling-events-value`, JSON Schema): `event_id`, `event_type` (enum of the 7
types), `run_id` (also the message key), `event_time` (ISO-8601), `source`, and `payload` (event-specific JSON
serialized as a string, read in Flink with `JSON_VALUE` / `JSON_QUERY`). The Kafka record timestamp is
available in Flink as `$rowtime`.

**Event types:** `schedule_inputs_loaded`, `change_request_received`, `change_request_parsed`,
`schedule_generated`, `coverage_gap_detected` (with the qualified staff and why each is blocked),
`overtime_risk_detected`, `schedule_exported`.

## Deploy on Streamlit Community Cloud

1. Push the repo to GitHub (never commit `.env`).
2. https://share.streamlit.io → **Create app** → main file `app.py`, Python 3.11 or 3.12.
3. **Advanced settings → Secrets**: paste `.streamlit/secrets.toml.example` with your values.
4. Click **Deploy**.

## Architecture

```
app.py (Streamlit UI only)
 ├─ services/data_loader.py      tables/CSV → validated Pydantic models
 ├─ services/scheduler.py        constraint-based scheduler + independent validator
 ├─ services/request_parser.py   plain English → structured edits (Gemini or rules) → updated tables
 ├─ services/insights_generator.py  grounded report (rules, optionally phrased by Gemini)
 ├─ services/llm.py              Gemini client helpers + error handling
 └─ services/kafka_service.py    producer (Schema Registry JSON Schema) + agent-results consumer, local fallback
confluent/schemas/               event JSON Schema
confluent/flink/                 Flink SQL: open_shift_alerts, hourly aggregation, Streaming Agent
models/schemas.py                Employee, ShiftRequirement, TimeOff, Assignment, ScheduleResult, ScheduleChange
utils/time_utils.py              day/time parsing (incl. overnight windows)
utils/config.py                  .env / st.secrets lookup
sample_data/                     employees.csv, shift_requirements.csv, time_off.csv
tests/test_scheduler.py          scheduler, assistant, Gemini and Kafka paths
```
