-- Append-only log of every webhook received. Call state is derived from it on read.
CREATE TABLE IF NOT EXISTS call_events (
    event_id    text        PRIMARY KEY,  -- dedup arbiter: ON CONFLICT (event_id) DO NOTHING
    call_id     text        NOT NULL,
    status      text        NOT NULL
                CHECK (status IN ('initiated', 'ringing', 'in-progress', 'completed', 'failed')),
    occurred_at timestamptz NOT NULL,     -- provider's timestamp
    metadata    jsonb       NOT NULL DEFAULT '{}',
    received_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS call_events_call_id_idx ON call_events (call_id);
