"""search_fingerprint.py — a content fingerprint of a Spectronaut report, stored per search.

WHY. Found 2026-11-30: XIC folders exported by hand sit on Flinders in folders named
"Experiment1" (Spectronaut's default), eleven of them over the same ten runs. FRAN had recorded
nothing that says which folder belongs to which search, so the link had to be worked out afterwards
from run lists and counts. With a fingerprint stored at ingest, any report found later is matched
to its search exactly, whatever its folder is called.

WHAT. From the report, the (run, modified sequence, charge) triples that are targets at q <= 0.01:

    n_runs, n_precursors (distinct sequence+charge), n_pairs (distinct triples),
    runs_md5   md5 of the sorted, normalised run names
    pairs_md5  order-independent digest of the distinct triples

It does not depend on the row order, the file format (TSV or parquet) or the columns exported.
Two exports of one analysis give the same fingerprint; two analyses of the same runs do not.

  python search_fingerprint.py --report R                      # print it
  python search_fingerprint.py --report R --search-id S --pg   # and store it (delimp_search_fingerprint)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_RUN_EXT = re.compile(r"\.(d|raw|mzml|wiff2?|tdf)$", re.I)
_MASK = (1 << 128) - 1
VERSION = 1            # bump when the definition of the fingerprint changes


def norm_run(x):
    """The same normalisation as fill_spectrum_lanes.norm_run (a test holds them together)."""
    b = str(x).replace("\\", "/").rstrip("/").split("/")[-1]
    return _RUN_EXT.sub("", b).lower()


def from_rows(rows):
    """rows: iterable of (run, modified_seq, charge, q_value, is_decoy). Returns the fingerprint dict."""
    seen, runs, precs, acc = set(), set(), set(), 0
    for run, seq, charge, q, decoy in rows:
        if decoy or q is None or q > 0.01 or not run or not seq:
            continue
        try:
            z = str(int(float(charge)))
        except (TypeError, ValueError):
            z = ""
        r = norm_run(run)
        d = hashlib.md5(f"{r}\t{seq}\t{z}".encode()).digest()
        k = d                               # the full 16 bytes: no pair is lost to a key collision
        if k in seen:                       # a fragment-level report repeats the precursor row
            continue
        seen.add(k); runs.add(r); precs.add(hashlib.md5(f"{seq}\t{z}".encode()).digest()[:8])
        acc = (acc + int.from_bytes(d, "big")) & _MASK
    return dict(version=VERSION, n_runs=len(runs), n_precursors=len(precs), n_pairs=len(seen),
                runs_md5=hashlib.md5("\n".join(sorted(runs)).encode()).hexdigest(),
                pairs_md5=hashlib.md5(acc.to_bytes(16, "big")).hexdigest())


def fingerprint(report):
    """Fingerprint of a report file. Raises ValueError when the report lacks a needed column."""
    import xic_lance as xln
    names = set(xln._report_columns(report))
    col = {}
    for f in ("run", "modified_seq", "charge", "q_value", "is_decoy"):
        col[f] = next((c for c in xln._COLS[f] if c in names), None)
    lack = [f for f in ("run", "modified_seq", "charge", "q_value") if not col[f]]
    if lack:
        raise ValueError(f"report has no column for {', '.join(lack)}")

    def rows():
        use = [c for c in col.values() if c]
        for t in xln._iter_report_batches(report, use):
            n = len(t[col["run"]])
            dec = t[col["is_decoy"]] if col["is_decoy"] else None
            for i in range(n):
                yield (t[col["run"]][i], t[col["modified_seq"]][i], t[col["charge"]][i],
                       xln._num(t[col["q_value"]][i]), bool(dec is not None and xln._truthy(dec[i])))
    return from_rows(rows())


UPSERT = """INSERT INTO delimp_search_fingerprint
              (search_id, version, n_runs, n_precursors, n_pairs, runs_md5, pairs_md5, report_path, recorded_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (search_id) DO UPDATE SET version=EXCLUDED.version, n_runs=EXCLUDED.n_runs,
              n_precursors=EXCLUDED.n_precursors, n_pairs=EXCLUDED.n_pairs, runs_md5=EXCLUDED.runs_md5,
              pairs_md5=EXCLUDED.pairs_md5, report_path=EXCLUDED.report_path, recorded_at=now()"""


def store(conn, sid, fp, report):
    """Upsert one row. Returns False (and writes nothing) when the table has not been created yet."""
    cur = conn.cursor()
    cur.execute("SELECT to_regclass('delimp_search_fingerprint')")
    if cur.fetchone()[0] is None:
        return False
    cur.execute(UPSERT, (str(sid), fp["version"], fp["n_runs"], fp["n_precursors"], fp["n_pairs"],
                         fp["runs_md5"], fp["pairs_md5"], str(report)))
    conn.commit()
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", required=True)
    ap.add_argument("--search-id")
    ap.add_argument("--pg", action="store_true", help="store it for --search-id")
    a = ap.parse_args()
    fp = fingerprint(a.report)
    print(json.dumps(fp))
    if a.pg:
        if not a.search_id:
            ap.error("--pg needs --search-id")
        from coreomics_import import _conn
        con = _conn()
        try:
            print("stored" if store(con, a.search_id, fp, a.report) else
                  "NOT stored: table delimp_search_fingerprint does not exist")
        finally:
            con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
