-- 2026-12-28: permit the FragDIA engine (FragPipe 25's own DIA engine; ingest/fragdia_to_corpus.py).
--
-- Two CHECK constraints list the engines by name, and both must learn the new one before a
-- FragDIA search can be stored or queued. corpus_ingest.py reads the first constraint BEFORE it
-- writes anything and stops with these same statements in the message if 'fragdia' is missing,
-- so forgetting this file fails early, not halfway through a load.
--
-- The lists below are built from the constraint as it stands in the database, so this adds
-- 'fragdia' to whatever is already allowed instead of replacing it with a list that may be stale.
-- Safe to run twice. Run as the table owner (delimp).

DO $$
DECLARE
  def text;
BEGIN
  SELECT pg_get_constraintdef(oid) INTO def FROM pg_constraint
   WHERE conrelid = 'delimp_searches'::regclass
     AND conname = 'delimp_searches_search_engine_check';
  IF def IS NOT NULL AND position('''fragdia''' in def) = 0 THEN
    def := regexp_replace(def, '\]\)', ', ''fragdia''::text])');
    EXECUTE 'ALTER TABLE delimp_searches DROP CONSTRAINT delimp_searches_search_engine_check';
    EXECUTE 'ALTER TABLE delimp_searches ADD CONSTRAINT delimp_searches_search_engine_check ' || def;
  END IF;

  IF to_regclass('delimp_ingest_queue') IS NOT NULL THEN
    SELECT pg_get_constraintdef(oid) INTO def FROM pg_constraint
     WHERE conrelid = 'delimp_ingest_queue'::regclass
       AND conname = 'delimp_ingest_queue_engine_check';
    IF def IS NOT NULL AND position('''fragdia''' in def) = 0 THEN
      def := regexp_replace(def, '\]\)', ', ''fragdia''::text])');
      EXECUTE 'ALTER TABLE delimp_ingest_queue DROP CONSTRAINT delimp_ingest_queue_engine_check';
      EXECUTE 'ALTER TABLE delimp_ingest_queue ADD CONSTRAINT delimp_ingest_queue_engine_check ' || def;
    END IF;
  END IF;
END $$;
