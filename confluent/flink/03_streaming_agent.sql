-- Step 3: Confluent Streaming Agent that recommends how to fill every open shift, in real time.
-- Pipeline: open_shift_alerts → AI_RUN_AGENT('staffing_agent', …) → topic `staffing_recommendations`
-- The ShiftWise app reads `staffing_recommendations` back and shows it in section 5 of the dashboard.
--
-- Prerequisites: a Flink compute pool in the same environment/cloud/region as the connection,
-- and a Google AI (Gemini) API key. Replace <GEMINI_API_KEY> before running. Never commit the real key.

-- 3a. Connection to Google AI (Gemini)
CREATE CONNECTION gemini_connection
WITH (
    'type'     = 'googleai',
    'endpoint' = 'https://generativelanguage.googleapis.com',
    'api-key'  = '<GEMINI_API_KEY>'
);

-- 3b. Model backed by that connection.
--     NOTE: Confluent's CREATE MODEL docs list Google AI as a provider but show no Google AI example;
--     the property names below follow the documented `<provider>.connection` pattern. Verify in the
--     Flink workspace. Alternative without your own key (Confluent-managed model, region permitting):
--       WITH ('provider' = 'confluent', 'task' = 'text_generation', 'confluent.model' = 'google.gemini-3.5-flash')
CREATE MODEL gemini_scheduling_model
INPUT (prompt STRING)
OUTPUT (response STRING)
WITH (
    'provider'            = 'googleai',
    'task'                = 'text_generation',
    'googleai.connection' = 'gemini_connection'
);

-- 3c. The Streaming Agent
CREATE AGENT staffing_agent
USING MODEL gemini_scheduling_model
USING PROMPT 'You are a restaurant staffing assistant. You receive one open shift that the scheduler could not fill, the reason, and the qualified staff with why each is blocked and their scheduled hours versus their weekly maximum. Recommend, in at most 4 short bullet points, the most practical ways to cover the shift: which named people to ask first (prefer those with spare hours who are only blocked by being scheduled elsewhere that day or by availability), whether to rebalance an existing shift, or whether external cover is needed. Use only the people and numbers given; never invent staff.'
COMMENT 'ShiftWise AI: real-time recommendations for open shifts'
WITH ('max_iterations' = '3');

-- 3d. Run the agent on every open shift, continuously, and write results to a topic.
CREATE TABLE staffing_recommendations
WITH ('value.format' = 'json-registry')
AS SELECT
    o.alert_id,
    o.run_id,
    o.shift_day,
    o.shift_name,
    o.role,
    a.status,
    a.response AS recommendation
FROM open_shift_alerts AS o,
LATERAL TABLE(
    AI_RUN_AGENT(
        'staffing_agent',
        CONCAT(
            'Open shift: ', COALESCE(o.shift_day, '?'), ' ', COALESCE(o.shift_name, '?'),
            ' (', COALESCE(o.shift_time, '?'), '), role: ', COALESCE(o.role, '?'), '. ',
            'Why unfilled: ', COALESCE(o.reason, 'unknown'), ' ',
            'Qualified staff: ', COALESCE(o.candidates, '[]')
        ),
        o.alert_id
    )
) AS a(status, response);
