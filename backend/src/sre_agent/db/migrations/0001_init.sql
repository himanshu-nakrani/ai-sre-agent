-- SPEC §6. Every row that belongs to a tenant is keyed by it, so a query that forgets the tenant finds no index
-- and a reference across tenants is impossible.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE tenants (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL UNIQUE CHECK (name <> ''),
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- Only a hash of the secret is kept. The prefix finds the row.
CREATE TABLE api_keys (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id      uuid NOT NULL REFERENCES tenants,
  prefix         text NOT NULL UNIQUE,
  secret_sha256  bytea NOT NULL CHECK (octet_length(secret_sha256) = 32),
  actor          text NOT NULL CHECK (actor <> ''),
  role           text NOT NULL CHECK (role IN ('source', 'viewer', 'commander')),
  created_at     timestamptz NOT NULL DEFAULT now(),
  expires_at     timestamptz,
  revoked_at     timestamptz
);

CREATE TABLE rate_windows (
  key_id        uuid NOT NULL REFERENCES api_keys ON DELETE CASCADE,
  window_start  timestamptz NOT NULL,
  used          integer NOT NULL,
  PRIMARY KEY (key_id, window_start)
);

CREATE TABLE idempotency_keys (
  tenant_id     uuid NOT NULL REFERENCES tenants,
  scope         text NOT NULL,           -- the endpoint, so one key cannot answer for two of them
  key           text NOT NULL,
  request_hash  bytea NOT NULL,
  response      jsonb,                   -- null only inside the transaction that is producing it
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, scope, key)
);

CREATE TABLE environments (
  tenant_id   uuid NOT NULL REFERENCES tenants,
  name        text NOT NULL CHECK (name <> ''),
  adapter     text NOT NULL,               -- which telemetry adapter answers for it
  config      jsonb NOT NULL DEFAULT '{}', -- where that adapter looks; never a credential
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, name)
);

-- The approved inventory: the only names an alert, a tool call or a hypothesis may use.
CREATE TABLE services (
  tenant_id    uuid NOT NULL,
  environment  text NOT NULL,
  name         text NOT NULL CHECK (name <> ''),
  aliases      text[] NOT NULL DEFAULT '{}',
  addresses    text[] NOT NULL DEFAULT '{}',
  PRIMARY KEY (tenant_id, environment, name),
  FOREIGN KEY (tenant_id, environment) REFERENCES environments (tenant_id, name) ON DELETE CASCADE
);

CREATE TABLE incidents (
  tenant_id           uuid NOT NULL,
  id                  uuid NOT NULL DEFAULT gen_random_uuid(),
  environment         text NOT NULL,
  fingerprint         text NOT NULL,
  service_hint        text NOT NULL,        -- who raised the alert, not who is to blame
  affected_route      text,
  severity            text NOT NULL CHECK (severity IN ('critical', 'high', 'medium', 'low')),
  severity_rank       smallint NOT NULL GENERATED ALWAYS AS
                        (CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END)
                        STORED,
  state               text NOT NULL DEFAULT 'queued'
                        CHECK (state IN ('queued', 'running', 'waiting', 'succeeded', 'failed', 'cancelled')),
  onset_at            timestamptz NOT NULL,
  first_abnormal_at   timestamptz,
  first_seen_at       timestamptz NOT NULL,
  last_seen_at        timestamptz NOT NULL,
  alert_count         integer NOT NULL DEFAULT 1 CHECK (alert_count > 0),
  window_seconds      integer NOT NULL CHECK (window_seconds BETWEEN 300 AND 3600),
  correlation_bucket  bigint NOT NULL,
  evidence_seq        integer NOT NULL DEFAULT 0,
  event_seq           integer NOT NULL DEFAULT 0,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, environment, fingerprint, correlation_bucket),
  FOREIGN KEY (tenant_id, environment) REFERENCES environments (tenant_id, name),
  CHECK (last_seen_at >= first_seen_at)
);
CREATE INDEX incidents_queue ON incidents (tenant_id, state, severity_rank, first_seen_at DESC);

CREATE TABLE jobs_outbox (
  tenant_id            uuid NOT NULL,
  id                   uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
  incident_id          uuid NOT NULL,
  job_type             text NOT NULL,
  ordinal              integer NOT NULL CHECK (ordinal > 0), -- first, second... investigation of this incident
  idempotency_key      text NOT NULL,
  state                text NOT NULL DEFAULT 'queued'
                         CHECK (state IN ('queued', 'running', 'waiting', 'succeeded', 'failed', 'cancelled')),
  severity_rank        smallint NOT NULL,
  attempts             integer NOT NULL DEFAULT 0,
  available_at         timestamptz NOT NULL DEFAULT now(),
  lease_owner          text,
  lease_until          timestamptz,
  fence                bigint NOT NULL DEFAULT 0, -- grows with every claim; a write must present the current one
  cancel_requested_at  timestamptz,
  last_error           text,
  trace_id             text NOT NULL,             -- follows the investigation from the request that asked for it
  created_at           timestamptz NOT NULL DEFAULT now(),
  started_at           timestamptz,
  finished_at          timestamptz,
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, idempotency_key),
  FOREIGN KEY (tenant_id, incident_id) REFERENCES incidents (tenant_id, id)
);
CREATE INDEX jobs_ready ON jobs_outbox (severity_rank, created_at) WHERE state IN ('queued', 'waiting', 'running');
CREATE UNIQUE INDEX jobs_one_active ON jobs_outbox (tenant_id, incident_id, job_type)
  WHERE state IN ('queued', 'waiting', 'running');

CREATE TABLE tool_calls (
  tenant_id        uuid NOT NULL,
  incident_id      uuid NOT NULL,
  seq              integer NOT NULL CHECK (seq > 0),
  job_id           uuid NOT NULL,
  step             smallint NOT NULL CHECK (step BETWEEN 0 AND 7), -- at most 8 calls per investigation
  round            smallint NOT NULL CHECK (round IN (1, 2)),
  tool_name        text NOT NULL,
  reason           text NOT NULL,
  args_hash        bytea NOT NULL,
  args             jsonb NOT NULL,
  status           text NOT NULL CHECK (status IN ('ok', 'error', 'timeout', 'rejected')),
  error_code       text,
  message          text,
  latency_ms       integer NOT NULL,
  data_until       timestamptz,
  checkpointed_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, incident_id, seq),
  UNIQUE (tenant_id, job_id, step), -- a resumed investigation cannot record one step twice
  FOREIGN KEY (tenant_id, incident_id) REFERENCES incidents (tenant_id, id),
  FOREIGN KEY (tenant_id, job_id) REFERENCES jobs_outbox (tenant_id, id)
);

CREATE TABLE observations (
  tenant_id        uuid NOT NULL,
  incident_id      uuid NOT NULL,
  id               uuid NOT NULL DEFAULT gen_random_uuid(),
  evidence_id      text NOT NULL CHECK (evidence_id ~ '^ev_[0-9]{4,}$'),
  job_id           uuid NOT NULL,
  tool_seq         integer NOT NULL,
  source           text NOT NULL CHECK (source IN ('metric', 'trace', 'log', 'change')),
  source_event_id  text NOT NULL,
  service          text,
  peer             text,
  signal           text NOT NULL,
  verdict          text NOT NULL CHECK (verdict IN ('deviating', 'healthy', 'insufficient', 'context')),
  observed_at      timestamptz NOT NULL,
  window_start     timestamptz NOT NULL,
  window_end       timestamptz NOT NULL,
  first_at         timestamptz,
  last_at          timestamptz,
  summary          text NOT NULL,
  payload_ref      text,
  sample_size      integer NOT NULL CHECK (sample_size >= 0),
  partial          boolean NOT NULL,
  redacted         boolean NOT NULL,
  data             jsonb NOT NULL DEFAULT '{}',
  created_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, incident_id, id),
  UNIQUE (tenant_id, incident_id, evidence_id),
  UNIQUE (tenant_id, incident_id, source, source_event_id),
  FOREIGN KEY (tenant_id, incident_id, tool_seq) REFERENCES tool_calls (tenant_id, incident_id, seq)
);
CREATE INDEX observations_by_service ON observations (tenant_id, incident_id, service, observed_at);

CREATE TABLE reports (
  tenant_id             uuid NOT NULL,
  incident_id           uuid NOT NULL,
  revision              integer NOT NULL CHECK (revision > 0),
  job_id                uuid NOT NULL UNIQUE, -- one investigation can never leave two reports
  state                 text NOT NULL CHECK (state IN ('complete', 'partial', 'insufficient_evidence')),
  suspected_service     text,
  failure_mode          text,
  hypothesis            text NOT NULL,
  fault_start           timestamptz,
  fault_end             timestamptz,
  evidence_ids          text[] NOT NULL,
  counter_evidence_ids  text[] NOT NULL,
  alternatives          text[] NOT NULL,
  next_check            jsonb,
  failed_sources        text[] NOT NULL,
  cut_short             text,                 -- why the investigation stopped early, if it did
  warnings              text[] NOT NULL,
  candidates            jsonb NOT NULL,       -- every ranked service with its score, term by term
  data_as_of            timestamptz,
  model_id              text,
  model_revision        text,
  prompt_revision       text,
  wall_time_ms          integer NOT NULL,
  tool_failures         jsonb NOT NULL,
  token_usage           jsonb NOT NULL,
  cost_usd              numeric(12, 6) NOT NULL,
  created_at            timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, incident_id, revision),
  FOREIGN KEY (tenant_id, incident_id) REFERENCES incidents (tenant_id, id),
  FOREIGN KEY (tenant_id, job_id) REFERENCES jobs_outbox (tenant_id, id),
  CONSTRAINT an_abstention_names_nobody_and_says_what_next CHECK
    (state <> 'insufficient_evidence' OR (suspected_service IS NULL AND next_check IS NOT NULL)),
  CONSTRAINT a_diagnosis_cites_evidence CHECK
    (state = 'insufficient_evidence' OR (suspected_service IS NOT NULL AND cardinality(evidence_ids) > 0))
);

CREATE TABLE hypotheses (
  tenant_id                     uuid NOT NULL,
  incident_id                   uuid NOT NULL,
  report_revision               integer NOT NULL,
  rank                          smallint NOT NULL CHECK (rank > 0),
  service                       text NOT NULL,
  fault_start                   timestamptz,
  fault_end                     timestamptz,
  statement                     text NOT NULL,
  confidence_band               text NOT NULL CHECK (confidence_band IN ('low', 'medium', 'high')),
  evidence_ids                  text[] NOT NULL,
  counter_evidence_ids          text[] NOT NULL,
  alternative_or_missing_check  text NOT NULL,
  PRIMARY KEY (tenant_id, incident_id, report_revision, rank),
  FOREIGN KEY (tenant_id, incident_id, report_revision) REFERENCES reports (tenant_id, incident_id, revision)
);

-- The human label. It points at a prediction and never touches it.
CREATE TABLE reviews (
  tenant_id            uuid NOT NULL,
  incident_id          uuid NOT NULL,
  report_revision      integer NOT NULL,
  reviewer_id          text NOT NULL,
  id                   uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
  outcome              text NOT NULL CHECK (outcome IN ('accepted', 'corrected', 'rejected')),
  final_service_label  text,
  handover_note        text,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, incident_id, report_revision, reviewer_id),
  FOREIGN KEY (tenant_id, incident_id, report_revision) REFERENCES reports (tenant_id, incident_id, revision),
  CONSTRAINT a_correction_names_the_service CHECK (outcome <> 'corrected' OR final_service_label IS NOT NULL)
);

CREATE TABLE events (
  tenant_id        uuid NOT NULL,
  id               uuid NOT NULL DEFAULT gen_random_uuid(),
  incident_id      uuid NOT NULL,
  schema_revision  smallint NOT NULL,
  sequence         integer NOT NULL CHECK (sequence > 0),
  type             text NOT NULL,
  actor            text NOT NULL,
  trace_id         text NOT NULL,
  payload          jsonb NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, id),
  UNIQUE (tenant_id, incident_id, sequence),
  FOREIGN KEY (tenant_id, incident_id) REFERENCES incidents (tenant_id, id)
);

-- Precedents: only incidents a person has reviewed.
CREATE TABLE reviewed_case_embeddings (
  tenant_id            uuid NOT NULL,
  incident_id          uuid NOT NULL,
  report_revision      integer NOT NULL,
  reviewer_id          text NOT NULL,
  embedding            vector(256) NOT NULL,
  final_service_label  text NOT NULL,
  fault_class          text NOT NULL,
  summary              text NOT NULL,
  reviewed_at          timestamptz NOT NULL,
  PRIMARY KEY (tenant_id, incident_id),
  FOREIGN KEY (tenant_id, incident_id, report_revision, reviewer_id)
    REFERENCES reviews (tenant_id, incident_id, report_revision, reviewer_id) ON DELETE CASCADE
);
CREATE INDEX reviewed_cases_nearest ON reviewed_case_embeddings USING hnsw (embedding vector_cosine_ops);

CREATE FUNCTION refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END $$;

CREATE TRIGGER events_are_final BEFORE UPDATE OR DELETE ON events
  FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
CREATE TRIGGER tool_calls_are_final BEFORE UPDATE OR DELETE ON tool_calls
  FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
CREATE TRIGGER observations_are_final BEFORE UPDATE OR DELETE ON observations
  FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
CREATE TRIGGER reports_are_final BEFORE UPDATE OR DELETE ON reports
  FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
CREATE TRIGGER hypotheses_are_final BEFORE UPDATE OR DELETE ON hypotheses
  FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
