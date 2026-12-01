-- Step 2 (analytics): open shifts per role in 1-hour tumbling windows, e.g. to alert when
-- a role keeps coming up short across scheduling runs.

CREATE TABLE open_shifts_by_role_hourly
WITH ('value.format' = 'json-registry')
AS SELECT
    window_start,
    window_end,
    role,
    COUNT(*)                   AS open_shifts,
    COUNT(DISTINCT run_id)     AS scheduling_runs
FROM TABLE(
    TUMBLE(TABLE open_shift_alerts, DESCRIPTOR($rowtime), INTERVAL '1' HOUR))
GROUP BY window_start, window_end, role;
