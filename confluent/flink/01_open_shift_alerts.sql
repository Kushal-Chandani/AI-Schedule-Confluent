-- ShiftWise AI · Confluent Cloud for Apache Flink
-- Step 1: turn coverage-gap events into a typed, continuously updated table of open shifts.
-- Source: topic `employee-scheduling-events` (JSON Schema registered by the app as
--         `employee-scheduling-events-value`; Flink infers the table from it).
-- Sink:   new topic `open_shift_alerts` (JSON Schema in Schema Registry).

CREATE TABLE open_shift_alerts
WITH ('value.format' = 'json-registry')
AS SELECT
    event_id                                   AS alert_id,
    run_id,
    JSON_VALUE(payload, '$.day')               AS shift_day,
    JSON_VALUE(payload, '$.shift_name')        AS shift_name,
    JSON_VALUE(payload, '$.time')              AS shift_time,
    JSON_VALUE(payload, '$.role')              AS role,
    JSON_VALUE(payload, '$.reason')            AS reason,
    JSON_QUERY(payload, '$.candidates')        AS candidates,
    $rowtime                                   AS detected_at
FROM `employee-scheduling-events`
WHERE event_type = 'coverage_gap_detected';
