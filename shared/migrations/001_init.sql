BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS incidents (
    event_id TEXT PRIMARY KEY NOT NULL,
    timestamp TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('gauge_cv', 'safety_cv')),
    camera_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    status TEXT NOT NULL CHECK (status IN ('new', 'ack', 'resolved', 'false_positive')),
    confidence REAL CHECK (confidence BETWEEN 0 AND 1),
    crop_path TEXT,
    payload TEXT NOT NULL CHECK (json_valid(payload) AND json_type(payload) = 'object')
);

CREATE INDEX IF NOT EXISTS incidents_timestamp_idx ON incidents (timestamp DESC);
CREATE INDEX IF NOT EXISTS incidents_source_idx ON incidents (source);
CREATE INDEX IF NOT EXISTS incidents_status_idx ON incidents (status);
CREATE INDEX IF NOT EXISTS incidents_camera_id_idx ON incidents (camera_id);

CREATE TABLE IF NOT EXISTS operator_notes (
    note_id INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES incidents (event_id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    status TEXT CHECK (status IN ('ack', 'resolved', 'false_positive')),
    body TEXT,
    CHECK (status IS NOT NULL OR (body IS NOT NULL AND length(trim(body)) > 0)),
    CHECK (status IS NOT 'false_positive' OR (body IS NOT NULL AND length(trim(body)) > 0))
);

CREATE INDEX IF NOT EXISTS operator_notes_event_idx ON operator_notes (event_id, note_id);

COMMIT;
