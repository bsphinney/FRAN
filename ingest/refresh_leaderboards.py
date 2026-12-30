"""Refresh the FRAN leaderboard materialized views (the Highlights snapshots).

A full GROUP BY over the millions of delimp_precursors rows times out in a live web
request on PG Farm, so the leaderboards are served from precomputed materialized views
(delimp_mv_top_peptides / _proteins / _genes). Run this AFTER ingesting new searches (or
on a schedule, e.g. daily) to refresh those snapshots. Slow-but-offline: uses a long
statement_timeout. Token from $DELIMP_PG_PASSWORD or ~/.pgfarm_token (a JWT, or the
service-account secret which is auto-exchanged — see docs/PGFARM_SERVICE_ACCOUNT_AUTH.md).

Usage:  python refresh_leaderboards.py [--create]   (--create builds them if missing)
"""
from __future__ import annotations

import os
import sys
import time

import psycopg2

# Order matters: refresh the cheap, high-value overview views FIRST so the site's headline numbers
# update even if a later view times out, and put the most expensive view (top_peptides — multiple
# COUNT(DISTINCT) over the ~400M-row delimp_precursors) LAST. protein_agg DEPENDS ON
# species_proteins so it must follow it.
_MVS = ("delimp_mv_corpus_stats", "delimp_mv_top_proteins", "delimp_mv_top_genes",
        "delimp_mv_species_proteins", "delimp_mv_protein_agg", "delimp_mv_im_scatter",
        "delimp_mv_top_peptides")

_CREATE = {
    "delimp_mv_top_peptides": """CREATE MATERIALIZED VIEW IF NOT EXISTS delimp_mv_top_peptides AS
      SELECT p.stripped_seq, COUNT(*) AS n_obs, COUNT(DISTINCT rf.raw_basename) AS n_runs,
             COUNT(DISTINCT p.search_id) AS n_searches, COUNT(DISTINCT p.charge) AS n_charges,
             bool_or(p.im IS NOT NULL) AS has_im
      FROM delimp_precursors p JOIN raw_files rf ON rf.raw_path = p.raw_path GROUP BY p.stripped_seq ORDER BY n_runs DESC, n_obs DESC LIMIT 100000""",
    "delimp_mv_top_proteins": """CREATE MATERIALIZED VIEW IF NOT EXISTS delimp_mv_top_proteins AS
      SELECT p.protein_group, MAX(p.gene) AS gene, COUNT(DISTINCT p.search_id) AS n_searches,
             COUNT(DISTINCT rf.raw_basename) AS n_runs, SUM(p.n_precursors) AS sum_precursors,
             bool_or(p.is_contaminant) AS any_contaminant
      FROM delimp_proteins p JOIN raw_files rf ON rf.raw_path = p.raw_path GROUP BY p.protein_group ORDER BY n_runs DESC, sum_precursors DESC NULLS LAST LIMIT 5000""",
    "delimp_mv_top_genes": """CREATE MATERIALIZED VIEW IF NOT EXISTS delimp_mv_top_genes AS
      SELECT p.gene, COUNT(DISTINCT p.protein_group) AS n_groups, COUNT(DISTINCT p.search_id) AS n_searches,
             COUNT(DISTINCT rf.raw_basename) AS n_runs
      FROM delimp_proteins p JOIN raw_files rf ON rf.raw_path = p.raw_path
      WHERE p.gene IS NOT NULL AND p.gene<>'' AND lower(p.gene) NOT IN ('nan','none','null','na')
      GROUP BY p.gene ORDER BY n_runs DESC, n_searches DESC LIMIT 5000""",
    # im > 0.3: exclude precursors with no real ion mobility (DIA-NN writes 0 when 1/K0 was
    # never determined; Orbitrap has none) — those would smear a false band along 1/K0=0.
    "delimp_mv_im_scatter": """CREATE MATERIALIZED VIEW IF NOT EXISTS delimp_mv_im_scatter AS
      SELECT rt, irt, im, charge, precursor_mz, intensity_log2 FROM (
        SELECT DISTINCT ON (stripped_seq, charge) stripped_seq, charge, rt, irt, im, precursor_mz,
               -- DERIVED, not the delimp_precursors column of the same name: that column has no
               -- writer and is 100% NULL, so this matview faithfully carried 20,000 NULLs out to
               -- the Ion Mobility scatter (audit 2026-09-16). Guarded: ln() is undefined at <= 0.
               CASE WHEN intensity > 0 THEN ln(intensity) / ln(2) END AS intensity_log2
        FROM delimp_precursors TABLESAMPLE SYSTEM (0.5) WHERE im > 0.3 AND rt IS NOT NULL
          -- drop mis-predicted iRT (corpus has stray -2900 and 3e12 values) so the iRT axis
          -- isn't blown out; real Biognosys-scale iRT sits well within [-100,300].
          AND (irt IS NULL OR (irt > -100 AND irt < 300))
        -- The 20,000 kept are chosen by a hash of the precursor, from a page sample of the
        -- table. Before 2026-12-30 this was ORDER BY stripped_seq ... LIMIT 20000 with no
        -- sampling: the alphabetically first 20,000 precursors (AAAA..., AAAC...), shown on the
        -- dashboard as "the corpus".
        ORDER BY stripped_seq, charge) q ORDER BY md5(stripped_seq || charge::text) LIMIT 20000""",
    # EXACT distinct counts for the dashboard header. The planner's pg_stats.n_distinct
    # estimate is wildly low for high-cardinality columns (it read 43k for stripped_seq vs a
    # true 356k — ANALYZE samples ~30k of 16M rows and under-counts when values are near-unique).
    # A COUNT(DISTINCT) is a few seconds offline, so we precompute it here and the dashboard
    # reads this 1-row view instantly instead of estimating.
    "delimp_mv_corpus_stats": """CREATE MATERIALIZED VIEW IF NOT EXISTS delimp_mv_corpus_stats AS
      SELECT
        (SELECT COUNT(DISTINCT stripped_seq) FROM delimp_precursors
           WHERE stripped_seq IS NOT NULL AND stripped_seq<>'') AS distinct_peptides,
        (SELECT COUNT(DISTINCT protein_group) FROM delimp_proteins
           WHERE protein_group IS NOT NULL AND protein_group<>'') AS distinct_protein_groups,
        (SELECT COUNT(*) FROM delimp_precursors) AS total_precursors,
        (SELECT COUNT(*) FROM delimp_proteins) AS total_proteins,
        (SELECT COUNT(*) FROM delimp_precursors WHERE im IS NOT NULL) AS im_bearing_precursors,
        -- distinct physical acquisitions (unique raw basenames) vs total raw-file rows: the gap
        -- is RE-ANALYSES (same .d searched >1 way) — kept on purpose (cross-engine/param compare),
        -- surfaced as its own honest metric so 'searches' isn't mistaken for unique data.
        (SELECT COUNT(DISTINCT raw_basename) FROM raw_files
           WHERE raw_basename IS NOT NULL AND raw_basename<>'') AS distinct_acquisitions,
        (SELECT COUNT(*) FROM raw_files) AS raw_file_rows,
        CURRENT_TIMESTAMP AS computed_at""",
    # Per-species protein aggregation for the species detail page. A live GROUP BY over
    # delimp_proteins per species can exceed the 30s web timeout, so the page reads this
    # precomputed view (indexed on organism_name -> sub-second).
    "delimp_mv_species_proteins": """CREATE MATERIALIZED VIEW IF NOT EXISTS delimp_mv_species_proteins AS
      SELECT m.organism_name, MAX(m.organism_taxon_id) AS organism_taxon_id,
             p.protein_group, MAX(p.gene) AS gene,
             COUNT(DISTINCT rf.raw_basename) AS n_runs, COUNT(DISTINCT p.search_id) AS n_searches,
             SUM(p.n_precursors) AS sum_prec, MAX(p.n_unique_peptides) AS max_pep,
             AVG(NULLIF(p.intensity,0)) AS mean_int, bool_or(p.is_contaminant) AS contam
      FROM delimp_proteins p JOIN delimp_sample_metadata m ON m.raw_path = p.raw_path
      JOIN raw_files rf ON rf.raw_path = p.raw_path
      WHERE m.organism_name IS NOT NULL AND m.organism_name <> ''
        AND lower(trim(m.organism_name)) NOT IN ('unknown','unknwon','none','nan','null','n/a','na','undetermined')
        AND m.organism_name NOT LIKE 'translate%table%'
        AND p.protein_group IS NOT NULL AND p.protein_group <> ''
      GROUP BY m.organism_name, p.protein_group;
      CREATE INDEX IF NOT EXISTS idx_mv_species_proteins_org ON delimp_mv_species_proteins (organism_name)""",
    # Per-protein-group rollup OF the species matview — powers the proteins showcase via top-N slices
    # instead of a live 499k-row GROUP BY (which timed out on the web node). DEPENDS ON
    # delimp_mv_species_proteins, so it's last in _MVS (refreshed after it).
    "delimp_mv_protein_agg": """CREATE MATERIALIZED VIEW IF NOT EXISTS delimp_mv_protein_agg AS
      SELECT protein_group, MAX(gene) AS gene,
             -- species, not spellings: one species arrives under several organism_name strings
             COUNT(DISTINCT COALESCE(organism_taxon_id::text, 'name:' || organism_name)) AS n_species,
             SUM(n_runs) AS sum_runs, SUM(n_searches) AS sum_searches, MAX(max_pep) AS max_pep,
             MAX(mean_int) AS peak_mean_int, bool_or(contam) AS contam,
             (bool_or(contam) OR protein_group ~* '^(crap|cont[_-])') AS is_cont,
             (array_agg(organism_name ORDER BY n_runs DESC))[1] AS top_organism
      FROM delimp_mv_species_proteins GROUP BY protein_group;
      CREATE INDEX IF NOT EXISTS idx_pagg_cont_species ON delimp_mv_protein_agg (is_cont, n_species DESC, sum_runs DESC);
      CREATE INDEX IF NOT EXISTS idx_pagg_cont_int ON delimp_mv_protein_agg (is_cont, peak_mean_int DESC NULLS LAST);
      CREATE INDEX IF NOT EXISTS idx_pagg_cont_pep ON delimp_mv_protein_agg (is_cont, max_pep DESC NULLS LAST)""",
}


def _token():
    pw = os.environ.get("DELIMP_PG_PASSWORD")
    if not pw:
        tf = os.environ.get("DELIMP_PG_TOKEN_FILE") or os.path.expanduser("~/.pgfarm_token")
        if os.path.exists(tf):
            pw = open(tf).read().strip()
    if not pw:
        sys.exit("No PG Farm token (DELIMP_PG_PASSWORD or ~/.pgfarm_token)")
    # if it's the long-lived secret (not a JWT), exchange it for a JWT
    if not (pw.startswith("eyJ") and pw.count(".") == 2):
        import json, urllib.request
        body = json.dumps({"username": os.environ.get("DELIMP_PG_USER", "genome-proteomics-service-account"),
                           "secret": pw}).encode()
        req = urllib.request.Request("https://pgfarm.library.ucdavis.edu/auth/service-account/login",
                                     data=body, headers={"Content-Type": "application/json"})
        pw = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())["access_token"]
    return pw


def main():
    create = "--create" in sys.argv
    # --rebuild exists because --create CANNOT change a definition. Every entry in _CREATE is a
    # `CREATE MATERIALIZED VIEW IF NOT EXISTS`, which is a silent no-op once the view exists, and
    # REFRESH re-runs the definition STORED IN THE CATALOG, not the text in this file. So editing
    # the SQL here and running --create leaves the old view in place and looks like it worked --
    # exactly how a corrected delimp_mv_im_scatter would have gone unapplied.
    #
    # THIS IS A LIVE-OUTAGE TOOL. Between the DROP pass and each CREATE the view does not exist,
    # and app/db.py query() raises on a missing relation -- only im_rt_density_sample has a
    # fallback. Run it when the site can take a gap, not casually.
    rebuild = "--rebuild" in sys.argv
    # --swap changes definitions WITHOUT the outage: every view is built beside the live one under
    # a _new name (dependents reading the _new source), then all are exchanged in one transaction.
    # Readers see the old views until the instant of the exchange.
    swap = "--swap" in sys.argv
    con = psycopg2.connect(host="pgfarm.library.ucdavis.edu", port=5432,
        dbname="uc-davis-genome-center-proteomics-core/delimp",
        user=os.environ.get("DELIMP_PG_USER", "genome-proteomics-service-account"),
        password=_token(), sslmode="require", connect_timeout=30,
        keepalives=1, keepalives_idle=20, keepalives_interval=10, keepalives_count=6,
        options="-c statement_timeout=7200000")  # 2h — top_peptides/corpus_stats do COUNT(DISTINCT) over ~400M rows
    con.autocommit = True
    cur = con.cursor()
    if swap:
        _swap(cur, con)
        _topup_peptide_counts(cur)
        con.close()
        return
    if rebuild:
        # Drop EVERYTHING FIRST, in REVERSE _MVS order, before creating anything.
        #
        # _MVS is ordered so a dependent follows its source -- protein_agg reads
        # species_proteins, which is why the comment at the top of this file says it "must follow
        # it". Dropping in that same forward order therefore tries to drop species_proteins while
        # protein_agg still selects from it. DROP is deliberately non-CASCADE (a dependency should
        # surface, not be silently destroyed), so that raises -- and the per-view `except` below
        # would have swallowed it, skipping this view's CREATE, REFRESH and count entirely. The
        # run would then rebuild protein_agg FROM THE STALE species_proteins and report success:
        # a silent partial refresh, which is the exact failure class this file is being fixed for.
        for mv in reversed(_MVS):
            cur.execute(f"DROP MATERIALIZED VIEW IF EXISTS {mv}")
        print(f"dropped {len(_MVS)} matview(s) in reverse dependency order")

    for mv in _MVS:
        t = time.time()
        try:
            if create or rebuild:
                cur.execute(_CREATE[mv])
            # CREATE ... AS SELECT defaults to WITH DATA, so a view we just created is already
            # populated. REFRESHing it re-runs the identical query -- on top_peptides that is
            # multiple COUNT(DISTINCT) over ~400M rows run twice, doubling the wall time and the
            # chance of hitting the 2h statement_timeout this connection sets for exactly it.
            # Only --rebuild guarantees the CREATE actually created; a bare --create may have
            # no-opped against an existing view, which still needs the REFRESH.
            if not rebuild:
                cur.execute(f"REFRESH MATERIALIZED VIEW {mv}")
            cur.execute(f"SELECT COUNT(*) FROM {mv}")
            print(f"{mv}: refreshed in {time.time()-t:.0f}s ({cur.fetchone()[0]} rows)")
        except Exception as e:  # noqa: BLE001
            print(f"{mv}: {type(e).__name__}: {str(e)[:120]}")

    _topup_peptide_counts(cur)
    con.close()


def _swap_sql(mv: str) -> str:
    """The CREATE text for `mv` with every managed view name and every index name suffixed _new."""
    import re
    sql = _CREATE[mv]
    for other in sorted(_MVS, key=len, reverse=True):
        sql = re.sub(rf"\b{other}\b(?!_new)", other + "_new", sql)
    return re.sub(r"\b(idx_[a-z0-9_]+)\b", r"\1_new", sql)


def _swap(cur, con):
    import re
    built = []
    # The joins to raw_files make the two largest builds slower than a plain REFRESH; a timeout
    # here costs nothing but the run (the live views are untouched until the exchange).
    cur.execute("SET statement_timeout = '6h'")
    for mv in _MVS:
        t = time.time()
        cur.execute(f"DROP MATERIALIZED VIEW IF EXISTS {mv}_new CASCADE")   # leftover of a failed run
    for mv in _MVS:
        t = time.time()
        cur.execute(_swap_sql(mv))
        cur.execute(f"SELECT COUNT(*) FROM {mv}_new")
        n = cur.fetchone()[0]
        print(f"{mv}_new: built in {time.time()-t:.0f}s ({n} rows)", flush=True)
        if n == 0:
            sys.exit(f"{mv}_new is EMPTY -- nothing exchanged, the live views are untouched")
        built.append(mv)
    # who can read the live views, so the new ones are readable by the same roles
    grants = {}
    for mv in _MVS:
        cur.execute("""SELECT DISTINCT r.rolname FROM pg_class c, aclexplode(c.relacl) a
                         JOIN pg_roles r ON r.oid = a.grantee
                        WHERE c.relname = %s AND a.privilege_type = 'SELECT'""", (mv,))
        grants[mv] = ['"%s"' % r[0] for r in cur.fetchall()]
        # a grant to PUBLIC has grantee 0, which is not a role and is missed by the join above
        cur.execute("""SELECT 1 FROM pg_class c, aclexplode(c.relacl) a
                        WHERE c.relname = %s AND a.grantee = 0 AND a.privilege_type = 'SELECT'""", (mv,))
        if cur.fetchone():
            grants[mv].append("PUBLIC")
    idx = {mv: re.findall(r"\b(idx_[a-z0-9_]+)\b", _CREATE[mv]) for mv in _MVS}
    con.autocommit = False
    try:
        for mv in reversed(_MVS):
            cur.execute(f"DROP MATERIALIZED VIEW IF EXISTS {mv}")
        for mv in _MVS:
            cur.execute(f"ALTER MATERIALIZED VIEW {mv}_new RENAME TO {mv}")
            for i in dict.fromkeys(idx[mv]):
                cur.execute(f"ALTER INDEX {i}_new RENAME TO {i}")
            for role in grants[mv]:
                cur.execute(f"GRANT SELECT ON {mv} TO {role}")
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.autocommit = True
    print(f"exchanged {len(built)} view(s) in one transaction", flush=True)


def _topup_peptide_counts(cur, budget_s: int = 1800, batch: int = 250):
    """Fill delimp_protein_peptide_count for protein groups a new ingest introduced.

    NOT a materialized view on purpose: REFRESH would recompute all ~522k groups off a 138 GB heap
    (~1.5 h), while a top-up only touches what is new. Runs LAST because its work list is
    delimp_mv_protein_agg, which must be refreshed first.

    Bounded by budget_s so a weekly refresh can never run away -- anything left over is simply
    picked up next week, or by ingest/build_protein_peptide_counts.py directly. Missing rows are
    harmless: app/queries.py falls back to the live aggregate for any group not stored.
    """
    t0 = time.time()
    try:
        cur.execute("""SELECT a.protein_group FROM delimp_mv_protein_agg a
                       WHERE NOT EXISTS (SELECT 1 FROM delimp_protein_peptide_count c
                                         WHERE c.protein_group = a.protein_group)""")
        todo = [r[0] for r in cur.fetchall()]
    except Exception as e:  # noqa: BLE001 — table absent on a fresh DB; the builder creates it
        print(f"peptide_counts: skipped ({type(e).__name__}: {str(e)[:80]})")
        return
    if not todo:
        print("peptide_counts: up to date")
        return
    done = 0
    for i in range(0, len(todo), batch):
        if time.time() - t0 > budget_s:
            print(f"peptide_counts: budget reached, {len(todo)-done:,} groups left for next run")
            break
        try:
            cur.execute("SET work_mem = '256MB'")
            cur.execute("""
                INSERT INTO delimp_protein_peptide_count
                       (protein_group, n_peptides, n_precursor_rows)
                SELECT protein_group, COUNT(DISTINCT stripped_seq), COUNT(*)
                FROM delimp_precursors WHERE protein_group = ANY(%s)
                GROUP BY protein_group
                ON CONFLICT (protein_group) DO UPDATE
                  SET n_peptides=EXCLUDED.n_peptides,
                      n_precursor_rows=EXCLUDED.n_precursor_rows, computed_at=now()""",
                (todo[i:i + batch],))
            done += len(todo[i:i + batch])
        except Exception as e:  # noqa: BLE001 — one bad batch must not fail the weekly refresh
            print(f"peptide_counts: batch skipped ({type(e).__name__}: {str(e)[:70]})")
        finally:
            try:
                cur.execute("RESET work_mem")
            except Exception:  # noqa: BLE001
                pass
    print(f"peptide_counts: topped up {done:,} of {len(todo):,} in {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
