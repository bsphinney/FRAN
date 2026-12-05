#!/usr/bin/env python3
"""hive_sn_ingest.py — take ONE Spectronaut search that ran on Hive into FRAN, with everything.

A Spectronaut search run on Hive (sn_search.sbatch) leaves, under one run directory:

    <run>/DONE.txt                                      written last, only after a clean search
    <run>/results/<stamp>_<name>/<stamp>_<name>.sne     the saved experiment (embeds its FASTAs)
    <run>/results/<stamp>_<name>/<name>_XIC-DBs/*.xic.db   one per raw file, written DURING the search
    <run>/results/<stamp>_<name>/<name>_{AnalysisLog,ConditionSetup,ExperimentSetupOverview,...}
    <run>/fran_report/<stamp>_<name>/<name>_Report_FRAN (Normal).tsv   manageSNE -rs FRAN.rs on that .sne
    <run>/search_time.txt, fran_time.txt                /usr/bin/time -v of the two Spectronaut calls

Unlike the Windows path (sne_one.py), nothing has to be exported here: the search already wrote
the report and the XIC dbs. This script CHECKS that the set is whole and self-consistent, then:

    1. corpus_ingest.py --engine spectronaut --bulk-copy, keyed on the .sne path (so a re-run
       replaces, and corpus_ingest reads every FASTA the search used out of the .sne itself)
    2. records what the Windows path never did: search_params_json (settings, command line,
       raw files, FASTA, timings) and completed_at -- both only where still NULL
    3. archives the FRAN report folder and the XIC dbs under FRAN_reports/<sne stem>/<export>/
       (report last, xic_dbs/COMPLETE.txt last), where the nightly spectrum-lane job finds it
    4. writes FRAN_SEARCH.json beside the archived report and stores the content fingerprint
    5. builds the chromatogram lane from the archived pair (fill_spectronaut_xic_lanes --pairs)

DRY RUN unless --apply: without it nothing is written anywhere, the checks run and the plan prints.
Checks that fail stop an --apply; --check-json prints them for a caller.

    python hive_sn_ingest.py --run-dir /quobyte/proteomics-grp/spectronaut/runs/<NAME>
    python hive_sn_ingest.py --run-dir <dir> --organism-name "Homo sapiens" --taxon 9606 --apply

Run it in a job (srun/sbatch), never on a login node: the link check streams the whole report.
"""
from __future__ import annotations

import argparse
import base64  # noqa: F401  (kept for parity with xic_lance readers when debugging a db by hand)
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

REPORTS_ROOT = os.environ.get("FRAN_REPORTS_ROOT", "/nfs/lssc0/flinders/proteomics/Data/FRAN_reports")
REQUIRED = {  # field -> acceptable column names; a FRAN.rs report has all of them
    "run": ["R.FileName"], "xicdbid": ["FG.XICDBID"], "modified_seq": ["EG.ModifiedSequence"],
    "charge": ["FG.Charge"], "q_value": ["EG.Qvalue"], "is_decoy": ["EG.IsDecoy"],
    "protein_group": ["PG.ProteinGroups"], "genes": ["PG.Genes"], "rt": ["EG.ApexRT"],
    "precursor_mz": ["FG.PrecMz"], "ion_mobility": ["EG.IonMobility", "FG.ApexIonMobility"],
    "fragment_ion": ["F.FrgIon"],
}
OPTIONAL = {"ion_mobility"}          # absent on Orbitrap data
Q_MAX = 0.01


# --- what is in the run directory ---------------------------------------------------------------

def _newest(paths):
    return max(paths, key=os.path.getmtime) if paths else None


def discover(run_dir, result_dir=None):
    """Find the pieces of one Hive search. Returns a dict; missing pieces are None/[] and are
    reported by check(), not raised here. A run directory can hold several result folders (aborted
    licence attempts leave one each): the one that holds a .sne AND XIC dbs is the search."""
    run_dir = os.path.abspath(run_dir)
    d = {"run_dir": run_dir, "done": os.path.isfile(os.path.join(run_dir, "DONE.txt"))}
    cands = [result_dir] if result_dir else sorted(glob.glob(os.path.join(run_dir, "results", "*", "")))
    whole = [c.rstrip("/") for c in cands
             if glob.glob(os.path.join(c, "*.sne")) and glob.glob(os.path.join(c, "*_XIC-DBs", "*.xic.db"))]
    d["result_candidates"] = whole
    d["result_dir"] = whole[0] if len(whole) == 1 else None
    r = d["result_dir"]
    d["sne"] = _newest(glob.glob(os.path.join(r, "*.sne"))) if r else None
    xd = glob.glob(os.path.join(r, "*_XIC-DBs")) if r else []
    d["xic_dir"] = xd[0] if len(xd) == 1 else None
    d["xic_dbs"] = sorted(glob.glob(os.path.join(d["xic_dir"], "*.xic.db"))) if d["xic_dir"] else []
    reps = [p for p in glob.glob(os.path.join(run_dir, "fran_report", "*", "*Report_FRAN*.tsv"))
            if os.path.getsize(p) > 0]
    d["report"] = _newest(reps)
    side = lambda pat: (_newest(glob.glob(os.path.join(r, pat))) if r else None)
    d["analysis_log"] = side("*_AnalysisLog.txt")
    d["settings"] = side("*_ExperimentSetupOverview_*.txt")
    d["conditions"] = side("*_ConditionSetup.tsv")
    d["name"] = os.path.basename(run_dir)
    return d


def read_analysis_log(path):
    """Version, command line, raw files, FASTA and start/end from Spectronaut's own AnalysisLog."""
    out = {"version": None, "command": None, "raw_files": [], "fastas": [], "started": None, "ended": None}
    if not path or not os.path.isfile(path):
        return out
    stamp = re.compile(r"\[(\d\d)/(\d\d)/(\d{4}) (\d\d:\d\d:\d\d)\]")
    with open(path, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            m = stamp.search(ln)
            if m:
                t = f"{m.group(3)}-{m.group(2)}-{m.group(1)} {m.group(4)}"
                out["started"] = out["started"] or t
                out["ended"] = t
            if out["version"] is None:
                v = re.search(r"Current running version:\s*([\d.]+)", ln)
                if v:
                    out["version"] = v.group(1)
            if out["command"] is None and "-> Running " in ln and "SpectronautCMD" in ln:
                out["command"] = ln.split("-> Running ", 1)[1].strip()
            f = re.search(r"Importing FASTA file '([^']+)'", ln)
            if f and f.group(1) not in out["fastas"]:
                out["fastas"].append(f.group(1))
    if out["command"]:
        out["raw_files"] = re.findall(r"(?:^|\s)-r\s+(\S+?\.(?:d|raw))(?=\s|$)", out["command"])
    return out


def read_time_file(path):
    """Elapsed seconds and peak memory (GB) from a /usr/bin/time -v file, or {}."""
    out = {}
    try:
        txt = open(path, encoding="utf-8", errors="replace").read()[-6000:]
    except OSError:
        return out
    m = re.search(r"Elapsed \(wall clock\) time.*?:\s*([\d:.]+)\s*$", txt, re.M)
    if m:
        parts = [float(x) for x in m.group(1).split(":")]
        out["elapsed_s"] = int(sum(p * 60 ** i for i, p in enumerate(reversed(parts))))
    m = re.search(r"Maximum resident set size \(kbytes\):\s*(\d+)", txt)
    if m:
        out["max_rss_gb"] = round(int(m.group(1)) / 1e6, 1)
    return out


# --- checks -------------------------------------------------------------------------------------

def header(report):
    with open(report, encoding="utf-8", errors="replace") as fh:
        return fh.readline().rstrip("\r\n").split("\t")


def missing_columns(cols):
    have = set(cols)
    return sorted(k for k, names in REQUIRED.items() if k not in OPTIONAL and not have & set(names))


def run_of_db(path):
    import fill_spectronaut_xic_lanes as F
    return F.db_run(os.path.basename(path))


def report_ids(report, chunk=64 << 20):
    """{run: (all XICDBIDs, XICDBIDs identified at q<=Q_MAX)} and the row count, streamed."""
    import pyarrow.csv as pc
    conv = pc.ConvertOptions(include_columns=["R.FileName", "FG.XICDBID", "EG.Qvalue"],
                             column_types={"R.FileName": "string", "FG.XICDBID": "string", "EG.Qvalue": "string"})
    rd = pc.open_csv(report, read_options=pc.ReadOptions(block_size=chunk),
                     parse_options=pc.ParseOptions(delimiter="\t", quote_char=False), convert_options=conv)
    per, rows = {}, 0
    for b in rd:
        runs, ids, qs = (b.column(i).to_pylist() for i in range(3))
        rows += len(runs)
        seen = set(zip(runs, ids, qs))            # a precursor repeats once per fragment row
        for run, i, q in seen:
            if run is None or not i:
                continue
            try:
                i = int(i)                         # exact: ids are 64-bit, a float would round them
            except ValueError:
                try:
                    i = int(float(i))
                except ValueError:
                    continue
            a, ident = per.setdefault(run, (set(), set()))
            a.add(i)
            try:
                if float(q) <= Q_MAX:
                    ident.add(i)
            except (TypeError, ValueError):
                pass
    return per, rows


def db_fgids(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {r[0] for r in con.execute("SELECT DISTINCT FGID FROM IonTraces")}
    finally:
        con.close()


def link_check(report, dbs):
    """Every identified precursor of every run must have traces in that run's db."""
    per, rows = report_ids(report)
    by_run = {run_of_db(p): p for p in dbs}
    res = {"report_rows": rows, "runs": {}}
    for run, (allids, ident) in sorted(per.items()):
        p = by_run.get(run)
        fg = db_fgids(p) if p else set()
        res["runs"][run] = {"db": os.path.basename(p) if p else None, "identified": len(ident),
                            "identified_in_db": len(ident & fg), "report_ids": len(allids),
                            "db_fgids": len(fg)}
    res["runs_without_db"] = sorted(r for r in per if r not in by_run)
    res["dbs_without_run"] = sorted(r for r in by_run if r not in per)
    return res


def known_in_fran(conn, sne, raw_basenames):
    """(search already under this .sne path, other searches that hold the same raw files)."""
    with conn.cursor() as cur:
        cur.execute("SELECT id::text, n_precursors_total FROM delimp_searches WHERE output_dir=%s", (sne,))
        mine = cur.fetchone()
        others = []
        if raw_basenames:
            cur.execute("""SELECT s.id::text, s.search_name, s.search_engine, s.search_engine_version,
                                  count(DISTINCT rf.raw_basename), s.n_raw_files
                             FROM search_raw_files f
                             JOIN delimp_raw_path_basename rf ON rf.raw_path = f.raw_path
                             JOIN delimp_searches s ON s.id = f.search_id
                            WHERE rf.raw_basename = ANY(%s) AND s.output_dir <> %s
                            GROUP BY 1,2,3,4,6 ORDER BY 5 DESC LIMIT 20""", (list(raw_basenames), sne))
            others = cur.fetchall()
    conn.commit()        # never sit idle in a transaction: it blocks corpus_ingest's own DDL
    return mine, others


def check(d, conn=None, do_link=True):
    """Return (problems, notes, facts). `problems` block an ingest; `notes` are for a person."""
    problems, notes, facts = [], [], {}
    if not d["done"]:
        problems.append("no DONE.txt: the search did not finish cleanly (or is still running)")
    if not d["result_dir"]:
        problems.append(f"{len(d['result_candidates'])} result folders hold both a .sne and XIC dbs; "
                        f"need exactly one (pass --result-dir)")
        return problems, notes, facts
    if not d["report"]:
        problems.append("no FRAN-schema report under fran_report/ (manageSNE -rs FRAN.rs did not run or failed)")
        return problems, notes, facts
    if os.path.getmtime(d["report"]) < os.path.getmtime(d["sne"]) - 5:
        problems.append("the FRAN report is OLDER than the .sne: it was not exported from this experiment")
    cols = header(d["report"])
    facts["n_columns"] = len(cols)
    miss = missing_columns(cols)
    if miss:
        problems.append(f"report lacks required columns: {', '.join(miss)}")
    if not set(cols) & set(REQUIRED["ion_mobility"]):
        notes.append("no ion-mobility column (expected for Orbitrap data)")
    log = read_analysis_log(d["analysis_log"])
    facts.update(version=log["version"], fastas=log["fastas"], n_raw_in_command=len(log["raw_files"]),
                 started=log["started"], ended=log["ended"],
                 report_gb=round(os.path.getsize(d["report"]) / 1e9, 2),
                 sne_gb=round(os.path.getsize(d["sne"]) / 1e9, 2),
                 xic_gb=round(sum(os.path.getsize(p) for p in d["xic_dbs"]) / 1e9, 2), n_xic_dbs=len(d["xic_dbs"]))
    if not log["version"]:
        notes.append("Spectronaut version not found in the AnalysisLog")
    gone = [p for p in log["raw_files"] if not os.path.exists(p)]
    if gone:
        notes.append(f"{len(gone)} raw file(s) named on the command line are no longer at that path, e.g. {gone[0]}")
    if not log["raw_files"]:
        notes.append("raw file paths not found on the logged command line (hive_path will come from the catalogue)")
    for f in log["fastas"]:
        if not os.path.isfile(f):
            notes.append(f"FASTA no longer at {f} (the .sne still embeds its entries)")
    if d["settings"] is None:
        notes.append("no ExperimentSetupOverview file: search settings will not be recorded")
    if d["conditions"] is None:
        notes.append("no ConditionSetup.tsv")
    if do_link and not miss:
        lc = link_check(d["report"], d["xic_dbs"])
        facts["link"] = lc
        if lc["runs_without_db"]:
            problems.append(f"{len(lc['runs_without_db'])} report run(s) have no XIC db: {lc['runs_without_db'][:3]}")
        if lc["dbs_without_run"]:
            notes.append(f"{len(lc['dbs_without_run'])} XIC db(s) match no report run: {lc['dbs_without_run'][:3]}")
        bad = {r: v for r, v in lc["runs"].items() if v["identified"] != v["identified_in_db"]}
        if bad:
            r, v = next(iter(bad.items()))
            problems.append(f"{len(bad)} run(s) have identified precursors with no traces, e.g. {r}: "
                            f"{v['identified_in_db']:,} of {v['identified']:,} (the report and the XIC dbs "
                            f"are not from the same load of the experiment)")
        nraw = len(log["raw_files"])
        if nraw and nraw != len(lc["runs"]):
            notes.append(f"command line names {nraw} raw files, the report has {len(lc['runs'])} runs")
    if conn is not None:
        bases = {os.path.basename(p.rstrip("/")) for p in log["raw_files"]}
        mine, others = known_in_fran(conn, d["sne"], bases)
        facts["already_ingested"] = mine
        facts["other_searches_of_these_runs"] = others
        if mine:
            notes.append(f"FRAN already holds this .sne as search {mine[0]}: --apply would replace it")
        for o in others:
            notes.append(f"FRAN holds another search of {o[4]} of these runs: {o[1]} "
                         f"({o[2]} {o[3] or ''}, {o[5]} runs, id {o[0][:8]}). This one is stored beside it.")
    return problems, notes, facts


# --- apply --------------------------------------------------------------------------------------

def search_params(d, log):
    rec = {"source": "hive_sn_ingest", "spectronaut_version": log["version"], "command": log["command"],
           "raw_files": log["raw_files"], "fastas": log["fastas"], "run_dir": d["run_dir"],
           "search": read_time_file(os.path.join(d["run_dir"], "search_time.txt")),
           "fran_report_export": read_time_file(os.path.join(d["run_dir"], "fran_time.txt"))}
    for key in ("settings", "conditions"):
        p = d[key]
        if p and os.path.getsize(p) < 2_000_000:
            rec[key + "_file"] = os.path.basename(p)
            rec[key + "_text"] = open(p, encoding="utf-8", errors="replace").read()
    return rec


def record_params(conn, sid, rec, ended):
    """Fill search_params_json and completed_at ONLY where NULL: never overwrite what is there."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE delimp_searches
                          SET search_params_json = COALESCE(search_params_json, %s::jsonb),
                              completed_at = COALESCE(completed_at, %s::timestamp AT TIME ZONE 'America/Los_Angeles')
                        WHERE id = %s""", (json.dumps(rec), ended, sid))
    conn.commit()


def run_step(cmd, log_path):
    t0 = time.time()
    with open(log_path, "w") as lf:
        rc = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT).returncode
    tail = open(log_path, encoding="utf-8", errors="replace").read()
    return rc, int(time.time() - t0), tail


def apply(d, a, conn, log):
    import sne_one as S                      # the archive + marker helpers; pure functions on any OS
    import search_fingerprint as SF
    py, name = sys.executable, a.name or d["name"]
    logs = os.path.join(d["run_dir"], "fran_ingest_logs")
    os.makedirs(logs, exist_ok=True)

    cmd = [py, os.path.join(HERE, "corpus_ingest.py"), d["report"], "--engine", "spectronaut",
           "--name", name, "--output-dir", d["sne"], "--bulk-copy"]
    if a.organism_name:
        cmd += ["--organism-name", a.organism_name]
    if a.taxon:
        cmd += ["--taxon", str(a.taxon)]
    if a.allow_duplicate:
        cmd += ["--allow-duplicate"]
    conn.close()                              # not held open across an ingest that can run for hours
    if a.resume:
        print("step 1 skipped (--resume): using the search FRAN already holds under this .sne", flush=True)
    else:
        rc, el, out = run_step(cmd, os.path.join(logs, "corpus_ingest.log"))
        print(f"step 1 corpus_ingest rc={rc} in {el}s", flush=True)
        if "DUPLICATE of an already-ingested search" in out:
            print("  corpus_ingest refused: FRAN holds a search with the same raw files and precursor count. "
                  "Nothing written. Re-run with --allow-duplicate only if this is a deliberate second search.")
            return 3
        if rc != 0:
            print("  FAILED, see fran_ingest_logs/corpus_ingest.log; nothing archived"); return 2
    from fran_queue import _conn
    conn = _conn()
    with conn.cursor() as cur:
        cur.execute("SELECT id::text, n_precursors_total FROM delimp_searches WHERE output_dir=%s", (d["sne"],))
        row = cur.fetchone()
    conn.commit()
    if not row or not row[1]:
        print("  no search row with precursors under this .sne; stopping before the archive"); return 2
    sid, nprec = row
    print(f"  search_id={sid} n_precursors={nprec}", flush=True)

    try:                                      # extra information: never fail an ingest on it
        record_params(conn, sid, search_params(d, log), log["ended"])
        print("step 2 settings, command line, timings and completed_at recorded (where they were NULL)", flush=True)
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"step 2 NOT recorded: {str(e)[:200]}", flush=True)

    try:
        return archive_and_lane(d, a, conn, S, SF, sid, nprec, py, logs)
    except Exception as e:  # noqa: BLE001
        print(f"FAILED after the ingest: {type(e).__name__}: {str(e)[:300]}\n"
              f"The search is in FRAN (id {sid}); re-run with --apply --resume to finish the archive and "
              f"the lane without ingesting again.", flush=True)
        return 5


def archive_and_lane(d, a, conn, S, SF, sid, nprec, py, logs):
    dest = S.copy_report_to_flinders(d["report"], d["sne"], REPORTS_ROOT)
    for key in ("settings", "analysis_log"):            # the search's own, not the re-export's
        p = d[key]
        if p:
            tgt = os.path.join(os.path.dirname(dest), "search_" + os.path.basename(p))
            if not os.path.isfile(tgt):
                import shutil
                shutil.copyfile(p, tgt + ".part"); os.replace(tgt + ".part", tgt)
    n, gb = S.copy_xic_dbs_to_flinders(d["xic_dir"], dest)
    print(f"step 3 archived report + {n} XIC dbs ({gb:.1f} GB) -> {os.path.dirname(dest)}", flush=True)

    fp = None
    try:
        fp = SF.fingerprint(dest)
        stored = SF.store(conn, sid, fp, dest); conn.commit()
        if not stored:
            fp = None
            print("  fingerprint not stored (no fingerprint table)")
    except Exception as e:                               # never fail an ingest on the fingerprint
        conn.rollback(); fp = None
        print(f"  fingerprint not stored: {e}")
    S.write_search_marker(dest, sid, d["sne"], nprec, fp)
    print("step 4 FRAN_SEARCH.json written" + (", fingerprint stored" if fp else ""), flush=True)

    if a.no_xic_lane:
        print("step 5 skipped (--no-xic-lane)"); return 0
    with tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False, dir=logs) as fh:
        fh.write(f"{sid}\t{dest}\t{os.path.join(os.path.dirname(dest), S.XIC_SUBDIR)}\n")
    rc, el, out = run_step([py, "-u", os.path.join(HERE, "fill_spectronaut_xic_lanes.py"), "--apply",
                            "--pairs", fh.name], os.path.join(logs, "xic_lane.log"))
    os.unlink(fh.name)
    ok = rc == 0 and '"registered": 1' in out
    print(f"step 5 chromatogram lane rc={rc} in {el}s: {'registered' if ok else 'NOT registered, see xic_lane.log'}")
    print("the spectrum lane is built by the nightly fill_spectrum_lanes job from the archived report")
    return 0 if ok else 4


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--result-dir", help="the results/<stamp>_<name> folder, when the run has several whole ones")
    ap.add_argument("--name", help="search name in FRAN (default: the run directory's name)")
    ap.add_argument("--organism-name")
    ap.add_argument("--taxon", type=int)
    ap.add_argument("--apply", action="store_true", help="write to FRAN and the archive (default: check only)")
    ap.add_argument("--allow-duplicate", action="store_true",
                    help="a deliberate second search of runs FRAN already holds with the same counts")
    ap.add_argument("--resume", action="store_true",
                    help="with --apply: the search is already in FRAN under this .sne; skip the ingest "
                         "and finish the archive, marker and lane")
    ap.add_argument("--no-xic-lane", action="store_true")
    ap.add_argument("--no-link-check", action="store_true", help="skip the report-to-XIC check (not with --apply)")
    ap.add_argument("--no-db", action="store_true", help="check the files only, without asking FRAN")
    ap.add_argument("--check-json", action="store_true")
    a = ap.parse_args()
    if a.apply and (a.no_link_check or a.no_db):
        ap.error("--apply needs the link check and the database")
    d = discover(a.run_dir, a.result_dir)
    conn = None
    if not a.no_db:
        from fran_queue import _conn
        conn = _conn()
    problems, notes, facts = check(d, conn, do_link=not a.no_link_check)
    if a.check_json:
        print(json.dumps({"found": {k: v for k, v in d.items() if k != "xic_dbs"}, "problems": problems,
                          "notes": notes, "facts": facts}, indent=1, default=str))
    else:
        print(f"run      {d['run_dir']}\nsne      {d['sne']}\nreport   {d['report']}\nxic dbs  {len(d['xic_dbs'])} in {d['xic_dir']}")
        for k in ("version", "report_gb", "sne_gb", "xic_gb", "started", "ended", "fastas"):
            if k in facts:
                print(f"{k:<9}{facts[k]}")
        for r, v in (facts.get("link", {}).get("runs") or {}).items():
            print(f"  {r}: identified {v['identified']:,}, with traces {v['identified_in_db']:,}, db holds {v['db_fgids']:,}")
        for n in notes:
            print("note:    " + n)
        for p in problems:
            print("PROBLEM: " + p)
    if problems:
        print(f"{len(problems)} problem(s): not ingestable as it stands"); return 1
    if a.resume and not (facts.get("already_ingested") or [None, 0])[1]:
        print("--resume: FRAN holds no search with precursors under this .sne"); return 1
    if not a.apply:
        print("checks passed. Dry run: nothing written. --apply ingests, archives and builds the chromatogram lane.")
        return 0
    return apply(d, a, conn, read_analysis_log(d["analysis_log"]))


if __name__ == "__main__":
    raise SystemExit(main())
