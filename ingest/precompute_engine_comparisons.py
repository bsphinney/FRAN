"""precompute_engine_comparisons.py — compute engine comparisons ahead, so the page opens at once.

The comparison page (#/enginerun/<run>) reads every engine's precursor rows for one acquisition:
40 s on a quiet database, minutes during an ingest. This job does that reading offline for the
runs the page lists and stores the finished results (a few kB each) in delimp_engine_comparison.
The app reads a stored result only while it matches the run's current searches and the app's
_CMP_RESULT_VERSION, so a stale row is never shown: it is just ignored until this job runs again.

It uses the app's own functions (app/queries.py), so the stored numbers cannot differ from what
the page would compute. Run it from a checkout of the repository, not from a loose copy of ingest/.

    python ingest/precompute_engine_comparisons.py --ddl              # print the table definition
    python ingest/precompute_engine_comparisons.py                    # show what would be computed
    python ingest/precompute_engine_comparisons.py --apply            # create the table if missing, fill it
    python ingest/precompute_engine_comparisons.py --apply --run NAME # one run
    options: --limit N (runs taken from the page's list, default 300), --max-runs N, --force

Reads go through the app's read-only pool. Writes use one separate connection and touch only
delimp_engine_comparison.
"""
from __future__ import annotations

import argparse
import datetime
import decimal
import json
import math
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DDL = """CREATE TABLE IF NOT EXISTS delimp_engine_comparison (
    raw_basename    text        NOT NULL,
    kind            text        NOT NULL,              -- 'all' or 'pair'
    engine_a        text        NOT NULL DEFAULT '',
    engine_b        text        NOT NULL DEFAULT '',
    state_hash      text        NOT NULL,              -- the run's searches when this was computed
    result_version  integer     NOT NULL,              -- app/queries.py _CMP_RESULT_VERSION
    result          jsonb       NOT NULL,
    computed_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (raw_basename, kind, engine_a, engine_b)
);
COMMENT ON TABLE delimp_engine_comparison IS
  'Engine-comparison results computed ahead by ingest/precompute_engine_comparisons.py. Derived; safe to truncate. The app ignores rows whose state_hash or result_version is not current.';"""

UPSERT = """INSERT INTO delimp_engine_comparison
              (raw_basename, kind, engine_a, engine_b, state_hash, result_version, result, computed_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, now())
            ON CONFLICT (raw_basename, kind, engine_a, engine_b) DO UPDATE
               SET state_hash = EXCLUDED.state_hash, result_version = EXCLUDED.result_version,
                   result = EXCLUDED.result, computed_at = now()"""


def plain(v):
    """A result as plain JSON values. jsonb refuses NaN and Infinity, so they become null, which is
    also what a browser needs."""
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [plain(x) for x in v]
    if isinstance(v, bool) or v is None or isinstance(v, (int, str)):
        return v
    if isinstance(v, decimal.Decimal):
        v = int(v) if v == v.to_integral_value() else float(v)
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    if hasattr(v, "item"):                      # numpy scalar
        return plain(v.item())
    return str(v)


def results_for_run(q, real: str, searches):
    """[(kind, a, b, result)] for one run: the all-engines view and every ordered pair. The rows
    are read once; app.queries keeps one run's rows while its results are computed."""
    out = []
    res = q.engine_comparison_all(real)
    if isinstance(res, dict) and res and not res.get("error"):
        out.append(("all", "", "", res))
    names = sorted({s["search_engine"] for s in searches})
    for a in names:
        for b in names:
            if a == b:
                continue
            res = q.engine_comparison(real, a, b)
            if isinstance(res, dict) and res and not res.get("error"):
                out.append(("pair", a, b, res))
    return out


def _write_conn():
    import psycopg2
    from refresh_leaderboards import _token
    con = psycopg2.connect(
        host="pgfarm.library.ucdavis.edu", port=5432,
        dbname="uc-davis-genome-center-proteomics-core/delimp",
        user=os.environ.get("DELIMP_PG_USER", "genome-proteomics-service-account"),
        password=_token(), sslmode="require", connect_timeout=30,
        keepalives=1, keepalives_idle=20, keepalives_interval=10, keepalives_count=6,
        options="-c statement_timeout=60000")
    return con


def _watchdog(beat, limit_s, check_s=30, _exit=os._exit):
    """End the process if one run makes no progress for `limit_s` seconds.

    The app's read connections have no TCP keepalive, so a database restart can leave a read
    waiting for ever with no error (a 300-run job sat 11 hours on one run on 2026-12-31). A
    blocked libpq read cannot be interrupted from Python, so the only safe way out is to exit:
    nothing is half-written (one transaction per run) and the next start resumes after the
    last stored run.
    """
    def watch():
        while True:
            time.sleep(check_s)
            if time.time() - beat[0] > limit_s:
                print(f"no progress for {limit_s}s on one run: exiting so the job fails visibly",
                      flush=True)
                _exit(4)
    th = threading.Thread(target=watch, daemon=True, name="precompute-watchdog")
    th.start()
    return th


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--ddl", action="store_true", help="print the table definition and stop")
    ap.add_argument("--apply", action="store_true", help="write results (default: only report)")
    ap.add_argument("--run", action="append", help="a run name; repeatable. Default: the page's list")
    ap.add_argument("--limit", type=int, default=300, help="how many runs of the page's list")
    ap.add_argument("--max-runs", type=int, default=0, help="stop after computing this many runs")
    ap.add_argument("--force", action="store_true", help="compute even when the stored result is current")
    ap.add_argument("--run-limit-s", type=int, default=3600,
                    help="exit with status 4 if no read or write finishes for this long "
                         "(0 = no limit)")
    ap.add_argument("--read-timeout-s", type=int, default=900,
                    help="database time limit for one engine's rows (the page's own limit is 60 s)")
    ap.add_argument("--stop-after-failures", type=int, default=5,
                    help="give up after this many runs fail in a row")
    a = ap.parse_args(argv)
    if a.ddl:
        print(DDL)
        return 0

    from app import queries as q
    from app.db import SLOW_CACHE
    # The job always COMPUTES. Without this the app functions it calls would hand back the stored
    # row for a current run, and --force would rewrite the same row without refreshing anything.
    q._CMP_PRE_OFF_UNTIL[0] = float("inf")
    # The page gives each read 60 s so a visitor is not left hanging. This job has no visitor, and
    # during an ingest one engine's rows for a deep run take longer than that: on the first try
    # every run failed on the limit (2026-12-30).
    _app_query, _floor = q.query, a.read_timeout_s * 1000
    # Progress mark for the watchdog. It moves at every read, not only at every run: a deep run
    # makes many reads of up to --read-timeout-s each, and a limit counted per run would end a
    # slow but healthy run, which the next start would then meet again at the same place.
    beat = [time.time()]

    def _patient_query(sql, params=None, **kw):
        if kw.get("timeout_ms"):
            kw["timeout_ms"] = max(kw["timeout_ms"], _floor)
        beat[0] = time.time()
        try:
            return _app_query(sql, params, **kw)
        finally:
            beat[0] = time.time()
    q.query = _patient_query
    # The page drops a run's rows after 10 minutes. With reads this slow that would make every
    # pair of a deep run read all the rows again; this job holds one run at a time anyway.
    q._RUN_ROWS_TTL = 6 * 3600.0

    runs = a.run or [r["raw_basename"] for r in q.multi_engine_runs(a.limit)]
    print(f"{len(runs)} run(s) to check; result_version {q._CMP_RESULT_VERSION}", flush=True)

    con = cur = None
    if a.apply:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        con = _write_conn()
        cur = con.cursor()
        cur.execute(DDL)
        con.commit()

    if a.apply and a.run_limit_s:
        # One read may be tried three times by the app before it gives up.
        _watchdog(beat, max(a.run_limit_s, 3 * a.read_timeout_s + 300))

    n_cur = n_done = n_fail = n_rows = n_streak = 0
    for i, run in enumerate(runs, 1):
        beat[0] = time.time()
        rs = q._cmp_run_state(run)
        if not rs:
            continue
        real, searches, state = rs
        h = q._cmp_state_hash(state)
        if cur is not None and not a.force:
            cur.execute("""SELECT 1 FROM delimp_engine_comparison WHERE raw_basename = %s
                            AND kind = 'all' AND state_hash = %s AND result_version = %s""",
                        (real, h, q._CMP_RESULT_VERSION))
            done = cur.fetchone()
            con.commit()
            if done:
                n_cur += 1
                continue
        if a.max_runs and n_done + n_fail >= a.max_runs:
            break
        if a.stop_after_failures and n_streak >= a.stop_after_failures:
            print(f"stopping: {n_streak} runs failed in a row", flush=True)
            break
        if not a.apply:
            n_done += 1
            continue
        t = time.time()
        try:
            SLOW_CACHE.clear()                   # nothing from an earlier state of this run
            res = results_for_run(q, real, searches)
            # The searches must not have changed while we were reading: a result of mixed states
            # would be stored under the old state and never shown, but say so.
            rs2 = q._cmp_run_state(run)
            if not rs2 or q._cmp_state_hash(rs2[2]) != h:
                print(f"[{i}/{len(runs)}] searches changed during the read; skipped", flush=True)
                n_fail += 1
                n_streak += 1
                continue
            # One transaction per run: the skip check above looks at the 'all' row only, so a run
            # must never be left with a new 'all' row and old pair rows.
            payload = [(real, kind, ea, eb, h, q._CMP_RESULT_VERSION,
                        json.dumps(plain(r), allow_nan=False)) for kind, ea, eb, r in res]
            cur.execute("DELETE FROM delimp_engine_comparison WHERE raw_basename = %s", (real,))
            for row in payload:
                cur.execute(UPSERT, row)
            con.commit()
            n_rows += len(payload)
            n_done += 1
            n_streak = 0
            print(f"[{i}/{len(runs)}] {len(searches)} searches, {len(res)} results, "
                  f"{time.time() - t:.0f}s", flush=True)
        except Exception as e:                   # one bad run must not stop the rest
            try:
                con.rollback()
            except Exception:
                pass
            n_fail += 1
            n_streak += 1
            print(f"[{i}/{len(runs)}] FAILED {type(e).__name__}: {str(e)[:200]}", flush=True)
    verb = "computed" if a.apply else "would compute"
    print(f"done: {verb} {n_done} run(s), {n_cur} already current, {n_fail} failed, "
          f"{n_rows} result row(s) written", flush=True)
    if con is not None:
        con.close()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
