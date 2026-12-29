"""corpus_diann_drip.py — submit the corpus-wide DIA-NN re-search as a paced drip, resumably.

THE JOB. 1,337 Spectronaut raw sets / 14,478 runs / ~140,400 CPU-hours, from
CORPUS_WORKLIST.tsv. At 100 sustained CPUs that is about six weeks of wall clock, so this is
not a script you run once and watch: it is fired repeatedly by cron, does a little each time,
and survives a reboot, a cancelled job, a full queue and a month of elapsed time.

WHY A DRIP AND NOT ONE BIG SUBMISSION
  * A monolith occupies a shared cluster continuously with no natural pause, and a failure
    part-way means restarting it.
  * The 9.7 CPU-h/run figure comes from 26 pilot searches with a median of 14 runs, against a
    corpus median of 6. Small sets amortise step 1 worse, so the real cost may be higher — a
    paced run discovers that in week one instead of after committing everything.
  * Backpressure means the rate self-adjusts to how busy the partition is, rather than us
    guessing right once.

WHY THE UNIT IS A RAW SET, NOT A SEARCH. 2,094 Spectronaut searches collapse to 1,462 distinct
sets of raws; 415 sets have been searched two or more times, one of them eight. DIA-NN's output
depends on the raws and the parameters, not on how many times Spectronaut was pointed at them,
so searching per-search would run identical work up to eight times. That is ~73,600 CPU-hours.

WHY THE ORDER IS BY COHORT. A cohort is (instrument, measured DIA isolation range) — searches
that can share one predicted spectral library. plan_speclib_batch.py deduplicates the library
build across a batch, so a batch drawn from ONE cohort builds the library once and every other
member waits on that build instead of repeating it. A batch drawn in arrival order shares
nothing. CORPUS_WORKLIST.tsv is pre-ordered largest-cohort-first for exactly this reason, and
this script takes contiguous slices of it.

THE m/z RANGE IS THE MEASURED ONE. --min-pr-mz/--max-pr-mz come from CORPUS_PROBE.tsv, which
reads the isolation windows out of each raw. They are NOT raw_files.mass_range_min/max: on
Bruker that column is the instrument's full acquisition range, on Thermo the MS1 scan range.
Measured on one timsTOF Pro run the column says 100–1700 and the method isolated 268.59–1218.59.
The cache keys on these values EXACTLY, so a wrong one silently reuses a library covering a span
that was never acquired — nothing fails, identifications are simply missing.

STATE. One row per raw set in a JSON file, so progress is answerable at any moment and a
re-fire never resubmits what is already running. Never infer "done" from report.parquet
existing: it exists while step 5 is still writing it, which nearly caused a partial ingest on
2026-09-22. Completion means no job from the set's jobs.txt is still in the queue.

    python ingest/corpus_diann_drip.py --status
    python ingest/corpus_diann_drip.py --dry-run
    python ingest/corpus_diann_drip.py --submit          # one firing; safe under cron with flock
"""
import argparse
import csv
import functools
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import time

print = functools.partial(print, flush=True)                      # noqa: A001

ROOT = "/nfs/lssc0/flinders/proteomics/Data/FRAN_diann"
WORKLIST = os.path.join(ROOT, "CORPUS_WORKLIST.tsv")
PROBE = os.path.join(ROOT, "CORPUS_PROBE.tsv")
# MS1/MS2 resolving power per Orbitrap run, read from the .raw scan trailers by
# engines/bin/thermo_acq_probe.py (array job scratch/orbi_res_probe.sbatch, 2026-11-12). See
# orbitrap_resolution() for why the chain cannot run an Orbitrap set without it.
RESOLUTION = os.path.join(ROOT, "CORPUS_RESOLUTION.tsv")
ORBITRAP_WORDS = ("orbitrap", "exploris", "exactive", "fusion", "lumos", "eclipse")
OUT_ROOT = os.path.join(ROOT, "corpus_2026")
STATE = os.path.join(OUT_ROOT, "state.json")
FASTA_ROOT = os.path.join(ROOT, "_fasta")

STACK = "/quobyte/proteomics-grp/fran/pipeline-skill/stack-libcache/scripts"
TOOLS = "/quobyte/proteomics-grp/fran/engines/pilot_tools/tools.json"
# The DIA-NN binary itself. plan_speclib_batch forwards --diann straight through to
# diann_parallel.py, which REQUIRES it -- omitting it fails at batch_submit.sh, after the plan
# looks fine, which is a confusing place to find out. Taken from tools.json's "diann" key rather
# than hardcoded from a pilot sbatch, so the pinned version is the one that actually runs.
DIANN_BIN = "/quobyte/proteomics-grp/fran/engines/pilot_tools/diann/2.7.0/diann-2.7.0/diann-linux"
PY = "/quobyte/proteomics-grp/brett/envs/alphadia2/bin/python"
DIANN_VERSION = "2.7.0"

# Budget. `low` is the contended partition and the right home for a month-long background job;
# the pacing note measured 1,343 idle CPUs there. 100 sustained is a small fraction and leaves
# the cluster usable by everyone else, which matters over six weeks.
PARTITION, ACCOUNT, QOS = "low", "publicgrp", "publicgrp-low-qos"
# 100 was wrong, and wrong in the way that matters: it was BELOW the footprint of a single
# search, so the drip could never submit a second one while any search was running. Measured on
# the live run -- 3 searches submitted, 632 CPUs occupied, 1,325 of 1,337 sets never touched
# because every firing after the first found itself over the ceiling.
#
# The error was in the note below, which claimed a chain "never runs more than 64 at once". That
# is true of s3_assembly and s5_report, which are single 64-CPU jobs, and false of the steps that
# dominate: s2_firstpass and s4_finalpass are ARRAYS throttled at %20, each task taking
# THREADS_PER_FILE, so one search peaks near 20 x 16 = 320 CPUs. A ceiling of 100 against a peak
# of 320 is not a throttle, it is a stop.
#
# 800 clears one search's peak comfortably, lets several small sets (the corpus median is 6 runs,
# about 96 CPUs at step 2) run together, and still leaves most of a partition the pacing note
# measured at 1,343 idle CPUs. It is an emergency brake, which is what it should always have been.
CPU_CEILING = 800
# Separate from the CPU ceiling and doing a different job: the CPU count bounds what we OCCUPY,
# this bounds what we QUEUE.
# Raised from 12 after measuring what 12 actually occupies: 176 CPUs against a ceiling of 800,
# with 4,157 CPUs idle in the partition and every one of our pending jobs waiting on its OWN chain
# (squeue reason "Dependency"), not on the cluster. A search is five SEQUENTIAL steps, so it idles
# between them -- twelve in flight averaged ~15 active CPUs each. The queue-depth cap was sized as
# if searches occupy CPUs continuously; they do not. 50 is what it takes to approach the 800-CPU
# ceiling, and the ceiling is then the thing that actually throttles, which is what it is for.
MAX_SEARCHES_IN_FLIGHT = 50
# diann_parallel.py defaults --time-per-file to 2 hours, and plan_speclib_batch.py does not expose
# it, so every step-2/step-4 array task got a 2 h wall. That killed five chains on the first two
# days: one run of a 2-file set needed 2:00:10 while its partner finished in 0:29:56, the task hit
# the wall, and afterok then never released s3_assembly -- losing the whole search, including the
# hundreds of first-pass tasks that had already succeeded beside it. Run length varies by more
# than an order of magnitude across this corpus, so a wall sized for the median is a wall that
# silently destroys the tail.
TIME_PER_FILE_H = 8
THREADS_PER_FILE = 16
BATCH_MAX = 10            # sets generated per firing; one cohort slice, so they share a library


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def load_state():
    try:
        with open(STATE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(st):
    os.makedirs(OUT_ROOT, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh, indent=1, sort_keys=True)
    os.replace(tmp, STATE)          # atomic: a killed firing never leaves half a state file


def worklist():
    with open(WORKLIST) as fh:
        return list(csv.DictReader(fh, delimiter="\t"))


def probe_index():
    idx = {}
    with open(PROBE) as fh:
        for r in csv.DictReader(fh, delimiter="\t"):
            idx[r["run"]] = r
    return idx


@functools.lru_cache(maxsize=1)
def resolution_index():
    """{run: (ms1_res, ms2_res)} for the Orbitrap runs probed so far; {} if the table is absent."""
    idx = {}
    try:
        with open(RESOLUTION) as fh:
            for r in csv.DictReader(fh, delimiter="\t"):
                try:
                    idx[r["run"]] = (int(float(r["ms1_resolution"])), int(float(r["ms2_resolution"])))
                except (TypeError, ValueError):
                    pass                                 # probe error: left out, i.e. unknown
    except OSError:
        pass
    return idx


def orbitrap_resolution(row):
    """((ms1, ms2), None) for an Orbitrap set, (None, None) for anything else, (None, why) to skip.

    WHY THIS EXISTS. estimate_params.py can only fix (or plan to measure) an Orbitrap's mass
    accuracy if it is told the resolving power; CORPUS_PROBE.tsv never recorded it, so every
    Orbitrap cfg came out with mass accuracy on AUTO. The 5-step chain refuses AUTO -- DIA-NN
    would calibrate each file separately in each pass and the passes get stitched together -- and
    batch_submit.sh runs under `set -e`, so ONE such set aborted the whole 10-set batch, every
    firing: 2026-11-10..12, 146 failed firings, nothing submitted, 388 of the 521 remaining sets
    were Orbitrap. (The 34 Orbitrap sets already complete ran single-shot, where AUTO is valid.)

    The resolution comes from the .raw itself (scan trailer "FT Resolution:"), one value per run.
    Every run of the set must be probed and agree: the chain applies ONE mass accuracy to every
    file, so a set that mixes methods cannot be searched this way, and searching the probed subset
    would be the under-probed failure described in the batch loop.
    """
    inst = (row.get("instrument") or "").lower()
    if "astral" in inst or not any(w in inst for w in ORBITRAP_WORDS):
        return None, None                          # timsTOF etc.; Astral has a documented value
    res = resolution_index()
    runs = sorted(row.get("_runs") or ())
    got = {r: res[r] for r in runs if r in res}
    if len(got) < len(runs):
        return None, ("Orbitrap resolution not probed for %d of %d runs (%s); re-run "
                      "scratch/orbi_res_probe.sbatch, then delete this skip"
                      % (len(runs) - len(got), len(runs), os.path.basename(RESOLUTION)))
    pairs = sorted(set(got.values()))
    if len(pairs) != 1:
        return None, ("mixed Orbitrap resolutions within the set %s; the chain applies one mass "
                      "accuracy to every file -- split the set or search it single-shot" % pairs)
    return pairs[0], None


def cpus_in_flight():
    """This user's RUNNING CPUs — the backpressure signal.

    RUNNING ONLY, and that is a correction. The first version counted PENDING too, reasoning that
    our own queued work is already committed. Measured on the first real batch: three searches
    reported 564 CPUs against a ceiling of 100, which would have wedged the drip permanently after
    one firing.

    The reasoning was wrong because a 5-step chain is a DEPENDENCY chain. step1 -> 1b -> 2 -> 3 ->
    4 -> 5, each afterok on the last, so at most one step of a search ever runs at a time. Summing
    all five counts 188 CPUs for a search whose real peak is 64 (the assembly step). Four fifths of
    that total is work SLURM is holding back precisely so it does not consume the cluster.

    A pending queue is still a real cost to other users -- it takes scheduling priority -- so it is
    bounded separately by MAX_SEARCHES_IN_FLIGHT rather than by pretending it is occupancy.
    """
    r = sh(["bash", "-lc", "squeue -u $USER -h -t RUNNING -o '%C' 2>/dev/null"])
    n = 0
    for line in (r.stdout or "").splitlines():
        try:
            n += int(line.strip())
        except ValueError:
            pass
    return n


def searches_in_flight(st):
    """Searches whose chain has not finished. The bound on how much we queue, as opposed to how
    much we occupy -- a queue of our own pending chains still takes scheduling priority from
    everyone else even though it burns no CPU."""
    return sum(1 for v in st.values() if v.get("status") == "submitted")


# A set that fails the same way every time used to be resubmitted on every firing, for ever:
# `failed` is not in the done-set, and nothing counted. mt3-elastase ran ~80 times (trypsin rules on
# an elastase digest, 0 IDs at 1% FDR); one Orbitrap set failed batch_submit 105 times in two days
# and blocked every set batched with it. After MAX_ATTEMPTS tries a set is `parked` -- out of the
# worklist, with its last reason kept -- and the weekly health scan lists parked sets for a human.
# To retry one after fixing its cause, set its status back to "failed" and attempts to 0 (under
# the drip flock).
MAX_ATTEMPTS = 3
DONE_STATUSES = ("complete", "submitted", "skipped", "parked")


def attempts_of(st, sk):
    return int((st.get(sk) or {}).get("attempts") or 0)


def park_exhausted(st):
    """Park every set that has used up its attempts and is not running or done. Returns how many."""
    n = 0
    for sk, v in st.items():
        if v.get("status") in ("failed", "generated") and int(v.get("attempts") or 0) >= MAX_ATTEMPTS:
            v["reason"] = "parked after %d attempts; last: %s" % (v["attempts"], v.get("reason") or
                                                                "(batch never submitted)")
            v["status"] = "parked"
            v["parked_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            print(f"  PARKED {(v.get('name') or sk)[:52]} — {v['reason'][:160]}")
            n += 1
    return n


# Anything that is not a clean finish. CANCELLED is in here deliberately: a chain we cancelled
# because it had stranded is not a completed search, and must come back round for a retry.
BAD_STATES = ("FAILED", "TIMEOUT", "OUT_OF_MEMORY", "CANCELLED", "NODE_FAIL", "PREEMPTED",
              "BOOT_FAIL", "DEADLINE", "REVOKED", "SPECIAL_EXIT")


def chain_outcome(jobs, out_dir=None):
    """("running", None) | ("complete", None) | ("failed", why) for one search's chain.

    WHY THIS ASKS sacct RATHER THAN ONLY squeue. The old test was "is any job still queued", and
    absence-from-queue was read as success. It is not: a chain that DIED also has nothing queued.
    That recorded five OUT_OF_MEMORY single-shot searches as `complete` -- searches with no
    report.parquet at all -- and they would never have been retried, because `complete` is in the
    drip's done-set. Nothing caught it except the ingest drip refusing to ingest a report that did
    not exist. The queue answers "is it over"; only sacct answers "did it work".

    THE THIRD CASE, which is why this is not a two-line change. sacct records age out of SLURM's
    database, so an old chain returns NO rows at all -- indistinguishable, from sacct alone, from a
    chain that never ran. Treating "no records" as failure would resurrect every long-finished
    search on the next firing; treating it as success is the bug this function exists to fix. So
    when sacct is silent we fall back to the artefact: a search with a report.parquet finished, one
    without it did not.

    THE STRANDED CASE (2026-11-13). "Anything still queued" is not the same as "still running".
    When a step fails, every later step stays in the queue for ever as PENDING with reason
    DependencyNeverSatisfied: afterok can never be met, and Hive does not purge such jobs. The old
    test read those orphans as a live chain, so a dead search held an in-flight slot permanently.
    On 2026-11-13, 31 orphaned jobs from 10 dead chains (s1b_window probe failures) sat in the
    queue, and the drip logged "50 searches already in flight -- nothing submitted" all morning.
    So a chain whose ONLY queued jobs are DependencyNeverSatisfied is dead: cancel the orphans and
    report it failed, which also lets the attempt cap below see it.
    """
    #
    # ONE such job is enough. The first live test (2026-11-13 11:40) caught 1 of 10: only the step
    # right after the failure says DependencyNeverSatisfied; the steps after IT wait on a job that
    # is itself pending, so squeue says plain "Dependency". A chain is a straight line, so a step
    # that can never start means nothing after it can either -- cancel everything still queued.
    q = queued(jobs)
    if q:
        if not any(state == "PENDING" and reason == "DependencyNeverSatisfied"
                   for _, state, reason in q):
            return "running", None
        # A pending array prints as "25703003_[0-8%20]"; scancel wants the base id, and every task
        # of it is stranded alike.
        ids = sorted({jid.split("_[")[0] for jid, _, _ in q})
        sh(["bash", "-lc", "scancel %s 2>/dev/null" % " ".join(ids)])
        return "failed", ("stranded: an upstream step failed, so %d queued job(s) could never "
                          "start (DependencyNeverSatisfied); cancelled them" % len(q))
    if not jobs:
        return "failed", "no job ids recorded for this chain"

    r = sh(["bash", "-lc", "sacct -X -n -P -o JobID,State -j %s 2>/dev/null"
            % ",".join(str(j) for j in jobs)])
    states = {}
    for line in (r.stdout or "").splitlines():
        if "|" not in line:
            continue
        jid, st = line.split("|", 1)
        states[jid.strip()] = st.strip().split()[0]      # "CANCELLED by 1234" -> "CANCELLED"

    if not states:
        rp = os.path.join(out_dir or "", "report.parquet")
        if out_dir and os.path.exists(rp):
            return "complete", None
        return "failed", "no sacct records and no report.parquet (chain died, records aged out)"

    bad = sorted({v for v in states.values() if v in BAD_STATES})
    if bad:
        n = sum(1 for v in states.values() if v in BAD_STATES)
        return "failed", "%d of %d chain job(s) ended %s" % (n, len(states), "/".join(bad))
    if any(v not in ("COMPLETED",) for v in states.values()):
        return "running", None                            # PENDING/RUNNING that squeue just missed
    return "complete", None


def still_running(jobs):
    """True while ANY job id from this set's chain is in the queue.

    The completion test, and it is deliberately not "report.parquet exists": that file exists
    while step 5 is still writing it.
    """
    return bool(queued(jobs))


def queued(jobs):
    """[(job id, state, reason)] for every job of this chain still in the queue."""
    if not jobs:
        return []
    r = sh(["bash", "-lc", "squeue -h -j %s -o '%%i|%%T|%%r' 2>/dev/null"
            % ",".join(str(j) for j in jobs)])
    out = []
    for line in (r.stdout or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) == 3:
            out.append(tuple(parts))
    return out


def fasta_for(taxon):
    """The prepared FASTA for this taxon, or None. Never fetches: a drip firing is not the
    place to discover the internet is down. Missing taxa are reported by --status and fetched
    deliberately."""
    if not taxon:
        return None
    try:
        for d in sorted(os.listdir(FASTA_ROOT)):
            if d.endswith("_" + str(taxon)):
                vers = sorted(os.listdir(os.path.join(FASTA_ROOT, d)))
                for v in reversed(vers):
                    f = os.path.join(FASTA_ROOT, d, v, "search.fasta")
                    if os.path.exists(f):
                        return f
    except OSError:
        pass
    return None


def prepare(row, probes, chain=True, resolution=True):
    """Generate one search's params.cfg and raw list. Returns a batch entry, or (None, reason).

    chain=False is the single-shot path (one-run sets), where mass accuracy on AUTO is valid: an
    Orbitrap resolution is passed when known, but its absence is not a reason to skip.

    resolution=False withholds the Orbitrap resolution on purpose (the per-run mass accuracy
    route). With it, estimate_params plans `measure_with_diann` and run_search puts the same
    one-tolerance probe in front of the search that these sets already failed, then pins its
    result over --individual-mass-acc. Without it the plan is `auto`: no probe, nothing pinned."""
    name = "%s__%s" % (row["search_name"][:60].replace("/", "_").replace(" ", "_"),
                       row["setkey"][:8])
    dest = os.path.join(OUT_ROOT, name)
    wf = os.path.join(dest, "wf")
    os.makedirs(wf, exist_ok=True)

    fasta = fasta_for(row.get("taxon"))
    if not fasta:
        return None, "no prepared FASTA for taxon %s" % row.get("taxon")

    raws = [p["path"] for b, p in probes.items() if b in row["_runs"]]
    if not raws:
        return None, "no probed raw paths"
    rl = os.path.join(wf, "files.txt")
    with open(rl, "w") as fh:
        fh.write("\n".join(raws) + "\n")

    res, why = orbitrap_resolution(row)
    if why and chain:
        return None, why
    res_args = (["--ms1-resolution", str(res[0]), "--ms2-resolution", str(res[1])]
                if res and resolution else [])

    cfg = os.path.join(wf, "params.cfg")
    r = sh([PY, os.path.join(STACK, "estimate_params.py"),
            "--engine", "diann", "--acquisition", "DIA",
            "--instrument", row["instrument"] or "unknown",
            "--var-mods", "ox",
            # mc=2 matches what Spectronaut plainly allowed; the arm-1/arm-2 comparison showed
            # --missed-cleavages 1 accounted for 21.5% of the peptides DIA-NN appeared to miss.
            "--overrides", json.dumps({"--missed-cleavages": 2}),
            "--precursor-mz-range", row["dia_mz_lo"], row["dia_mz_hi"],
            "--fasta-meta", fasta + ".meta.json",
            *res_args,
            "--out", cfg])
    if r.returncode != 0 or not os.path.exists(cfg):
        return None, "estimate_params failed rc=%s %s" % (r.returncode, (r.stderr or "")[:120])
    # The chain refuses a cfg whose mass accuracy is left on AUTO, and that refusal aborts the
    # whole batch_submit.sh. Catch it here, per set, so it costs one skip instead of the batch.
    try:
        with open(cfg + ".rationale.json") as fh:
            plan = json.load(fh).get("mass_accuracy_plan")
    except (OSError, ValueError):
        plan = None
    if chain and plan == "auto":
        return None, ("mass accuracy left on auto (%s, resolution %s): the 5-step chain refuses it "
                      "and would abort the whole batch" % (row["instrument"], res or "unknown"))
    return {"name": name, "fasta": fasta, "cfg": cfg, "raw_list": rl,
            "out": os.path.join(dest, "output", "search")}, None


TOOLS_JSON = "/quobyte/proteomics-grp/fran/engines/pilot_tools/tools.json"
SEARCH_MEM = "192G"           # see the rewrite in submit_singles for why 64G is not enough
SINGLES_BATCH_MAX = 20


def _bundle_for(entry, row, dest_wf):
    """run_search.py requires a --bundle; diann_parallel.py does not, so the drip never wrote one.

    Mirrors what the pilot runs carry. Only the fields run_search reads are filled: the engine and
    its version, the FASTA, the acquisition, and the instrument, which decides the DIA-NN defaults
    for a Bruker .d versus a Thermo .raw.
    """
    inst = (row.get("instrument") or "").strip()
    klass = "timstof" if "timstof" in inst.lower() else "orbitrap"
    b = {"id": "diann_%s_dia" % klass, "name": "diann — %s (DIA)" % (inst or klass),
         "path": None, "acquisition": "DIA",
         "instruments": [inst] if inst else [], "instrument_class": klass,
         "instrument_label": inst or klass, "organism": None,
         "organism_taxid": int(row["taxon"]) if str(row.get("taxon") or "").isdigit() else None,
         "engine": {"name": "diann", "version": DIANN_VERSION},
         "fasta": {"path": entry["fasta"], "add_contaminants": True}}
    path = os.path.join(dest_wf, "workflow.manifest.json")
    with open(path, "w") as fh:
        json.dump(b, fh, indent=1)
    return path


# PER-RUN MASS ACCURACY. Step 1b of the chain measures one mass accuracy for the whole set and
# refuses when the probed runs disagree by more than 50% of their median (probe_window.py:
# "one acquisition method has one tolerance, or none"). 87 of the 102 sets parked in November 2026
# stopped there, all Orbitrap, typically 10 / 17 / 20 ppm on MS2. The refusal is right for the
# chain -- steps 3 and 5 reuse .quant files and need a single tolerance -- but it leaves the data
# unsearched. These sets go through ONE DIA-NN job instead, with --individual-mass-acc and
# --individual-windows, DIA-NN's own mode for runs that do not share a calibration: each run
# gets the tolerance and scan window DIA-NN measures on it. No value is guessed.
#
# A set takes this route only when its state row carries route_next == PER_RUN, which
# requeue_parked.py sets from the step-1b evidence. It is tried once: a failure parks it again.
PER_RUN = "per-run-massacc"
PER_RUN_FLAGS = ("--individual-mass-acc", "--individual-windows")
PER_RUN_TIME = "3-00:00:00"   # one job searches every run; run_search writes 12 h


def submit_singles(st, rows, probes, a, per_run=False):
    """Search the one-run sets, which the 5-step chain cannot take. With per_run=True: search the
    sets marked for per-run mass accuracy (see PER_RUN above) the same single-job way.

    diann_parallel refuses a single file -- "Parallel search needs >= 2 raw files ... use the
    single-shot run_search.py for 1" -- because the chain exists to split runs across an array and
    one run has nothing to split. That is a plumbing limit, not a reason to leave the data
    unsearched: 176 of the 1,337 sets are one-run, the DIA-NN search itself is entirely ordinary,
    and the Spectronaut result we are comparing against was also produced from that one run, so
    the comparison stays like-for-like. The only real difference is that there is no
    match-between-runs, which is a property of having one run, not a defect of searching it.

    LIBRARY REUSE IS THE POINT OF DOING IT THIS WAY. The expensive step is predicting the spectral
    library, and the cache is keyed on (FASTA contents, DIA-NN version, the 14 flags) -- not on the
    runs. So a one-run set in a cohort whose library was already built for its multi-run siblings
    hits the SAME key, and --cached-lib skips step 1 outright. Predicting a library per one-run
    search would cost more than searching them.
    """
    done = {k for k, v in st.items()
            if v.get("status") in ("complete", "submitted", "parked")
            or (v.get("status") == "skipped" and "single-run" not in (v.get("reason") or ""))}
    todo = [r for r in rows if int(r["n_runs"] or 0) == 1 and r["setkey"] not in done]
    if per_run:
        todo = [r for r in rows if (st.get(r["setkey"]) or {}).get("status") == "parked"
                and (st.get(r["setkey"]) or {}).get("route_next") == PER_RUN]
    kind = "per-run-mass-accuracy" if per_run else "one-run"
    if not todo:
        print(f"no {kind} sets left to submit")
        return 0
    print(f"{len(todo):,} {kind} set(s) outstanding; taking {min(len(todo), a.batch_max)}")

    runs_of = runs_by_setkey()
    n_sub = 0
    for row in todo[: a.batch_max]:
        row["_runs"] = runs_of.get(row["setkey"], set())
        n_runs = int(row["n_runs"] or 0) if per_run else 1
        entry, why = prepare(row, probes, chain=False, resolution=not per_run)
        if not entry:
            if per_run:        # leave it parked, with why this route could not take it either
                st[row["setkey"]].pop("route_next", None)
                st[row["setkey"]]["reason"] = "per-run route: %s; before that: %s" % (
                    why, st[row["setkey"]].get("reason"))
            else:
                st[row["setkey"]] = {"status": "skipped", "reason": why, "cohort": row["cohort"],
                                     "n_runs": 1}
            print(f"  SKIP {row['setkey'][:10]} — {why}")
            continue
        if per_run:
            cfg_flags = {ln.split()[0] for ln in open(entry["cfg"]) if ln.strip()}
            pinned = sorted(cfg_flags & {"--mass-acc", "--mass-acc-ms1", "--window"})
            if pinned:
                # DIA-NN optimises only what is omitted; a pinned value would win silently.
                st[row["setkey"]].pop("route_next", None)
                st[row["setkey"]]["reason"] = ("per-run route: cfg already pins %s; before that: %s"
                                               % (", ".join(pinned), st[row["setkey"]].get("reason")))
                print(f"  SKIP {row['setkey'][:10]} — cfg pins {pinned}")
                continue
            with open(entry["cfg"], "a") as fh:
                fh.write("".join(f + "\n" for f in PER_RUN_FLAGS if f not in cfg_flags))
        tries = attempts_of(st, row["setkey"]) + 1
        wf = os.path.dirname(entry["cfg"])
        bundle = _bundle_for(entry, row, wf)
        raws = [ln.strip() for ln in open(entry["raw_list"]) if ln.strip()]

        os.makedirs(entry["out"], exist_ok=True)
        # NO --cached-lib, and that is measured, not an oversight. run_search ignores it on the
        # single-shot route whatever we do -- "--cached-lib is ignored on the single-shot route
        # (1 file(s), at or below the threshold of 5); this search predicts its own library" --
        # and putting --lib in the cfg does not help either; it still plans two_job_libfree.
        #
        # So each one-run search predicts its own library. Measured cost: s1_libpred averages 13
        # minutes on 16 CPUs over 74 completed builds, i.e. 3.5 CPU-h, so 176 of them is ~616
        # CPU-h against a corpus estimate near 140,000 -- about 0.4%. Worth paying rather than
        # hand-rolling a bare DIA-NN call, because run_search runs bruker_tdf.tdf_integrity() on
        # every .d first, and DIA-NN has truncated .d files in this corpus before.
        prefix = os.path.join(entry["out"], "single.sbatch")
        flags_ok = True
        r = sh([PY, os.path.join(STACK, "run_search.py"),
                "--tools", TOOLS_JSON, "--bundle", bundle, "--params", entry["cfg"],
                "--fasta", entry["fasta"], "--out", entry["out"],
                "--files", *raws, "--threads", str(THREADS_PER_FILE),
                "--engine", "diann", "--sbatch", prefix,
                *(["--no-parallel"] if per_run else []),
                "--partition", PARTITION, "--account", ACCOUNT, "--qos", QOS])
        # --sbatch names a PREFIX, not a file: run_search writes <prefix>_1_lib.sh and
        # <prefix>_2_search.sh and chains them from submit.sh in the output dir. Checking for the
        # prefix path itself finds nothing and reads as a failure on a run that worked.
        submit = os.path.join(entry["out"], "submit.sh")
        if r.returncode != 0 or not os.path.exists(submit):
            why = "run_search --sbatch failed rc=%s %s" % (r.returncode, (r.stderr or "")[:140])
            st[row["setkey"]] = {"status": "failed", "reason": why, "cohort": row["cohort"],
                                 "n_runs": n_runs, "attempts": tries}
            print(f"  FAIL {entry['name'][:44]} — {why}")
            continue
        # Raise the search job's memory before submitting. run_search hardcodes mem="64G" in
        # _write_sbatch and exposes no flag for it (--assembly-mem is the parallel path only), so
        # rewriting the generated script is the only lever from here -- the same place and reason
        # the parallel route rewrites --time-per-file.
        #
        # 64G is not enough for a NON-TRYPTIC one-run search. Five died this way before anyone
        # noticed, every one of them a chymotryptic, elastase or non-specific digest:
        # MT2-Chymo, mt3-elastase, MT3_non_specific_search, chymo11. Measured on 24190791 --
        # ReqMem 64G, MaxRSS 67,103,912K, killed at exactly the limit after 2 h 09 m of work. An
        # alternative protease multiplies the peptide search space, and the memory follows.
        #
        # 192G because every one of the 168 nodes on this partition has 256,000+ MB, so asking for
        # it costs nothing in scheduling. SLURM reserves rather than allocates, so a tryptic search
        # that needs 20G is not penalised for the ceiling.
        for sb in sorted(glob.glob(prefix + "*_search.sh")):
            try:
                t = open(sb).read()
                new = t
                if "#SBATCH --mem=" in t and SEARCH_MEM not in t:
                    new = re.sub(r"#SBATCH --mem=\S+", f"#SBATCH --mem={SEARCH_MEM}", new, count=1)
                if per_run:
                    new = re.sub(r"#SBATCH --time=\S+", f"#SBATCH --time={PER_RUN_TIME}", new, count=1)
                    missing = [f for f in PER_RUN_FLAGS if f not in new]
                    if missing:
                        raise OSError("generated search script lacks %s" % ", ".join(missing))
                    # Anything that measures or pins ONE tolerance defeats the route.
                    pins = [w for w in ("massacc.txt", "--measure mass-acc", "--mass-acc ",
                                        "--mass-acc-ms1 ", "--window ") if w in new]
                    if pins:
                        raise OSError("generated search script still pins a tolerance: %s"
                                      % ", ".join(pins))
                if new != t:
                    with open(sb, "w") as fh:
                        fh.write(new)
            except OSError as e:
                # Not fatal: 64G still searches a tryptic set. Losing the batch would be worse.
                print(f"    (could not prepare {os.path.basename(sb)}: {e})")
                if per_run:
                    flags_ok = False
        if per_run and (not flags_ok or not glob.glob(prefix + "*_search.sh")):
            # Without the flags this would be DIA-NN's first-run auto mode applied to every run:
            # a different search from the one recorded. Never submit that.
            st[row["setkey"]].pop("route_next", None)
            st[row["setkey"]]["reason"] = ("per-run route: the generated script is not a per-run search (%s); "
                                           "before that: %s" % (" ".join(PER_RUN_FLAGS),
                                                                st[row["setkey"]].get("reason")))
            print(f"  SKIP {entry['name'][:44]} — per-run flags did not reach the search script")
            continue
        if a.dry_run:
            print(f"  DRY  {entry['name'][:46]} generated {submit}; not submitted")
            continue

        sub = sh(["bash", submit])
        jids = re.findall(r"=(\d{5,})", (sub.stdout or ""))
        if sub.returncode != 0 or not jids:
            why = "submit.sh failed rc=%s %s" % (sub.returncode, (sub.stderr or "")[:140])
            st[row["setkey"]] = {"status": "failed", "reason": why, "cohort": row["cohort"],
                                 "n_runs": n_runs, "attempts": tries}
            print(f"  FAIL {entry['name'][:44]} — {why}")
            continue
        # run_search's submit.sh echoes the ids and writes no jobs.txt; the parallel route writes
        # one, and everything downstream -- the progress report, the completeness check before
        # ingest -- reads it to decide whether a chain is still running. Write it here so a
        # one-run search is indistinguishable to those readers from any other.
        try:
            with open(os.path.join(entry["out"], "jobs.txt"), "w") as fh:
                fh.write("\n".join(jids) + "\n")
        except OSError as e:
            print(f"    (could not write jobs.txt: {e})")
        st[row["setkey"]] = {"status": "submitted", "name": entry["name"], "jobs": jids,
                             "cohort": row["cohort"], "n_runs": n_runs,
                             "route": PER_RUN if per_run else "single-shot",
                             "attempts": tries}
        if per_run:
            st[row["setkey"]]["diann_extra_flags"] = list(PER_RUN_FLAGS)
        n_sub += 1
        print("  %-46s libpred+search %s" % (entry["name"][:46], ",".join(jids)))
    if not a.dry_run:
        save_state(st)
    print(f"submitted {n_sub} {kind} search(es)")
    return 0


def runs_by_setkey():
    """setkey -> the run basenames it contains, from the Spectronaut side of the corpus.

    Extracted so the parallel path and the one-run path resolve raw files identically. Duplicating
    it would be the obvious shortcut and exactly the way the two routes drift apart: a set whose
    raws one route can find and the other cannot is a silent skip, not an error.
    """
    import collections
    runs_of = collections.defaultdict(set)
    sys.path.insert(0, "/quobyte/proteomics-grp/brett/glendon/fran_ingest")
    import plan_spectrum_backfill as PB
    c = PB._conn(); cur = c.cursor()
    cur.execute("""
      WITH sn AS (SELECT s.id, md5(string_agg(rf.raw_basename, ',' ORDER BY rf.raw_basename)) AS setkey
                  FROM delimp_searches s JOIN search_raw_files srf ON srf.search_id=s.id
                  JOIN raw_files rf ON rf.raw_path=srf.raw_path
                  WHERE s.search_engine='spectronaut' GROUP BY s.id),
           pick AS (SELECT DISTINCT ON (setkey) setkey, id FROM sn ORDER BY setkey, id)
      SELECT p.setkey, rf.raw_basename FROM pick p
      JOIN search_raw_files srf ON srf.search_id=p.id
      JOIN raw_files rf ON rf.raw_path=srf.raw_path""")
    for sk, base in cur.fetchall():
        b = base.rstrip("/")
        for e in (".d", ".raw"):
            if b.lower().endswith(e):
                b = b[: -len(e)]
        runs_of[sk].add(os.path.basename(b))
    c.close()
    return runs_of


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--singles", action="store_true",
                    help="submit one-run sets through run_search.py instead of the 5-step chain")
    ap.add_argument("--per-run", action="store_true",
                    help="submit the parked sets marked route_next=%s as one DIA-NN job each, "
                         "with per-run mass accuracy and scan window" % PER_RUN)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--submit", action="store_true")
    ap.add_argument("--ceiling", type=int, default=CPU_CEILING)
    ap.add_argument("--batch-max", type=int, default=BATCH_MAX)
    ap.add_argument("--max-in-flight", type=int, default=MAX_SEARCHES_IN_FLIGHT)
    a = ap.parse_args()

    st = load_state()
    rows = worklist()
    probes = probe_index()

    if a.singles or a.per_run:
        if not a.batch_max or a.batch_max == BATCH_MAX:
            a.batch_max = SINGLES_BATCH_MAX
        inflight = cpus_in_flight()
        if inflight >= a.ceiling:
            print(f"{inflight} CPUs RUNNING >= ceiling {a.ceiling} — nothing submitted")
            return 0
        if searches_in_flight(st) >= a.max_in_flight:
            print(f"{searches_in_flight(st)} searches already in flight — nothing submitted")
            return 0
        return submit_singles(st, rows, probes, a, per_run=a.per_run)

    # Refresh what has ENDED since the last firing -- and whether it ended well. A search that
    # died goes to `failed`, which is not in the done-set below, so the drip picks it up again.
    changed = False
    for sk, s in st.items():
        if s.get("status") != "submitted":
            continue
        out_dir = os.path.join(OUT_ROOT, s.get("name", ""), "output", "search") if s.get("name") else None
        state, why = chain_outcome(s.get("jobs") or [], out_dir)
        if state == "running":
            continue
        s["status"] = state
        s["completed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        if why:
            s["reason"] = why
            print(f"  FAILED {(s.get('name') or sk)[:52]} — {why}")
        changed = True
    if park_exhausted(st):
        changed = True
    if changed:
        save_state(st)

    done = {k for k, v in st.items() if v.get("status") in DONE_STATUSES}
    todo = [r for r in rows if r["setkey"] not in done]
    counts = {}
    for v in st.values():
        counts[v.get("status", "?")] = counts.get(v.get("status", "?"), 0) + 1

    if a.status or not (a.dry_run or a.submit):
        inflight = cpus_in_flight()
        print(f"worklist   : {len(rows):,} raw sets")
        print(f"state      : {counts or '(nothing started)'}")
        print(f"remaining  : {len(todo):,}")
        print(f"CPUs RUNNING  : {inflight:,} / ceiling {a.ceiling:,}")
        print(f"searches in flight: {searches_in_flight(st)} / {a.max_in_flight}")
        miss = sorted({r['taxon'] for r in todo if not fasta_for(r.get('taxon'))})
        if miss:
            print(f"taxa with no prepared FASTA ({len(miss)}): {miss[:12]}")
        return 0

    inflight = cpus_in_flight()
    if inflight >= a.ceiling:
        print(f"{inflight:,} CPUs RUNNING >= ceiling {a.ceiling:,} — nothing submitted")
        return 0
    nflight = searches_in_flight(st)
    if nflight >= a.max_in_flight:
        print(f"{nflight} searches already in flight >= {a.max_in_flight} — nothing submitted")
        return 0
    a.batch_max = min(a.batch_max, a.max_in_flight - nflight)
    if not todo:
        print("worklist complete")
        return 0

    # Record EVERY single-run set now, in one pass, and take them out of contention.
    #
    # Skipping them one batch at a time was not enough. The batch is the ten smallest sets in the
    # cohort, and the ten smallest are all single-run, so a firing skipped ten and generated
    # nothing -- and the next firing would have done the same, for the eighteen firings it takes
    # to walk past 181 of them at ten a time. Six hours of doing nothing, correctly.
    #
    # They are still recorded individually, with the reason, so the progress report can count
    # them; what changes is that the drip stops rediscovering them and gets on with the 1,156
    # sets it can actually run.
    singles = [r for r in todo if int(r["n_runs"] or 0) < 2]
    if singles:
        why = "single-run set -- needs the single-shot run_search.py, not the parallel chain"
        for r in singles:
            st[r["setkey"]] = {"status": "skipped", "reason": why, "cohort": r["cohort"],
                               "n_runs": int(r["n_runs"] or 0)}
        save_state(st)
        print(f"recorded {len(singles)} single-run set(s) as skipped — they need run_search.py")
        todo = [r for r in todo if int(r["n_runs"] or 0) >= 2]
        if not todo:
            print("nothing left that the parallel chain can run")
            return 0

    # One contiguous slice, so the batch sits inside a single cohort and shares a library. Cohort
    # ORDER is left alone -- largest-cohort-first still amortises a library build over the most
    # searches -- but WITHIN the chosen cohort the smallest sets go first.
    #
    # Ordering by size costs nothing in library reuse, since every set here shares the cohort's
    # one library, and it fixes the thing that actually hurt: the first firing drew the three
    # largest sets in the corpus (125, 224 and 220 runs), saturated the cluster with multi-day
    # searches, and left nothing finishing for days. Smallest-first means completed searches --
    # and therefore ingested results, and a progress report that moves -- within hours.
    cohort = todo[0]["cohort"]
    in_cohort = [r for r in todo if r["cohort"] == cohort]
    slice_ = sorted(in_cohort, key=lambda r: int(r["n_runs"] or 0))[: a.batch_max]
    print(f"cohort {cohort}: taking {len(slice_)} of {len(in_cohort)}")

    runs_of = runs_by_setkey()

    batch, skipped = [], []
    for r in slice_:
        # A one-run set cannot go through this pipeline at all: plan_speclib_batch/batch_submit
        # refuse it outright -- "Parallel search needs >= 2 raw files ... use the single-shot
        # run_search.py for 1" -- because the 5-step chain exists to split runs across an array
        # and there is nothing to split. 181 of the 1,337 sets (13.5%) are single-run.
        #
        # Recorded as a skip WITH ITS REASON rather than quietly passed over, so the progress
        # report counts them and names why. They are real work that still needs doing, by the
        # single-shot path, and a silent omission here is exactly how a worklist shrinks without
        # anyone noticing. Found within one firing of ordering smallest-first, which put ten of
        # them in the first batch -- the old ordering would have hidden it for weeks.
        if int(r["n_runs"] or 0) < 2:
            why = "single-run set -- needs the single-shot run_search.py, not the parallel chain"
            skipped.append((r["setkey"], why))
            st[r["setkey"]] = {"status": "skipped", "reason": why, "cohort": r["cohort"],
                               "n_runs": int(r["n_runs"] or 0)}
            continue
        r["_runs"] = runs_of.get(r["setkey"], set())
        entry, why = prepare(r, probes)
        if entry:
            # A set is only searchable if EVERY one of its runs has a probed raw path. prepare()
            # resolves raws from the probe table, so an under-probed set quietly yields a shorter
            # file list and searches a subset of itself.
            #
            # Two things go wrong, and the second is worse than the first. A set that resolves to
            # ONE file makes diann_parallel refuse outright ("Parallel search needs >= 2 raw
            # files"), and because batch_submit.sh runs under `set -euo pipefail` that one refusal
            # ABORTS THE WHOLE BATCH -- every search queued behind it in the same firing never
            # submits. One bad entry stalled the corpus run repeatedly, firing after firing, while
            # the drip reported itself healthy.
            #
            # A set that resolves to 2+ but still fewer than it has is quieter and costs more: it
            # searches a subset, produces a report covering fewer runs than the set, and the
            # ingest drip's run-count gate then refuses it -- after the CPU has been spent. On
            # CORPUS_WORKLIST that is 26 sets, 4 of them resolving under 2.
            #
            # Neither is fixable here: the answer is to probe the missing runs (probe_acquisition),
            # not to search what happens to be probed. So they are skipped with the numbers in the
            # reason, which is what makes them findable later.
            try:
                n_raw = sum(1 for ln in open(entry["raw_list"]) if ln.strip())
            except OSError:
                n_raw = 0
            want = int(r["n_runs"] or 0)
            if n_raw < want:
                why = ("under-probed: %d of %d runs have a probed raw path, so this would search a "
                       "subset and the report could not be ingested. Probe the missing runs first."
                       % (n_raw, want))
                skipped.append((r["setkey"], why))
                st[r["setkey"]] = {"status": "skipped", "reason": why, "cohort": r["cohort"],
                                   "n_runs": want, "n_probed": n_raw}
                continue
            batch.append(entry)
            st[r["setkey"]] = {"status": "generated", "name": entry["name"],
                               "cohort": r["cohort"], "n_runs": int(r["n_runs"]),
                               "attempts": attempts_of(st, r["setkey"]) + (0 if a.dry_run else 1)}
        else:
            skipped.append((r["setkey"], why))
            st[r["setkey"]] = {"status": "skipped", "reason": why, "cohort": r["cohort"]}
    save_state(st)

    for sk, why in skipped:
        print(f"  SKIP {sk[:10]} — {why}")
    if not batch:
        print("nothing generated this firing")
        return 0

    bjson = os.path.join(OUT_ROOT, "batch_%s.json" % time.strftime("%Y%m%d_%H%M%S"))
    with open(bjson, "w") as fh:
        json.dump(batch, fh, indent=1)
    plan_cmd = [PY, os.path.join(STACK, "plan_speclib_batch.py"),
                "--batch", bjson, "--diann-version", DIANN_VERSION,
                "--diann", DIANN_BIN,
                "--out-root", OUT_ROOT,
                "--threads-per-file", str(THREADS_PER_FILE),
                "--partition", PARTITION, "--account", ACCOUNT, "--qos", QOS]
    print("plan: " + " ".join(shlex.quote(x) for x in plan_cmd))
    if a.dry_run:
        print(f"(dry run — {len(batch)} searches prepared, nothing planned or submitted)")
        return 0

    r = sh(plan_cmd)
    print((r.stdout or "")[-1500:])
    if r.returncode != 0:
        print("plan_speclib_batch FAILED:\n" + (r.stderr or "")[-1200:])
        return 1
    submit = os.path.join(OUT_ROOT, "batch_submit.sh")
    if not os.path.exists(submit):
        print("no batch_submit.sh produced")
        return 1
    # Raise the per-file wall in the generated batch_submit.sh before running it.
    #
    # It has to happen HERE and not earlier: plan_speclib_batch.py writes batch_submit.sh, which
    # invokes diann_parallel.py, which is what generates the step sbatch files -- so the sbatch
    # files do not exist until this script runs, and there is nothing to edit before it. Adding
    # the flag to the diann_parallel.py invocations is the only point where the wall is still
    # changeable from FRAN's side. plan_speclib_batch.py lives in the pipeline skill's stack, not
    # this repo; if it ever forwards --time-per-file, delete this and pass it in plan_cmd instead.
    try:
        txt = open(submit).read()
        lines = txt.splitlines(True)
        n = 0
        for i, ln in enumerate(lines):
            if "diann_parallel.py" in ln and "--time-per-file" not in ln:
                lines[i] = ln.rstrip("\n") + f" --time-per-file {TIME_PER_FILE_H}\n"
                n += 1
        if n:
            with open(submit, "w") as fh:
                fh.writelines(lines)
            print(f"raised --time-per-file to {TIME_PER_FILE_H} h on {n} chain(s)")
    except OSError as e:
        # Not fatal: a 2 h wall still searches most sets. Losing the batch would be worse.
        print(f"could not raise the wall ({e}); chains keep the 2 h default")

    r = sh(["bash", submit])
    print((r.stdout or "")[-2000:])
    if r.returncode != 0:
        print("batch_submit FAILED:\n" + (r.stderr or "")[-1200:])
        return 1

    for e in batch:
        jf = os.path.join(e["out"], "jobs.txt")
        jobs = []
        try:
            jobs = [ln.strip() for ln in open(jf) if ln.strip()]
        except OSError:
            pass
        for sk, v in st.items():
            if v.get("name") == e["name"]:
                v["status"] = "submitted" if jobs else "failed"
                v["jobs"] = jobs
                v["submitted_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    save_state(st)
    print(f"\nsubmitted {sum(1 for e in batch)} searches; state -> {STATE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
