-- Domain tables. LangGraph's checkpoint tables are created separately by PostgresSaver.setup().
-- Idempotent: safe to run on every start (agentops db init).

CREATE TABLE IF NOT EXISTS incidents (
    tenant_id         text        NOT NULL,
    incident_id       text        NOT NULL,
    thread_id         text        NOT NULL UNIQUE,
    alert_fingerprint text        NOT NULL,
    title             text        NOT NULL DEFAULT '',
    status            text        NOT NULL,
    outcome           text,
    severity          text,
    incident_type     text,
    escalation_reason text,
    created_at        timestamptz NOT NULL,
    updated_at        timestamptz NOT NULL,
    report            jsonb,
    PRIMARY KEY (tenant_id, incident_id),
    UNIQUE (tenant_id, alert_fingerprint)
);

CREATE TABLE IF NOT EXISTS audit_events (
    id          bigserial   PRIMARY KEY,
    tenant_id   text        NOT NULL,
    incident_id text        NOT NULL,
    seq         integer     NOT NULL,
    event_id    text        NOT NULL UNIQUE,   -- deterministic: re-executed nodes do not duplicate events
    event_type  text        NOT NULL,
    actor       text        NOT NULL,
    ts          timestamptz NOT NULL,
    payload     jsonb       NOT NULL,
    prev_hash   text        NOT NULL,
    hash        text        NOT NULL,
    UNIQUE (tenant_id, incident_id, seq)
);

-- Append-only: reject UPDATE and DELETE (docs/adr/0013).
CREATE OR REPLACE FUNCTION audit_events_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_events_no_update ON audit_events;
CREATE TRIGGER audit_events_no_update BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_immutable();

CREATE TABLE IF NOT EXISTS approvals (
    approval_id  text        PRIMARY KEY,
    tenant_id    text        NOT NULL,
    incident_id  text        NOT NULL,
    thread_id    text        NOT NULL,
    action_hash  text        NOT NULL,
    action       jsonb       NOT NULL,
    risk_level   text        NOT NULL,
    status       text        NOT NULL,
    card         jsonb       NOT NULL,
    requested_at timestamptz NOT NULL,
    expires_at   timestamptz NOT NULL,
    decided_by   text,
    decided_at   timestamptz,
    reason       text
);
CREATE INDEX IF NOT EXISTS approvals_tenant_status ON approvals (tenant_id, status);

CREATE TABLE IF NOT EXISTS idempotency_records (
    key         text        PRIMARY KEY,
    tenant_id   text        NOT NULL,
    incident_id text        NOT NULL,
    tool        text        NOT NULL,
    status      text        NOT NULL,      -- in_progress | completed | failed
    result      jsonb,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
