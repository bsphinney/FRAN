-- A content fingerprint of each Spectronaut search's report (ingest/search_fingerprint.py), so a
-- report or XIC folder found later on a share can be matched to its search whatever it is named.
-- RUN AS THE INGEST SERVICE ACCOUNT (the role the ingest scripts connect as), so that it owns the
-- table and can write to it. Created by another role, the scripts would see the table and fail to
-- insert, and only log "fingerprint skipped".
-- Additive: one new table, nothing existing is changed. Safe to run twice.
CREATE TABLE IF NOT EXISTS delimp_search_fingerprint (
    search_id     uuid PRIMARY KEY REFERENCES delimp_searches(id) ON DELETE CASCADE,
    version       integer     NOT NULL,
    n_runs        integer     NOT NULL,
    n_precursors  bigint      NOT NULL,
    n_pairs       bigint      NOT NULL,
    runs_md5      text        NOT NULL,
    pairs_md5     text        NOT NULL,
    report_path   text,
    recorded_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS delimp_search_fingerprint_pairs ON delimp_search_fingerprint (pairs_md5);
CREATE INDEX IF NOT EXISTS delimp_search_fingerprint_runs  ON delimp_search_fingerprint (runs_md5);
