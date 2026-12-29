"""fragdia_xic_lane.py — the chromatogram lane for a FragDIA search, cut by FRAN's own extractor.

FragDIA (FragPipe 25) writes no chromatograms, so there is nothing of the engine's to store. These
traces are extracted from the raw data by `xic_extractor` AT THE COORDINATES FRAGDIA REPORTED
(m/z, apex RT, ion mobility) for the fragments in FragDIA's own refined library
(`pass_2_library.tsv`). They are FRAN's reading of the raw file, not the signal FragDIA integrated:
the lane's schema metadata says so (`trace_source = fran_xic_extractor`), and nobody should score
FragDIA's quantification against them.

Fragment m/z comes from the library, never from the sequence. `xic_extractor.by_ions` assumes
carbamidomethyl cysteine; on an unalkylated search that assumption emptied 105 of 217 cysteine
precursors (measured 2026-12-28). The library already carries the m/z the engine searched.

Two steps, because a run's cache is ~100 GB of arrays and one Lance dataset must have one writer:

    # per run, on a compute node (cache built first with cache_one.py / build_thermo_xic_cache.py)
    python fragdia_xic_lane.py extract --precursor <precursor.parquet> --library <pass_2_library.tsv>
        --run <run stem> --cache <cache dir> --out <shards>/<run>.parquet [--raw-path <.d|.raw>]

    # once per search
    python fragdia_xic_lane.py merge --shards <dir> --out <name>.xic.lance
        --search-id <uuid> --search-name <name> [--apply]
"""
from __future__ import annotations

import argparse
import functools
import glob
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
print = functools.partial(print, flush=True)   # noqa: A001

TRACE_SOURCE = "fran_xic_extractor"
LIB_COLS = ["Modified Peptide", "Charge", "Is Decoy", "Fragment M/Z", "Library Intensity",
            "Fragment Charge", "Fragment Type", "Fragment Series Number"]


def library_fragments(path: str, wanted: set, limit: int) -> dict:
    """(Modified Peptide, charge) -> [(label, mz)] strongest first, at most `limit`, targets only.
    Read in chunks: the file is one row per fragment (hundreds of MB) and most rows are not ours."""
    import pandas as pd
    best: dict = {}
    for ch in pd.read_csv(path, sep="\t", usecols=LIB_COLS, chunksize=2_000_000):
        ch = ch[ch["Is Decoy"].astype(str).isin(("0", "False", "false"))]
        key = list(zip(ch["Modified Peptide"].astype(str), ch["Charge"].astype(int)))
        for k, mz, inten, fz, ft, fn in zip(key, ch["Fragment M/Z"], ch["Library Intensity"],
                                            ch["Fragment Charge"], ch["Fragment Type"],
                                            ch["Fragment Series Number"]):
            if k in wanted:
                best.setdefault(k, []).append((float(inten), f"{ft}{int(fn)}^{int(fz)}", float(mz)))
    out = {}
    for k, v in best.items():
        v.sort(key=lambda x: -x[0])
        seen, keep = set(), []
        for _, lab, mz in v:              # a label twice would make two traces indistinguishable
            if lab not in seen:
                seen.add(lab); keep.append((lab, mz))
        out[k] = keep[:limit]
    return out


def build_rows(src, frags: dict, cache, run: str, raw_path: str, search_id, search_name, X):
    """One run's precursors -> rows in xic_lance.SCHEMA order. `src` is the run's slice of
    precursor.parquet (targets, q-filtered) with a FRAN-notation `mseq` column added."""
    rows, stats = [], {"no_library": 0, "no_window": 0, "empty": 0, "no_im": 0}
    for r in src.itertuples(index=False):
        k = (str(r.lib_key), int(r.charge))
        fr = frags.get(k)
        if not fr:
            stats["no_library"] += 1; continue
        if r.im is None or r.im != r.im:
            stats["no_im"] += 1; continue
        rn = cache.rt_to_native(float(r.rt_s) / 60.0)
        ax2 = cache.rt_axis(rn, minutes=True, channel="ms2")
        if ax2 is None:
            stats["no_window"] += 1; continue
        ax1 = cache.rt_axis(rn, minutes=True, channel="ms1")
        if ax1 is None:
            ax1 = ax2
        T = cache.extract(float(r.mz), int(r.charge), [mz for _, mz in fr], rn,
                          im=float(r.im), normalize=False)
        ms1 = T[X.N_FRAG_CHANNELS]
        f = [(lab, T[j]) for j, (lab, _) in enumerate(fr) if float(T[j].max()) > 0]
        if not f and float(ms1.max()) <= 0:
            stats["empty"] += 1; continue
        f.sort(key=lambda x: -float(x[1].max()))          # MS1 first, then strongest fragment first
        labels, levels, t_rt, t_int = [], [], [], []
        if float(ms1.max()) > 0:
            labels.append("ms1"); levels.append(1)
            t_rt.append([float(v) for v in ax1]); t_int.append([float(v) for v in ms1])
        for lab, v in f:
            labels.append(lab); levels.append(2)
            t_rt.append([float(x) for x in ax2]); t_int.append([float(x) for x in v])
        rows.append({
            "search_id": str(search_id or ""), "search_name": str(search_name or ""),
            "raw_path": raw_path, "run": run, "xicdbid": -1,
            "stripped_seq": str(r.peptide), "modified_seq": str(r.mseq), "charge": int(r.charge),
            "precursor_mz": float(r.mz), "rt": float(r.rt_s) / 60.0, "im": float(r.im),
            "q_value": float(r.q), "is_decoy": False,
            "protein_group": None if r.pg is None else str(r.pg),
            "genes": None if r.genes is None or r.genes != r.genes else str(r.genes),
            "n_traces": len(labels), "n_ms1": levels.count(1), "n_ms2": levels.count(2),
            "trace_label": labels, "trace_ms_level": levels, "trace_rank": list(range(len(labels))),
            "trace_rt": t_rt, "trace_intensity": t_int,
        })
    return rows, stats


def _chunk(job):
    src, frags, cache_dir, run, raw_path, sid, sname = job
    import xic_extractor as X
    return build_rows(src, frags, X.Cache(cache_dir), run, raw_path, sid, sname, X)


def run_slice(precursor: str, run: str, q_max: float):
    import pandas as pd
    from fragdia_to_corpus import clean_run, modified_sequence
    cols = ["Spectrum File", "Peptide", "Modified Peptide", "Assigned Modifications", "Charge",
            "Calculated M/Z", "Apex Retention Time", "Ion Mobility", "Precursor Q Value", "Is Decoy",
            "Protein Group", "Gene"]
    src = pd.read_parquet(precursor, columns=cols)
    src = src[src["Spectrum File"].map(clean_run) == run]
    n_all = len(src)
    src = src[~src["Is Decoy"].fillna(False).astype(bool)]
    src = src[src["Precursor Q Value"].notna() & (src["Precursor Q Value"] <= q_max)]
    if float(src["Apex Retention Time"].max() if len(src) else 1e9) < 200:
        raise SystemExit("Apex Retention Time looks like minutes, not seconds; refusing to guess")
    am = src["Assigned Modifications"].where(src["Assigned Modifications"].notna(), "").astype(str)
    built = {k: modified_sequence(*k)[0] for k in set(zip(src["Peptide"].astype(str), am))}
    out = pd.DataFrame({
        "peptide": src["Peptide"].astype(str).values,
        "lib_key": src["Modified Peptide"].astype(str).values,
        "mseq": [built[k] for k in zip(src["Peptide"].astype(str), am)],
        "charge": src["Charge"].astype(int).values, "mz": src["Calculated M/Z"].values,
        "rt_s": src["Apex Retention Time"].values, "im": src["Ion Mobility"].values,
        "q": src["Precursor Q Value"].values, "pg": src["Protein Group"].values,
        "genes": src["Gene"].values})
    out = out.drop_duplicates(["mseq", "charge"])
    return out, n_all


def cmd_extract(a):
    import pyarrow as pa
    import pyarrow.parquet as pq
    import xic_extractor as X
    import xic_lance
    t0 = time.time()
    src, n_all = run_slice(a.precursor, a.run, a.q_max)
    if a.limit:
        src = src.head(a.limit)
    print(f"{a.run}: {n_all:,} rows in the result, {len(src):,} target precursors at q<={a.q_max}")
    if not len(src):
        raise SystemExit(f"no precursors for run {a.run!r} in {a.precursor}")
    wanted = set(zip(src["lib_key"], src["charge"]))
    frags = library_fragments(a.library, wanted, X.N_FRAG_CHANNELS)
    print(f"library fragments for {len(frags):,} of {len(wanted):,} precursors "
          f"({time.time() - t0:.0f}s); extractor {X.VERSION} ppm={X.PPM} im_tol={X.IM_TOL} "
          f"rt_half={X.RT_HALF}s points={X.N_POINTS} frag_channels={X.N_FRAG_CHANNELS}")
    # RT ORDER, IN CONTIGUOUS CHUNKS. The cache is memory-mapped from network storage and a
    # precursor reads the events of the ~20 s around its apex. In report order every read lands
    # somewhere new: measured 539 ms per precursor with the CPU 65% idle. Sorted by RT,
    # neighbouring precursors read the same pages; each worker takes one stretch of the gradient.
    src = src.sort_values("rt_s", kind="stable").reset_index(drop=True)
    cache = X.Cache(a.cache)
    ms2_corrected = bool(getattr(cache, "ms2_rt_corrected", False))
    t1 = time.time()
    n_w = max(1, min(a.workers, len(src) // 500 or 1))
    if n_w == 1:
        rows, st = build_rows(src, frags, cache, a.run, a.raw_path or "", a.search_id, a.search_name, X)
    else:
        del cache
        import multiprocessing as mp
        step = -(-len(src) // n_w)
        jobs = [(src.iloc[i:i + step], frags, a.cache, a.run, a.raw_path or "", a.search_id, a.search_name)
                for i in range(0, len(src), step)]
        rows, st = [], {}
        with mp.get_context("fork").Pool(n_w) as pool:
            for r, s_ in pool.imap(_chunk, jobs):
                rows += r
                for k, v in s_.items():
                    st[k] = st.get(k, 0) + v
    dt = time.time() - t1
    ntr = sum(r["n_traces"] for r in rows)
    print(f"extracted {len(rows):,} precursors / {ntr:,} traces in {dt:.0f}s "
          f"({1000 * dt / max(len(src), 1):.1f} ms each); skipped: {st}")
    if len(rows) < 0.5 * len(src):
        raise SystemExit(f"REFUSED: only {len(rows):,} of {len(src):,} precursors gave a trace — "
                         f"wrong cache, wrong run or wrong units; nothing written")
    meta = {"trace_source": TRACE_SOURCE, "extractor_version": X.VERSION, "ppm": str(X.PPM),
            "im_tol": str(X.IM_TOL), "rt_half_s": str(X.RT_HALF), "n_points": str(X.N_POINTS),
            "frag_channels": str(X.N_FRAG_CHANNELS), "coordinates": "fragdia precursor.parquet",
            "fragments": "fragdia pass_2_library.tsv, strongest first",
            "ms2_rt_corrected": str(ms2_corrected),
            "skipped": json.dumps(st)}
    tbl = pa.Table.from_pylist(rows, schema=xic_lance.SCHEMA).replace_schema_metadata(meta)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    tmp = a.out + ".tmp"
    pq.write_table(tbl, tmp, compression="zstd")
    os.replace(tmp, a.out)                       # a half-written shard must never look finished
    print(f"wrote {a.out}")


def cmd_merge(a):
    import pyarrow.parquet as pq
    import xic_lance
    shards = sorted(glob.glob(os.path.join(a.shards, "*.parquet")))
    if not shards:
        raise SystemExit(f"no shards in {a.shards}")
    if a.expect_runs and len(shards) != a.expect_runs:
        raise SystemExit(f"REFUSED: {len(shards)} shards but the search has {a.expect_runs} runs")
    total = ntr = 0
    first, meta = True, None
    for s in shards:
        t = pq.read_table(s)
        m = {k.decode(): v.decode() for k, v in (t.schema.metadata or {}).items()}
        if m.get("trace_source") != TRACE_SOURCE:
            raise SystemExit(f"{s} was not written by this script")
        key = {k: m[k] for k in ("extractor_version", "ppm", "im_tol", "rt_half_s", "n_points")}
        if meta is None:
            meta = key
        elif key != meta:
            raise SystemExit(f"REFUSED: {s} was cut with different settings ({key} vs {meta}); "
                             f"traces cut differently cannot share a dataset")
        n = t.num_rows
        k = sum(t.column("n_traces").to_pylist())
        print(f"  {os.path.basename(s)}: {n:,} precursors, {k:,} traces")
        total += n; ntr += k
        if a.apply:
            t = t.replace_schema_metadata(None).cast(xic_lance.SCHEMA)
            xic_lance.write_lance(t, a.out, mode="overwrite" if first else "append", checksum=False)
            first = False
    print(f"TOTAL {total:,} precursors / {ntr:,} traces from {len(shards)} runs; settings {meta}")
    if not a.apply:
        print("DRY RUN — re-run with --apply to write the dataset and register it.")
        return
    import lance
    ds = lance.dataset(a.out)
    if ds.count_rows() != total:
        raise SystemExit(f"dataset has {ds.count_rows():,} rows, shards had {total:,}; not registering")
    md5 = None
    try:
        md5 = xic_lance.dataset_md5(ds)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] WRITTEN BUT NOT CHECKSUMMED ({type(e).__name__}: {str(e)[:120]})")
    with open(os.path.join(a.out, "TRACE_SOURCE.json"), "w") as fh:
        json.dump({"trace_source": TRACE_SOURCE, **meta, "runs": len(shards)}, fh)
    print(f"wrote {a.out}  rows={ds.count_rows():,}  version={ds.version}  md5={md5}")
    if not a.search_id:
        print("[skip] no --search-id, not registering"); return
    from ingest_perrun_xic import _conn
    conn = _conn()
    xic_lance.ensure_registry(conn)
    xic_lance.register(conn, a.search_id, a.search_name, a.out, total, ntr, md5, ds.version)
    conn.commit(); conn.close()
    print("registered in delimp_xic_lane")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("extract")
    e.add_argument("--precursor", required=True); e.add_argument("--library", required=True)
    e.add_argument("--run", required=True); e.add_argument("--cache", required=True)
    e.add_argument("--out", required=True); e.add_argument("--raw-path", default="")
    e.add_argument("--search-id", default=""); e.add_argument("--search-name", default="")
    e.add_argument("--q-max", type=float, default=0.01); e.add_argument("--limit", type=int, default=0)
    e.add_argument("--workers", type=int, default=int(os.environ.get("SLURM_CPUS_PER_TASK", "1")))
    e.set_defaults(fn=cmd_extract)
    m = sub.add_parser("merge")
    m.add_argument("--shards", required=True); m.add_argument("--out", required=True)
    m.add_argument("--search-id", default=""); m.add_argument("--search-name", default="")
    m.add_argument("--expect-runs", type=int, default=0); m.add_argument("--apply", action="store_true")
    m.set_defaults(fn=cmd_merge)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
