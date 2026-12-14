
CREATE TABLE IF NOT EXISTS spans (
    trace_id BLOB NOT NULL,
    span_id BLOB NOT NULL,
    parent_span_id BLOB,
    name TEXT,
    kind INTEGER,
    start_ns INTEGER,
    end_ns INTEGER,
    status INTEGER,
    service_name TEXT,
    scope_name TEXT,
    session_id TEXT,
    semantic_kind TEXT,
    operation_name TEXT,
    model TEXT,
    tokens_in INTEGER,
    tokens_out INTEGER,
    cost REAL,
    error INTEGER,
    attributes TEXT,
    resource TEXT,
    received_at INTEGER,
    PRIMARY KEY (trace_id, span_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS span_content (
    trace_id BLOB NOT NULL,
    span_id BLOB NOT NULL,
    content TEXT,
    content_bytes INTEGER,
    PRIMARY KEY (trace_id, span_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_spans_trace_start ON spans (trace_id, start_ns);
CREATE INDEX IF NOT EXISTS idx_spans_session ON spans (session_id, start_ns)
    WHERE session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_spans_start ON spans (start_ns);
CREATE INDEX IF NOT EXISTS idx_spans_service ON spans (service_name, start_ns);

CREATE VIEW IF NOT EXISTS trace_summary AS
WITH trace_agg AS (
    SELECT
        trace_id,
        MIN(start_ns) AS start_ns,
        MAX(end_ns) AS end_ns,
        COUNT(*) AS span_count,
        COALESCE(SUM(CASE WHEN error THEN 1 ELSE 0 END), 0) AS error_count,
        SUM(tokens_in) AS tokens_in,
        SUM(tokens_out) AS tokens_out,
        SUM(cost) AS cost
    FROM spans
    GROUP BY trace_id
),
roots AS (
    SELECT
        s.trace_id,
        s.name,
        s.service_name,
        s.session_id,
        s.semantic_kind,
        ROW_NUMBER() OVER (
            PARTITION BY s.trace_id ORDER BY s.start_ns, s.span_id
        ) AS rn
    FROM spans s
    WHERE NOT EXISTS (
        SELECT 1 FROM spans p
        WHERE p.trace_id = s.trace_id AND p.span_id = s.parent_span_id
    )
)
SELECT
    a.trace_id,
    r.name AS root_name,
    r.service_name AS service_name,
    r.session_id AS session_id,
    r.semantic_kind AS root_semantic_kind,
    a.start_ns,
    a.end_ns,
    a.end_ns - a.start_ns AS duration_ns,
    a.span_count,
    a.error_count,
    a.tokens_in,
    a.tokens_out,
    a.cost
FROM trace_agg a
LEFT JOIN roots r ON r.trace_id = a.trace_id AND r.rn = 1;

CREATE VIEW IF NOT EXISTS session_summary AS
SELECT
    session_id,
    COUNT(DISTINCT trace_id) AS trace_count,
    COUNT(*) AS span_count,
    MIN(start_ns) AS start_ns,
    MAX(end_ns) AS end_ns,
    COALESCE(SUM(CASE WHEN error THEN 1 ELSE 0 END), 0) AS error_count
FROM spans
WHERE session_id IS NOT NULL
GROUP BY session_id;
