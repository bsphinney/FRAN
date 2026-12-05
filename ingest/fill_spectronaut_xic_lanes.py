"""fill_spectronaut_xic_lanes.py — write the chromatogram (XIC) lane for Spectronaut searches whose
XIC databases have reached Flinders.

WHY. Measured 2026-11-25: 2 of 2,222 Spectronaut searches had an XIC lane. A Spectronaut XIC lane is
built from the report plus the "All XIC" SQLite files (one <run>.xic.db per raw file). Those files
live on the Windows computers, and nothing brought them to Hive. sne_one.py now copies them to

    FRAN_reports/<sne name>/<export folder>/xic_dbs/   +   COMPLETE.txt (written last)

next to the archived report, and this job turns each complete set into a lane.

WHAT IS IN THE LANE: EVERY trace in the XIC dbs (build_full), not only the identified ones. Each db
holds a trace for every library precursor in every run, plus decoys; `identified` is true for the
rows that are targets at q <= 0.01 in that run (what xic_lance.process_one keeps, about a third on
the one large set measured). A precursor not in the report for a run has no rt/im/q_value there;
one in the report for no run at all has no sequence either, only its xicdbid. Compressed with zstd.
The site reads only DIA-NN chromatogram lanes (app/observed_xic.py), so it never sees these.

WHAT IT DOES, per Spectronaut search with no row in delimp_xic_lane:
  write   an archived report has xic_dbs/COMPLETE.txt beside it -> xic_lance.process_one, in a child
          process (one at a time), a chunk of precursors at a time, into
          <xic_lance>/.incoming.<job>/, then RENAMED to <name>__<sid8>.xic.lance and registered.
  adopt   the dataset is already at its final path but not in the registry (the job was preempted
          between the rename and the registration): it is re-read and registered, never rewritten.
  free    ONLY with FRAN_SN_XIC_FREE_DBS=1, and only for a lane BUILT in this run that covers every
          run of the search: the *.xic.db copies beside the archived report are deleted
          (COMPLETE.txt stays, LANE_BUILT.txt is added). Off by default.

NOT LOSSLESS IN THREE WAYS (read_xic_db / report_index, unchanged): a trace with no data points is
dropped; a report row with no q-value gives its precursor no identity; and a precursor the report
never lists has is_decoy NULL (unknown), not false. `n_precursors` in the registry is the IDENTIFIED
count, the number the health scan compares with the search.
  (none)  no complete XIC set on Flinders: counted, nothing attempted. Most searches: the XICs were
          never exported from Spectronaut.

SAFETY. xic_lance.process_one writes with mode="overwrite" to <search_name>.xic.lance, so two
searches with one name would replace each other. This job never lets it write at a final path: the
dataset is built in this job's own incoming folder and renamed to a path that carries the search id,
and an existing path is never replaced. Dry run unless --apply. A search that fails 3 times is parked.

  python fill_spectronaut_xic_lanes.py                 # plan only
  python fill_spectronaut_xic_lanes.py --apply --max 10
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fill_spectrum_lanes as F  # noqa: E402 -- report lookup, Db wrapper, child runner: one definition

XIC_LANCE = os.environ.get("FRAN_XIC_LANCE_DIR", "/quobyte/proteomics-grp/brett/glendon/xic_lance")
D = os.environ.get("FRAN_SN_XIC_FILL_DIR", "/quobyte/proteomics-grp/brett/scratch/fran_health/sn_xic_lane")
XIC_SUBDIR, XIC_DONE = "xic_dbs", "COMPLETE.txt"       # the names sne_one.py writes
MAX_ATTEMPTS = 3
REPORTS_ROOT = os.environ.get("FRAN_REPORTS_ROOT", "/nfs/lssc0/flinders/proteomics/Data/FRAN_reports")
# OFF unless asked for: nothing is deleted from the share until a person has decided the lanes are
# what is wanted.
KEEP_DBS = os.environ.get("FRAN_SN_XIC_FREE_DBS", "0") != "1"


def free_xic_dbs(xic_dir, lance_path, root=None):
    """Delete the *.xic.db copies in ONE archived xic_dbs folder once its lane exists. Only a folder
    named xic_dbs, under the report archive, holding COMPLETE.txt; only *.xic.db / *.sqlite files.
    Returns (files, GB) removed."""
    root = os.path.realpath(root or REPORTS_ROOT)
    d = os.path.realpath(xic_dir)
    if (os.path.basename(d) != XIC_SUBDIR or not d.startswith(root + os.sep)
            or not os.path.isfile(os.path.join(d, XIC_DONE))):
        return 0, 0.0
    with open(os.path.join(d, "LANE_BUILT.txt.part"), "w") as fh:
        fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')}\n{lance_path}\n")
    os.replace(os.path.join(d, "LANE_BUILT.txt.part"), os.path.join(d, "LANE_BUILT.txt"))
    n = b = 0
    for fn in os.listdir(d):
        f = os.path.join(d, fn)
        # exactly the names build_full reads: a file it never read is never deleted
        if (fn.endswith((".xic.db", ".sqlite")) and not fn.startswith("._")
                and os.path.isfile(f) and not os.path.islink(f)):
            b += os.path.getsize(f); os.remove(f); n += 1
    return n, b / 1e9


CHUNK = 20000          # precursors per write: one db can hold millions of traces
_RUN_ONLY = ("run", "rt", "im", "q_value")      # measured in ONE run; never borrowed from another


def full_schema():
    """xic_lance.SCHEMA plus `identified`, zstd on every column (measured 1.6-2.1x smaller, 2026-11-25)."""
    import pyarrow as pa
    import xic_lance as xln
    md = {"lance-encoding:compression": "zstd"}

    def deep(typ):
        if pa.types.is_list(typ):
            return pa.list_(pa.field(typ.value_field.name, deep(typ.value_type), metadata=md))
        return typ
    fields = [pa.field(f.name, deep(f.type), metadata=md) for f in xln.SCHEMA]
    return pa.schema(fields + [pa.field("identified", pa.bool_(), metadata=md)])


def full_row(fg, traces, run, db, rec, ident, sid, name):
    """One lane row for one precursor in one run. rec: this run's report row or None. ident: the
    precursor's run-independent identity from any run of the report, or None (never in the report:
    a decoy, or a library precursor identified nowhere)."""
    import xic_lance as xln
    src = rec or ident or {}
    own = rec or {}
    q = xln._num(own.get("q_value"))
    decoy = xln._truthy(src.get("is_decoy")) if src else None      # never in the report: unknown, not "target"
    ms1 = sum(1 for t in traces if t["ms_level"] == 1)
    return {
        "search_id": str(sid), "search_name": name, "raw_path": db, "run": run, "xicdbid": fg,
        "stripped_seq": src.get("stripped_seq"), "modified_seq": src.get("modified_seq"),
        "charge": int(xln._num(src.get("charge")) or 0), "precursor_mz": xln._num(src.get("precursor_mz")),
        "rt": xln._num(own.get("rt")), "im": xln._num(own.get("im")), "q_value": q,
        "is_decoy": decoy, "protein_group": src.get("protein_group"), "genes": src.get("genes"),
        "n_traces": len(traces), "n_ms1": ms1, "n_ms2": len(traces) - ms1,
        "trace_label": [t["label"] for t in traces], "trace_ms_level": [t["ms_level"] for t in traces],
        "trace_rank": [t["rank"] for t in traces], "trace_rt": [t["rt"] for t in traces],
        "trace_intensity": [t["i"] for t in traces],
        "identified": bool(rec is not None and q is not None and q <= 0.01 and decoy is False),
    }


def db_run(fn):
    """Run name of an XIC db file name."""
    for suf in (".xic.db", ".sqlite"):
        if fn.endswith(suf):
            return fn[: -len(suf)]
    return fn


def runs_without_db(report_runs, db_files):
    """Report runs (any spelling) that have no XIC db among db_files, normalised and sorted."""
    return sorted(F.run_set(report_runs) - F.run_set(db_run(os.path.basename(f)) for f in db_files))


def build_full(report, xic_dir, lance_path, sid, name, require_all_runs=False):
    """EVERY trace in the XIC dbs -> one Lance dataset, written a chunk at a time. Unlike
    xic_lance.process_one (targets at q <= 0.01 only) nothing is dropped: `identified` marks the
    rows process_one would have kept. Returns dict(n_rows, n_identified, n_traces, dbs, skipped)."""
    import glob
    import sqlite3
    import lance
    import pyarrow as pa
    import xic_lance as xln
    idx, err = xln.report_index(report, q_max=float("inf"), keep_decoys=True)
    if err:
        raise ValueError(err)
    ident = {}
    for per_run in idx.values():
        for fg, r in per_run.items():
            ident.setdefault(fg, {k: v for k, v in r.items() if k not in _RUN_ONLY})
    dbs = sorted(d for d in glob.glob(os.path.join(xic_dir, "*.xic.db")) + glob.glob(os.path.join(xic_dir, "*.sqlite"))
                 if not os.path.basename(d).startswith("._"))
    if not dbs:
        raise ValueError(f"no *.xic.db / *.sqlite under {xic_dir}")
    if require_all_runs:
        # A set exported by hand has no COMPLETE.txt: nothing says the folder is whole, so it must
        # hold a db for EVERY run of its own report. Checked before anything is read or written.
        nodb = runs_without_db(idx, dbs)
        if nodb:
            raise RuntimeError(f"{len(nodb)} run(s) of the report have no XIC db (e.g. {nodb[:2]}): an incomplete set")
    schema = full_schema()
    st = dict(n_rows=0, n_identified=0, n_traces=0, dbs=len(dbs), runs=set(), report_runs=F.run_set(idx))
    wrote = [False]

    def flush(rows):
        if rows:
            lance.write_dataset(pa.Table.from_pylist(rows, schema=schema), lance_path,
                                mode="append" if wrote[0] else "create")
            wrote[0] = True
            rows.clear()

    for db in dbs:
        run = db_run(os.path.basename(db))
        idx_run = idx.get(run)
        if idx_run is None:
            # Every row of this db would lose its rt, q-value and identified flag. Not a lane.
            raise RuntimeError(f"XIC db {os.path.basename(db)} matches no run (R.FileName) of the report: "
                               f"the wrong report for these dbs, or a renamed file")
        st["runs"].add(F.norm_run(run))
        rows = []
        try:
            for fg, traces in xln.read_xic_db(db, None):
                row = full_row(fg, traces, run, db, idx_run.get(fg), ident.get(fg), sid, name)
                rows.append(row)
                st["n_rows"] += 1; st["n_traces"] += len(traces); st["n_identified"] += row["identified"]
                if len(rows) >= CHUNK:
                    flush(rows)
            flush(rows)
        except (sqlite3.Error, OSError) as e:
            # A db that cannot be read to the end is not half-kept: a lane missing part of a run
            # must not look complete. Fail the search; it is retried, then parked for a person.
            raise RuntimeError(f"unreadable XIC db {os.path.basename(db)}: {str(e)[:120]}")
    if not wrote[0]:
        raise RuntimeError("the XIC dbs hold no traces")
    index_by_peptide(lance_path)
    return st


def index_by_peptide(lance_path):
    """A full lane is ~1M rows per search and the site asks it for ONE peptide: without an index
    every lookup scans the file (15 s on the bat Plate 8 lane; 1-5 s with it, 0.01 s for a peptide
    that is absent; 2.4 s to build, 5 MB). Never fatal: an unindexed lane is slow, not wrong."""
    import lance
    try:
        lance.dataset(lance_path).create_scalar_index("stripped_seq", index_type="BTREE", replace=True)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  WARNING: peptide index not built for {os.path.basename(lance_path)}: {str(e)[:120]}", flush=True)
        return False


def describe(lance_path, sid):
    """Re-read a dataset at its final path: what register() needs, and proof it opens."""
    import lance
    import pyarrow.compute as pc
    import xic_lance as xln
    ds = lance.dataset(lance_path)
    full = "identified" in ds.schema.names
    cols = ["search_id", "n_traces", "run"] + (["identified"] if full else [])
    sids, runs, n_rows, n_tr, n_id = set(), set(), 0, 0, 0
    for b in ds.scanner(columns=cols, batch_size=100_000).to_batches():      # never the whole dataset
        n_rows += b.num_rows
        sids |= set(pc.unique(b.column("search_id")).to_pylist())
        runs |= F.run_set(pc.unique(b.column("run")).to_pylist())
        n_tr += int(pc.sum(b.column("n_traces")).as_py() or 0)
        if full:
            n_id += int(pc.sum(b.column("identified")).as_py() or 0)
    if not n_rows or sids != {str(sid)}:
        raise RuntimeError(f"{lance_path}: {n_rows} rows, search ids {sorted(map(str, sids))[:3]}, expected {sid}")
    return dict(ok=True, lance_path=lance_path, n_rows=n_rows, n_prec=(n_id if full else n_rows), n_traces=n_tr,
                n_identified=(n_id if full else None), md5=xln.dataset_md5(ds), version=int(ds.version),
                runs=sorted(runs))


def xic_set_for(report, isfile=os.path.isfile):
    """The complete XIC-db folder beside an archived report, or None."""
    d = os.path.join(os.path.dirname(report), XIC_SUBDIR)
    return d if isfile(os.path.join(d, XIC_DONE)) else None


SEARCH_MARKER = "FRAN_SEARCH.json"       # written by sne_one.py beside an archived report


def marker_sid(report):
    """The search id in FRAN_SEARCH.json beside a report, or None (no marker, or unreadable)."""
    try:
        with open(os.path.join(os.path.dirname(report), SEARCH_MARKER)) as fh:
            v = json.load(fh).get("search_id")
        return str(v) if v else None
    except (OSError, ValueError, AttributeError):
        return None


def final_path(search_name, sid, root=None):
    return os.path.join(root or XIC_LANCE, f"{F._safe(F._strip_ts(search_name or 'search'))}__{str(sid)[:8]}.full.xic.lance")


def plan(searches, state, find_reports=F.find_reports, has_set=xic_set_for, exists=os.path.lexists,
         marker=marker_sid):
    """searches: dicts sid, name, output_dir, n. Returns (jobs, skipped counts)."""
    jobs, skipped = [], {}

    def skip(why):
        skipped[why] = skipped.get(why, 0) + 1

    for s in searches:
        st = state.get(s["sid"], {})
        if st.get("attempts", 0) >= MAX_ATTEMPTS:
            skip("parked"); continue
        names = F.candidate_names(s["name"], None, s["output_dir"], None)
        sets = [(r, has_set(r)) for r in find_reports(names, s["output_dir"]) if has_set(r)]
        if not sets:
            skip("no_xic_dbs_on_flinders"); continue
        # Reports are found by NAME. A marker beside one that names ANOTHER search rules that folder
        # out; the next folder of the same name may still be this search's.
        pair = next((p for p in sets if marker(p[0]) in (None, str(s["sid"]))), None)
        if not pair:
            skip("folder_belongs_to_another_search"); continue
        out = final_path(s["name"], s["sid"])
        # A dataset only reaches its final path by rename AFTER a complete write, so one found there
        # without a registry row is whole: adopt it (re-read, register), never rewrite it.
        jobs.append(dict(sid=s["sid"], name=s["name"], n=s["n"], report=pair[0], xic_dir=pair[1], out=out,
                         adopt=bool(exists(out))))
    return jobs, skipped


def read_pairs(path):
    """--pairs file: one `search id <TAB> report <TAB> XIC-db folder` per line (# = comment). For XIC
    sets a person exported from Spectronaut long ago, which sit in the customer's own export folder
    on Flinders and not under the report archive. Those folders are read and never changed."""
    out = {}
    with open(path) as fh:
        for n, ln in enumerate(fh, 1):
            ln = ln.rstrip("\n")
            if not ln.strip() or ln.startswith("#"):
                continue
            f = ln.split("\t")
            if len(f) != 3 or not all(x.strip() for x in f):
                raise ValueError(f"{path} line {n}: expected 3 tab-separated fields")
            sid = f[0].strip()
            if sid in out:
                raise ValueError(f"{path} line {n}: search {sid} is listed twice")
            out[sid] = (f[1].strip(), f[2].strip())
    return out


def plan_pairs(searches, state, pairs, exists=os.path.lexists, isfile=os.path.isfile, isdir=os.path.isdir):
    """Like plan(), for the searches named in a --pairs file. A search not in `searches` already has
    a lane (or is not a Spectronaut search with precursors): it is skipped, never rewritten."""
    jobs, skipped = [], {}

    def skip(why):
        skipped[why] = skipped.get(why, 0) + 1

    by = {s["sid"]: s for s in searches}
    for sid, (report, xic_dir) in pairs.items():
        s = by.get(sid)
        if s is None:
            skip("has_a_lane_or_unknown"); continue
        if state.get(sid, {}).get("attempts", 0) >= MAX_ATTEMPTS:
            skip("parked"); continue
        if not isfile(report) or not isdir(xic_dir):
            skip("report_or_folder_missing"); continue
        out = final_path(s["name"], sid)
        jobs.append(dict(sid=sid, name=s["name"], n=s["n"], report=report, xic_dir=xic_dir, out=out,
                         adopt=bool(exists(out)), from_pairs=True))
    return jobs, skipped


def child(spec, jid):
    """Build one lane in this job's incoming folder and rename it into place (or adopt one already
    there), then re-read it. spec: JSON of a plan() job plus corpus_runs. Prints CHILD_RESULT."""
    with open(spec) as fh:                 # a file, not an argument: a search can have thousands of runs
        j = json.loads(fh.read())
    report, xic_dir, out, sid, name = j["report"], j["xic_dir"], j["out"], j["sid"], j["name"]
    inc = os.path.join(os.path.dirname(out), f"{INCOMING}{jid}")
    res = dict(ok=False)
    built = False
    try:
        corpus = set(j.get("corpus_runs") or [])
        if not corpus:
            raise RuntimeError("the search has no runs recorded (search_raw_files): cannot check that these "
                               "XIC dbs belong to it")
        if not os.path.lexists(out):
            # A requeue keeps the job id: a half-written dataset from before the preemption is here.
            shutil.rmtree(inc, ignore_errors=True)
            os.makedirs(inc, exist_ok=True)
            want = None if j.get("from_pairs") else complete_count(xic_dir)
            lpath = os.path.join(inc, os.path.basename(out))
            st = build_full(report, xic_dir, lpath, sid, name, require_all_runs=bool(j.get("from_pairs")))
            if not st["n_identified"]:
                raise RuntimeError(f"none of {st['n_rows']:,} precursors in the XIC dbs is identified in the "
                                   f"report: the wrong report for these dbs?")
            if want is not None and st["dbs"] != want:
                raise RuntimeError(f"{st['dbs']} XIC dbs read, COMPLETE.txt says {want}: an incomplete or stale set")
            # The archived report is found by NAME. A lane whose runs the search never had was built
            # from another analysis of the same name: do not keep it.
            extra = sorted(st["runs"] - corpus)
            if extra:
                raise RuntimeError(f"report/XIC runs the search does not have ({len(extra)}, e.g. {extra[:2]}): "
                                   f"a different analysis of the same name?")
            if os.path.lexists(out):
                raise RuntimeError(f"{out} appeared during the write; never replaced")
            os.rename(lpath, out)
            built = True
        res = describe(out, sid)
        missing = sorted(corpus - set(res["runs"]))
        res["built"] = built
        res["missing_runs"] = len(missing)
        if missing:
            print(f"  [xic] the lane lacks {len(missing)} of the search's {len(corpus)} runs, e.g. {missing[:2]}", flush=True)
    except Exception as e:  # noqa: BLE001
        res = dict(ok=False, error=repr(e)[:300])
    finally:
        shutil.rmtree(inc, ignore_errors=True)          # only ever this job's own incoming folder
    print("CHILD_RESULT " + json.dumps(res), flush=True)
    return 0 if res["ok"] else 1


INCOMING = ".incoming_snfull."


def complete_count(xic_dir):
    """The file count sne_one.py wrote in COMPLETE.txt ("N files"), or None when unreadable."""
    try:
        with open(os.path.join(xic_dir, XIC_DONE)) as fh:
            return int(fh.readline().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def sweep_incoming(root, jid, max_age_days=2, now=None):
    """Remove this job type's incoming folders left by jobs that were killed (a timeout does not
    run the child's clean-up). Only our own prefix, never this job's, never a recent one."""
    now = now or time.time()
    n = 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for e in names:
        d = os.path.join(root, e)
        if (e.startswith(INCOMING) and e != f"{INCOMING}{jid}" and os.path.isdir(d) and not os.path.islink(d)
                and now - os.path.getmtime(d) > max_age_days * 86400):
            shutil.rmtree(d, ignore_errors=True); n += 1
    return n


def run_child(args):
    """Run THIS script as a child (F.run_child would start fill_spectrum_lanes.py) and read its result."""
    r = subprocess.run([sys.executable, "-u", os.path.abspath(__file__)] + args, capture_output=True, text=True)
    for ln in reversed((r.stdout or "").splitlines()):
        if ln.startswith("CHILD_RESULT "):
            try:
                return json.loads(ln[len("CHILD_RESULT "):])
            except ValueError:
                break
    tail = " / ".join(((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-3:])[:400]
    return dict(ok=False, error=f"child rc={r.returncode} (no result; killed?) {tail}")


def gather(conn):
    cur = conn.cursor()
    cur.execute("""SELECT s.id::text, s.search_name, s.output_dir, s.n_precursors_total
                     FROM delimp_searches s
                    WHERE s.search_engine = 'spectronaut' AND s.n_precursors_total > 0
                      AND NOT EXISTS (SELECT 1 FROM delimp_xic_lane x WHERE x.search_id::text = s.id::text)
                    ORDER BY s.ingested_at""")
    return [dict(sid=r[0], name=r[1], output_dir=r[2], n=r[3]) for r in cur.fetchall()]


def load_state():
    f = os.path.join(D, "state.json")
    if not os.path.exists(f):
        return {}
    with open(f) as fh:                # an unreadable state file stops the run: never start from empty
        st = json.load(fh)
    if not isinstance(st, dict):
        raise ValueError(f"{f} is not a JSON object")
    return st


def save_state(state):
    os.makedirs(D, exist_ok=True)
    tmp = os.path.join(D, f"state.json.tmp.{os.getpid()}")
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, os.path.join(D, "state.json"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--max", type=int, default=10, help="lanes written per run (0 = no cap)")
    ap.add_argument("--budget-hours", type=float, default=0,
                    help="start no new lane after this many hours (0 = no limit)")
    ap.add_argument("--child", metavar="SPECFILE", help=argparse.SUPPRESS)
    ap.add_argument("--pairs", metavar="FILE",
                    help="build ONLY the searches listed here (search id, report, XIC-db folder; tab-separated) "
                         "instead of looking in the report archive")
    a = ap.parse_args()
    jid = os.environ.get("SLURM_JOB_ID", f"local{os.getpid()}")
    if a.child:
        sys.exit(child(a.child, jid))

    db = F.Db(F._connect)
    searches = db.run(gather)
    state = load_state()
    jobs, skipped = plan_pairs(searches, state, read_pairs(a.pairs)) if a.pairs else plan(searches, state)
    todo = jobs[:a.max] if a.max else jobs
    print(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "job": jid, "apply": a.apply,
                      "spectronaut_without_xic_lane": len(searches), "writable": len(jobs),
                      "selected": len(todo), "skipped": skipped}), flush=True)
    if not a.apply:
        for j in todo:
            print(f"  would {'adopt' if j['adopt'] else 'write'} {j['out']}  <- {j['xic_dir']}")
        return 0
    os.makedirs(D, exist_ok=True)
    import xic_lance as xln
    db.run(lambda c: xln.ensure_registry(c))
    swept = sweep_incoming(XIC_LANCE, jid)
    if swept:
        print(f"removed {swept} incoming folder(s) left by killed jobs", flush=True)
    n_ok = n_fail = 0
    started = time.time()
    specf = os.path.join(D, f"spec_{jid}.json")
    for j in todo:
        if a.budget_hours and time.time() - started > a.budget_hours * 3600:
            print(f"time budget of {a.budget_hours:g} h used: {len(todo) - n_ok - n_fail} lane(s) left for the next run", flush=True)
            break
        t0 = time.time()
        try:
            runs = db.run(lambda c: F.corpus_runs(c, j["sid"]))
            with open(specf, "w") as fh:
                json.dump(dict(j, corpus_runs=runs), fh)
            r = run_child(["--child", specf])
        except Exception as e:  # noqa: BLE001 -- one search must not end the night for the rest
            r = dict(ok=False, error=f"could not start: {e!r}"[:300])
        if r.get("ok"):
            try:
                db.run(lambda c: xln.register(c, j["sid"], j["name"], r["lance_path"], r["n_prec"],
                                              r["n_traces"], r["md5"], r["version"]))
            except Exception as e:  # noqa: BLE001
                r = dict(ok=False, error=f"written but NOT registered ({e!r}); left at {j['out']}")
        if r.get("ok"):
            n_ok += 1
            state.pop(j["sid"], None)
            freed = "XIC dbs kept"
            if j.get("from_pairs"):
                freed = "XIC dbs left where they are (a set named in --pairs is never deleted)"
            elif not KEEP_DBS and not (r.get("built") and not r.get("missing_runs")):
                freed = "XIC dbs kept (the lane was adopted, or lacks runs of the search)"
            elif not KEEP_DBS:
                try:
                    nf, gb = free_xic_dbs(j["xic_dir"], r["lance_path"])
                    freed = f"{nf} XIC dbs removed from the share ({gb:.1f} GB)"
                except OSError as e:
                    freed = f"XIC dbs NOT removed ({e!r})"
            print(f"--- {j['name']} registered: {r.get('n_rows', 0):,} precursor-run rows, {r['n_prec']:,} "
                  f"identified (the search has {j['n']:,}), "
                  f"{r['n_traces']:,} traces, {int(time.time()-t0)}s; {freed}", flush=True)
        else:
            n_fail += 1
            st = state.setdefault(j["sid"], {})
            st["attempts"] = st.get("attempts", 0) + 1
            st["last_error"] = r.get("error")
            print(f"--- {j['name']} FAILED (attempt {st['attempts']}): {r.get('error')}", flush=True)
        save_state(state)
        F.append_jsonl(os.path.join(D, f"outcomes_{jid}.jsonl"),
                       dict(sid=j["sid"], name=j["name"], out=j["out"], **r))
    print(json.dumps({"job": jid, "registered": n_ok, "failed": n_fail}), flush=True)
    return 0 if not n_fail else 1


if __name__ == "__main__":
    sys.exit(main())
