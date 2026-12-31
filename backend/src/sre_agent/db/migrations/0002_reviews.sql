-- The correlation ID of the latest save; every create and edit also appends review.saved to events.
ALTER TABLE reviews ADD COLUMN trace_id text;
