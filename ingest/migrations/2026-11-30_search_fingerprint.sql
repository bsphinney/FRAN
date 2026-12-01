-- A content fingerprint of each Spectronaut search's report (ingest/search_fingerprint.py), so a
-- report or XIC folder found later on a share can be matched to its search whatever it is named.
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
