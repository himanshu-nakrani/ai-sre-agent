-- Durable model provenance and complete actor/trace audit fields.
ALTER TABLE reports
  ADD COLUMN model_calls jsonb NOT NULL DEFAULT '[]'::jsonb,
  ADD COLUMN served_model text;

ALTER TABLE tool_calls
  ADD COLUMN actor text NOT NULL DEFAULT 'unknown',
  ADD COLUMN trace_id text NOT NULL DEFAULT '';

CREATE TABLE model_calls (
  tenant_id        uuid NOT NULL,
  incident_id      uuid NOT NULL,
  job_id           uuid NOT NULL,
  seq              integer NOT NULL CHECK (seq > 0),
  call_key         text NOT NULL DEFAULT '',
  operation        text NOT NULL CHECK (operation IN ('plan', 'synthesis', 'review')),
  model_id         text NOT NULL,
  model_revision   text NOT NULL,
  served_model     text,
  prompt_revision  text NOT NULL,
  status           text NOT NULL CHECK (status IN ('ok', 'invalid', 'error')),
  input_tokens     integer NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
  output_tokens    integer NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
  cost_usd         numeric(12, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
  error_code       text,
  invalid_citation_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, job_id, seq),
  FOREIGN KEY (tenant_id, incident_id) REFERENCES incidents (tenant_id, id),
  FOREIGN KEY (tenant_id, job_id) REFERENCES jobs_outbox (tenant_id, id)
);
CREATE UNIQUE INDEX model_calls_identity ON model_calls (tenant_id, job_id, call_key)
  WHERE call_key <> '';
CREATE INDEX model_calls_by_incident ON model_calls (tenant_id, incident_id, job_id, seq);

CREATE TRIGGER model_calls_are_final BEFORE UPDATE OR DELETE ON model_calls
  FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
