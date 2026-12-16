"""Rebuild delimp_protein_peptides: the observed peptides of every protein group, precomputed.

WHY. The protein page lists a protein's peptides with
    SELECT stripped_seq, COUNT(*), ... FROM delimp_precursors WHERE protein_group = %s GROUP BY 1
That is 0.3 s for an ordinary protein and far past the page's 25 s cap for an abundant one, because
every matching row is a random heap read. Measured on PG Farm, 2026-12-16:
    P02768 albumin          1,259,679 precursors   79 s
    P68871 haemoglobin beta   210,078              22 s
    P60709 actin              102,818               8 s
    P61278 somatostatin           616               0.3 s
So the page for albumin waited 25 s, gave up, showed "0 peptides", cached nothing, and did the same
for the next visitor. About 8,400 protein groups have been seen in more than 3,000 runs.

WHAT. One row per (protein_group, stripped_seq) with the same five numbers the live query returns.
app/queries.py reads this table first and falls back to the live query only for a protein group the
table does not hold (one ingested since the last rebuild).

HOW, AND WHY NOT A MATERIALIZED VIEW. REFRESH MATERIALIZED VIEW holds an exclusive lock for the whole
rebuild, which here is hours: every protein page would hang behind it. REFRESH ... CONCURRENTLY needs
a unique index on (protein_group, stripped_seq), and protein groups reach 4,187 characters, past what
a btree entry can hold. So this builds a NEW table beside the live one, indexes it, and swaps the
names in one short transaction. Readers see the old table until the swap and the new one after.

COST ON PG FARM. One sequential pass over delimp_precursors (510 GB, 1.09 billion rows) and one sort.
The sort is kept narrow on purpose:
  * runs are counted as COUNT(DISTINCT hashtextextended(raw_path, 0)), an 8-byte key, instead of
    COUNT(DISTINCT raw_path) -- raw_path averages 161 bytes, which would make the sort ~200 GB;
  * charges are counted with bit_or, so there is one DISTINCT and therefore one sort.
Expect roughly 60-70 GB of temporary files while it runs and a few GB for the finished table. The
script refuses to start when the database has less than --min-free-gb to spare (see _headroom).

Usage:
    python refresh_protein_peptides.py --dry-run     # print the statements, touch nothing
    python refresh_protein_peptides.py               # build beside the live table, then swap
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

LIVE = "delimp_protein_peptides"
BUILD = "delimp_protein_peptides_build"
OLD = "delimp_protein_peptides_old"
# PG Farm's instance size. The headroom check is a guard against a repeat of the 2026-10-05 disk-full
# outage, not an exact accounting; override with --disk-gb if the instance is resized.
DISK_GB = 1600

BUILD_SQL = f"""
CREATE TABLE {BUILD} AS
SELECT protein_group,
       stripped_seq,
       COUNT(*)::bigint                                    AS n_precursors,
       -- distinct charges without a second DISTINCT (which would mean a second sort): set one bit
       -- per charge state and count the bits. Charges outside 1..30 are ignored rather than shifted.
       length(replace(
         COALESCE(bit_or(CASE WHEN charge BETWEEN 1 AND 30 THEN 1 << charge END), 0)::bit(32)::text,
         '0', ''))::int                                    AS n_charges,
       COUNT(DISTINCT hashtextextended(raw_path, 0))::int  AS n_runs,
       MIN(q_value)                                        AS best_q_value,
       bool_or(im IS NOT NULL)                             AS has_im,
       now()                                               AS computed_at
  FROM delimp_precursors
 WHERE protein_group IS NOT NULL AND protein_group <> ''
   AND stripped_seq  IS NOT NULL AND stripped_seq  <> ''
 GROUP BY protein_group, stripped_seq
"""

# md5(), not the column itself: a protein group can be 4,187 characters and a btree entry cannot.
# The reader filters on md5(protein_group) = md5(%s) AND protein_group = %s.
INDEX_SQL = f"CREATE INDEX {BUILD}_pg_md5 ON {BUILD} (md5(protein_group), n_precursors DESC)"

SWAP_SQL = [
    f"DROP TABLE IF EXISTS {OLD}",
    f"ALTER TABLE IF EXISTS {LIVE} RENAME TO {OLD}",
    f"ALTER INDEX IF EXISTS {LIVE}_pg_md5 RENAME TO {OLD}_pg_md5",
    f"ALTER TABLE {BUILD} RENAME TO {LIVE}",
    f"ALTER INDEX {BUILD}_pg_md5 RENAME TO {LIVE}_pg_md5",
    f"DROP TABLE IF EXISTS {OLD}",
]


def _headroom(cur, disk_gb: int, min_free_gb: int) -> None:
    cur.execute("SELECT pg_database_size(current_database())")
    used = cur.fetchone()[0] / 1024 ** 3
    free = disk_gb - used
    print(f"database is {used:,.0f} GB of {disk_gb:,} GB; {free:,.0f} GB to spare "
          f"(need {min_free_gb} GB)", flush=True)
    if free < min_free_gb:
        raise SystemExit(f"REFUSING: only {free:,.0f} GB to spare, under the {min_free_gb} GB floor")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print the statements and exit")
    ap.add_argument("--disk-gb", type=int, default=DISK_GB)
    ap.add_argument("--min-free-gb", type=int, default=300)
    a = ap.parse_args()

    if a.dry_run:
        print(f"DROP TABLE IF EXISTS {BUILD};")
        print(BUILD_SQL.strip() + ";")
        print(INDEX_SQL + ";")
        print(f"ANALYZE {BUILD};")
        print("BEGIN;\n  " + ";\n  ".join(SWAP_SQL) + ";\nCOMMIT;")
        return 0

    from coreomics_import import _conn
    con = _conn()
    con.autocommit = True
    cur = con.cursor()
    _headroom(cur, a.disk_gb, a.min_free_gb)
    # Session settings only; nothing here outlives this connection.
    cur.execute("SET statement_timeout = 0")
    cur.execute("SET lock_timeout = '30s'")           # the swap must not queue behind a long reader
    cur.execute("SET work_mem = '256MB'")
    cur.execute("SET maintenance_work_mem = '1GB'")

    t = time.time()
    cur.execute(f"DROP TABLE IF EXISTS {BUILD}")      # a build left behind by a killed run
    print(f"building {BUILD} ...", flush=True)
    cur.execute(BUILD_SQL)
    print(f"  built in {time.time() - t:,.0f}s", flush=True)

    cur.execute(f"SELECT count(*), count(DISTINCT md5(protein_group)), sum(n_precursors) FROM {BUILD}")
    rows, groups, precs = cur.fetchone()
    print(f"  {rows:,} rows, {groups:,} protein groups, {precs:,} precursors", flush=True)
    # A build that came out empty or tiny must never replace a good table.
    if not rows or rows < 1_000_000:
        raise SystemExit(f"REFUSING TO SWAP: {rows} rows is implausibly few; {BUILD} left for inspection")

    t = time.time()
    cur.execute(INDEX_SQL)
    cur.execute(f"ANALYZE {BUILD}")
    print(f"  indexed + analyzed in {time.time() - t:,.0f}s", flush=True)

    con.autocommit = False
    try:
        for s in SWAP_SQL:
            cur.execute(s)
        con.commit()
    except Exception:
        con.rollback()
        print(f"SWAP FAILED and was rolled back; the live table is unchanged and {BUILD} is kept",
              flush=True)
        raise
    con.autocommit = True
    cur.execute(f"SELECT pg_size_pretty(pg_total_relation_size('{LIVE}')), max(computed_at) FROM {LIVE}")
    size, when = cur.fetchone()
    print(f"{LIVE} is live: {size}, computed_at {when}", flush=True)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
