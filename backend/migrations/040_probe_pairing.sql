-- Two probes may trace the same roast; their curves often arrive separately.
-- Traces stay append-only: a supplement archives the earlier revision instead of
-- overwriting it, so the original export remains on file.
ALTER TABLE roast_traces ADD COLUMN probe_slot smallint NOT NULL DEFAULT 1;
ALTER TABLE roast_traces ADD COLUMN revision integer NOT NULL DEFAULT 1;
ALTER TABLE roast_traces ADD COLUMN superseded_at timestamptz;
ALTER TABLE roast_traces ADD CONSTRAINT roast_traces_probe_slot_check CHECK (probe_slot BETWEEN 1 AND 2);
ALTER TABLE roast_traces ADD CONSTRAINT roast_traces_revision_check CHECK (revision >= 1);

-- One sealed score hangs off the roast itself (not a single trace) because a dual
-- roast is judged from two curves. Detach the old trace foreign key before the
-- trace key changes shape so it never points at a now non-unique column.
ALTER TABLE roast_scores DROP CONSTRAINT roast_scores_batch_code_fkey;

ALTER TABLE roast_traces DROP CONSTRAINT roast_traces_pkey;
ALTER TABLE roast_traces ADD PRIMARY KEY (batch_code, probe_slot, revision);
-- Exactly one live curve per probe slot; superseded revisions keep their archive.
CREATE UNIQUE INDEX one_current_probe_trace
    ON roast_traces (batch_code, probe_slot) WHERE superseded_at IS NULL;

ALTER TABLE roast_scores ADD CONSTRAINT roast_scores_batch_code_fkey
    FOREIGN KEY (batch_code) REFERENCES roast_batches(code);

ALTER TABLE roast_batches ADD COLUMN probe_count smallint NOT NULL DEFAULT 1;
ALTER TABLE roast_batches ADD CONSTRAINT roast_batches_probe_count_check CHECK (probe_count BETWEEN 1 AND 2);

-- Divergent curves do not seal a class: predicted_class and confidence stay null,
-- review_required is set, and sealed stays false until a later pairing agrees.
ALTER TABLE roast_scores ALTER COLUMN predicted_class DROP NOT NULL;
ALTER TABLE roast_scores ALTER COLUMN confidence DROP NOT NULL;
ALTER TABLE roast_scores ADD COLUMN probe_count smallint NOT NULL DEFAULT 1;
ALTER TABLE roast_scores ADD COLUMN review_required boolean NOT NULL DEFAULT false;
ALTER TABLE roast_scores ADD COLUMN sealed boolean NOT NULL DEFAULT false;
ALTER TABLE roast_scores ADD COLUMN pairing_key text;
ALTER TABLE roast_scores ADD CONSTRAINT roast_scores_probe_count_check CHECK (probe_count BETWEEN 1 AND 2);
ALTER TABLE roast_scores ADD CONSTRAINT roast_scores_sealed_check
    CHECK (NOT sealed OR (predicted_class IS NOT NULL AND confidence IS NOT NULL));
ALTER TABLE roast_scores ADD CONSTRAINT roast_scores_review_check
    CHECK (NOT review_required OR (predicted_class IS NULL AND confidence IS NULL));
-- Scores that predate dual probes were all sealed.
UPDATE roast_scores SET sealed = true;

-- One waiting grade may exist per batch and probe pairing. A supplement that lands
-- after an old grade was queued starts a new pairing without colliding with it.
DROP INDEX one_waiting_roast_score;
CREATE UNIQUE INDEX one_waiting_roast_score
    ON jobs ((payload->>'batch_code'), (payload->>'pairing_key'))
    WHERE kind='roast_profile' AND status='queued';
