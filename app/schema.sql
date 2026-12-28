CREATE TABLE IF NOT EXISTS tools (
    name           text PRIMARY KEY,
    url            text NOT NULL,
    input_schema   jsonb NOT NULL,
    output_schema  jsonb,
    filters        jsonb NOT NULL,
    risk_level     text NOT NULL CHECK (risk_level IN ('read', 'write', 'destructive')),
    safe_to_resend boolean NOT NULL,
    timeout_ms     integer NOT NULL CHECK (timeout_ms > 0),
    max_in_flight  integer NOT NULL CHECK (max_in_flight > 0),
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS agent_permissions (
    agent_id  text NOT NULL,
    tool_name text NOT NULL REFERENCES tools (name) ON DELETE CASCADE,
    PRIMARY KEY (agent_id, tool_name)
);

-- One row per agent and tool. "hits" holds the times of the most recent admitted
-- calls, newest first, and never more than the rate limit.
CREATE TABLE IF NOT EXISTS rate_limit_state (
    agent_id  text NOT NULL,
    tool_name text NOT NULL,
    hits      timestamptz[] NOT NULL,
    PRIMARY KEY (agent_id, tool_name)
);

-- One row per admitted call. A call without a key has a NULL idempotency_key, and
-- Postgres lets any number of NULLs through a UNIQUE constraint.
-- response_body is the exact text sent to the agent, so a repeat gets the same bytes.
CREATE TABLE IF NOT EXISTS calls (
    id              uuid PRIMARY KEY,
    agent_id        text NOT NULL,
    tool_name       text NOT NULL,
    idempotency_key text,
    input_hash      text NOT NULL,
    input           jsonb,  -- NULL only when the input itself was JSON null
    state           text NOT NULL CHECK (state IN ('pending', 'running', 'succeeded', 'failed')),
    attempts        integer NOT NULL DEFAULT 0,
    response_status integer,
    response_body   text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    UNIQUE (agent_id, idempotency_key)
);

-- Crash safety. A running call belongs to one gateway process until its lease expires.
--   lease_token        who owns the call; every write to a running call must match it
--   lease_expires_at   after this time another process may take the call over
--   attempt_in_flight  true from just before a request is sent until its answer is recorded,
--                      so after a crash it says whether the tool may have done the work
ALTER TABLE calls ADD COLUMN IF NOT EXISTS lease_token uuid;
ALTER TABLE calls ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz;
ALTER TABLE calls ADD COLUMN IF NOT EXISTS attempt_in_flight boolean NOT NULL DEFAULT false;
ALTER TABLE calls ADD COLUMN IF NOT EXISTS request_id text;

CREATE INDEX IF NOT EXISTS calls_running_by_lease ON calls (lease_expires_at) WHERE state = 'running';

-- Audit log. Each record's hash covers its own text and the hash of the record before it.
-- "record" is text, not jsonb, because the hash must cover exactly the bytes that are stored.
-- UNIQUE on prev_hash means the database itself refuses two records with the same predecessor.
CREATE TABLE IF NOT EXISTS audit_log (
    seq          bigint PRIMARY KEY,
    record       text NOT NULL,
    prev_hash    text NOT NULL UNIQUE,
    hash         text NOT NULL,
    hash_version integer NOT NULL DEFAULT 1
);

-- One row: the number and hash of the newest record. A writer locks it before adding a
-- record, so records are added one at a time. It also shows if the newest records are deleted.
CREATE TABLE IF NOT EXISTS audit_head (
    id   integer PRIMARY KEY CHECK (id = 1),
    seq  bigint NOT NULL,
    hash text NOT NULL
);
INSERT INTO audit_head (id, seq, hash) VALUES (1, 0, repeat('0', 64)) ON CONFLICT (id) DO NOTHING;
