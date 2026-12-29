"""fragdia_complete.py — record everything about a FragDIA benchmark search that corpus_ingest cannot see.

corpus_ingest is handed one result folder. For a benchmark re-search that folder holds no raw
files, no sample sheet and no customer record, so the load leaves the instrument block, the real
raw-file location, tissue, provenance and the search settings empty — the things that later need a
backfill. This step fills them AT LOAD TIME from three sources that already know the answer:

  1. the set's runs file (the real .d/.raw paths that were searched)  -> raw_files.hive_path and
     the instrument block, read from the file itself (raw_metadata), never guessed;
  2. the rows FRAN already holds for THE SAME PHYSICAL FILE (same basename AND either the same
     hive_path or membership of the paired search)                    -> species, tissue, cell
     line, disease, design, and whatever instrument field the file read could not give;
  3. the benchmark manifest row and fragpipe.workflow                 -> search_params_json,
     completed_at, provenance, and delimp_search_sources.

Same basename alone is NOT enough to inherit: 611 basenames in the corpus are reused by different
acquisitions. A value is copied only with that corroboration, only into an EMPTY field, and the
sample row records where it came from (custom_metadata_json.inherited_from). Where two source rows
disagree about a field, nothing is copied for that field and the disagreement is printed.

    python fragdia_complete.py --manifest <fran_ingest_manifest.tsv> --set-id <set>            # dry run
    python fragdia_complete.py --manifest <fran_ingest_manifest.tsv> --set-id <set> --apply
"""
from __future__ import annotations

import argparse
import csv
import functools
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
print = functools.partial(print, flush=True)   # noqa: A001

RAW_COLS = ["instrument_model", "instrument_serial", "acquisition_date", "mass_range_min",
            "mass_range_max", "mobility_min", "mobility_max", "n_ms1_frames", "n_ms2_frames",
            "file_size_bytes", "instrument_metadata_json", "ms1_resolution", "ms2_resolution",
            "cycle_time_sec", "lc_method"]
SAMPLE_COLS = ["organism_taxon_id", "organism_name", "tissue_efo_accession", "tissue_name",
               "cell_line_clo_accession", "cell_line_name", "disease_doid_accession",
               "disease_name", "biological_replicate", "technical_replicate", "fraction",
               "label_type", "enrichment", "sdrf_row_json"]
PROV_COLS = ["scope", "campus", "client", "pi", "project", "coreomics_submission_id",
             "sample_submission_id", "customer_contact", "service_customer", "service_campus",
             "service_source"]
WORKFLOW_KEYS = re.compile(r"^(fragdia\.|fragcast\.|database\.decoy-tag|msfragger\.(allowed_missed_cleavage|"
                           r"search_enzyme|num_enzyme_termini|digest_m|precursor_mass|precursor_true|"
                           r"fragment_mass|clip_nTermM|table\.(fix|var)-mods)|workflow\.)")
SOURCES = [("precursor_table", "dia-quant-output/precursor.parquet"),
           ("protein_table", "dia-quant-output/combined_protein.tsv"),
           ("gene_table", "dia-quant-output/combined_gene.tsv"),
           ("refined_library", "dia-quant-output/pass_2_library.tsv"),
           ("engine_log", "dia-quant-output/log.txt"),
           ("peptide_table", "dia-quant-output/combined_peptide.tsv"),
           ("precursor_matrix", "dia-quant-output/combined_precursor.tsv"),
           ("engine_report_pdf", "dia-quant-output/fragdia-report.pdf"),
           ("predicted_library", "fragpipe-predicted-speclib.parquet"),
           ("digest_params", "fragger_digest.params"),
           ("sdrf", "sdrf.tsv"),
           ("workflow", "fragpipe.workflow"),
           ("experiment_annotation", "experiment_annotation.tsv")]


def stem(p: str) -> str:
    name = str(p).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"\.(d|raw|mzml)$", "", name, flags=re.I)


def manifest_row(path: str, set_id: str) -> dict:
    with open(path, newline="") as fh:
        rows = [r for r in csv.DictReader(fh, delimiter="\t") if r.get("set_id") == set_id]
    if len(rows) != 1:
        raise SystemExit(f"{set_id}: {len(rows)} manifest rows (need exactly 1)")
    r = rows[0]
    if r.get("exclude") != "no" or r.get("status") != "complete":
        raise SystemExit(f"{set_id}: exclude={r.get('exclude')} status={r.get('status')}; refusing")
    return r


def workflow_settings(path: str) -> dict:
    out = {}
    try:
        with open(path, errors="replace") as fh:
            for line in fh:
                k, sep, v = line.rstrip("\n").partition("=")
                if sep and WORKFLOW_KEYS.match(k) and v.strip() and "credential" not in k:
                    out[k] = v.strip()
    except OSError:
        pass
    return out


_NUM = lambda x: int(x.replace(",", ""))   # noqa: E731


def engine_log(path: str) -> dict:
    """What FragDIA itself says about the search, from dia-quant-output/log.txt: its own
    identification counts (which apply filters the result file does not -- see
    fragdia_to_corpus header, 3b), and per run the counts, mass offsets, isolation range and cycle
    time. Stored so the engine's reported numbers never have to be re-derived or re-read."""
    out, runs, cur_run, in_table = {}, {}, None, False
    try:
        lines = open(path, errors="replace").read().splitlines()
    except OSError:
        return {}
    for ln in lines:
        t = ln.split("] ", 1)[-1]
        m = re.match(r"\s*Run \d+/\d+: (\S+)", t)
        if m:
            cur_run = m.group(1); runs.setdefault(cur_run, {}); continue
        m = re.match(r"\s*Isolation windows over ([\d.]+)-([\d.]+) m/z, cycle ([\d.]+) s", t)
        if m and cur_run:
            runs[cur_run].update(isolation_mz_min=float(m.group(1)), isolation_mz_max=float(m.group(2)),
                                 cycle_time_s=float(m.group(3))); continue
        m = re.match(r"\s*Mass offsets: MS1 ([+-][\d.]+) ppm, MS2 ([+-][\d.]+) ppm", t)
        if m and cur_run:
            runs[cur_run].update(ms1_offset_ppm=float(m.group(1)), ms2_offset_ppm=float(m.group(2))); continue
        m = re.match(r"FragDIA (\S+) \((\w+),", t)
        if m:
            out["fragdia_build"] = f"{m.group(1)} ({m.group(2)})"; continue
        m = re.match(r"Done in (.+?), peak memory ([\d.]+) GB", t)
        if m:
            out["runtime"] = m.group(1); out["peak_memory_gb"] = float(m.group(2)); continue
        m = re.match(r"Identified: ([\d,]+) precursors, ([\d,]+) peptides, ([\d,]+) protein groups, ([\d,]+) genes", t)
        if m:
            out["reported"] = dict(zip(("precursors", "peptides", "protein_groups", "genes"), map(_NUM, m.groups()))); continue
        m = re.match(r"Modification forms: ([\d,]+) of ([\d,]+) precursors confirmed", t)
        if m:
            out["modification_forms_confirmed"] = [_NUM(m.group(1)), _NUM(m.group(2))]; continue
        if re.match(r"\s*Run\s+precursors\s+peptides\s+protein groups", t):
            in_table = True; continue
        if in_table:
            m = re.match(r"\s*(\S+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s*$", t)
            if m:
                runs.setdefault(m.group(1), {}).update(precursors=_NUM(m.group(2)), peptides=_NUM(m.group(3)),
                                                       protein_groups=_NUM(m.group(4)))
            else:
                in_table = False
    if runs:
        out["runs"] = runs
    if out.get("reported"):
        out["reported_filters"] = ("FragDIA's counts apply run+global precursor q, run+global peptide q, "
                                   "global protein q (1%) and run protein q (5%); the corpus rows are the "
                                   "result file's (run precursor q 1%)")
    return out


def kv_file(path: str) -> dict:
    out = {}
    try:
        for ln in open(path, errors="replace"):
            k, sep, v = ln.partition("=")
            if sep and not ln.lstrip().startswith("#") and "Thread" not in k and "/" not in v:
                out[k.strip()] = v.split("#")[0].strip()
    except OSError:
        pass
    return out


def params(m: dict) -> dict:
    taxa = [int(t) for t in re.split(r"[;,\s]+", m.get("taxon_id") or "") if t.isdigit()]
    ids = [x for x in re.split(r"[;,\s]+", m.get("fran_diann_search_ids") or "") if re.fullmatch(r"[0-9a-f-]{8,36}", x)]
    p = {"purpose": "benchmark", "benchmark_set": m["set_id"], "workflow": m.get("workflow"),
         "paired_search_ids": ids, "fixed_mods": m.get("fixed_mods"), "var_mods": m.get("var_mods"),
         "decoy_prefix": m.get("decoy_prefix"), "fasta_searched": m.get("fasta_searched"),
         "fasta_source": m.get("fasta"), "database_taxon_ids": taxa,
         "quantity_note": m.get("quantity_note"),
         "versions": {"fragpipe": m.get("fragpipe_version"), "msfragger": m.get("msfragger_version"),
                      "fragdia": m.get("fragdia_version")},
         "library_note": m.get("quant_note"),
         "precursor_parquet_sha256": m.get("parquet_sha256"),
         "settings": workflow_settings(m.get("fragpipe_workflow") or ""),
         "library_prediction": kv_file(os.path.join(m.get("fragdia_out") or "", "transfer_learning_params.txt")),
         "library_digest": kv_file(os.path.join(m.get("fragdia_out") or "", "fragcast.meta")),
         "engine_log": engine_log(os.path.join(m.get("fragdia_out") or "", "dia-quant-output", "log.txt"))}
    return {k: v for k, v in p.items() if v not in (None, "", [], {})}


def agree(values):
    """The single value a set of source rows agrees on; None if none has one; raises on conflict."""
    seen = {json.dumps(v, sort_keys=True, default=str): v for v in values if v is not None}
    if len(seen) > 1:
        raise ValueError(sorted(seen)[:3])
    return next(iter(seen.values()), None)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--set-id", required=True)
    ap.add_argument("--no-raw-read", action="store_true", help="do not open the raw files (siblings only)")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    m = manifest_row(a.manifest, a.set_id)
    import psycopg2.extras
    import corpus_ingest as ci
    cn = ci._conn(); cn.autocommit = False
    cur = cn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT id::text AS id, search_engine, search_params_json FROM delimp_searches WHERE search_name=%s",
                (m["search_name"],))
    hits = cur.fetchall()
    if len(hits) != 1 or hits[0]["search_engine"] != "fragdia":
        raise SystemExit(f"{m['search_name']}: {len(hits)} fragdia search rows (need exactly 1)")
    sid = hits[0]["id"]
    p = params(m)
    paired = []
    for x in p.get("paired_search_ids", []):
        cur.execute("SELECT id::text AS id FROM delimp_searches WHERE id::text LIKE %s", (x + "%",))
        r = cur.fetchall()
        if len(r) == 1:
            paired.append(r[0]["id"])
        else:
            print(f"  [warn] paired id {x!r} matches {len(r)} searches; ignored")
    p["paired_search_ids"] = paired
    print(f"{m['set_id']}: search {sid}; paired {paired or 'none'}")

    real = {}
    try:
        with open(m["runs_file"]) as fh:
            for line in fh:
                if line.strip():
                    real[stem(line.strip().split("\t")[0])] = line.strip().split("\t")[0]
    except OSError as e:
        print(f"  [warn] runs file unreadable: {e}")
    cur.execute("""SELECT rf.* FROM search_raw_files s JOIN raw_files rf USING (raw_path)
                   WHERE s.search_id=%s""", (sid,))
    mine = cur.fetchall()
    n_real = sum(1 for r in mine if r["raw_basename"] in real)
    print(f"  runs: {len(mine)} in the search, {n_real} located in the runs file")
    from raw_metadata import read_raw_metadata
    report = {"raw_filled": 0, "sample_filled": 0, "tissue": 0, "conflicts": 0, "no_source": 0}
    for r in mine:
        base, rp = r["raw_basename"], r["raw_path"]
        hp = real.get(base)
        # source rows: the same physical file, corroborated
        cur.execute("""SELECT rf.*, row_to_json(sm.*) AS sm FROM raw_files rf
                       LEFT JOIN delimp_sample_metadata sm USING (raw_path)
                       WHERE rf.raw_basename=%s AND rf.raw_path<>%s
                         AND ((%s::text IS NOT NULL AND rf.hive_path=%s)
                              OR rf.raw_path IN (SELECT raw_path FROM search_raw_files
                                                 WHERE search_id = ANY(%s::uuid[])))""",
                    (base, rp, hp, hp, paired))
        src = cur.fetchall()
        md = {}
        if hp and not a.no_raw_read and os.path.exists(hp):
            try:
                md = read_raw_metadata(hp, with_size=True) or {}
            except Exception as e:  # noqa: BLE001
                print(f"  [warn] cannot read {hp}: {type(e).__name__}: {str(e)[:100]}")
        if md.get("instrument_model") or md.get("instrument_serial"):
            md["instrument_model"], md["instrument_serial"] = ci._norm_instrument(
                md.get("instrument_model"), md.get("instrument_serial"))
        sets, vals = [], []
        for c in RAW_COLS:
            if c not in r or r[c] is not None:
                continue
            v = md.get(c)
            if v is None:
                try:
                    v = agree([s.get(c) for s in src])
                except ValueError as e:
                    report["conflicts"] += 1; print(f"  [conflict] {base} {c}: {e}"); continue
            if v is not None:
                sets.append(f"{c}=%s")
                vals.append(json.dumps(v, default=str) if c.endswith("_json") and not isinstance(v, str) else v)
        if hp and r.get("hive_path") is None:
            sets.append("hive_path=%s"); vals.append(hp)
            if os.path.exists(hp):
                sets.append("hive_verified_at=now()")
        if sets:
            report["raw_filled"] += 1
            cur.execute(f"UPDATE raw_files SET {', '.join(sets)} WHERE raw_path=%s", vals + [rp])
        # sample metadata
        cur.execute("SELECT * FROM delimp_sample_metadata WHERE raw_path=%s", (rp,))
        me = cur.fetchone()
        sms = [s["sm"] for s in src if s.get("sm")]
        if not me or not sms:
            report["no_source"] += (0 if sms else 1)
            continue
        sets, vals, took = [], [], []
        for c in SAMPLE_COLS:
            if me.get(c) is not None:
                continue
            try:
                v = agree([s.get(c) for s in sms])
            except ValueError as e:
                report["conflicts"] += 1; print(f"  [conflict] {base} {c}: {e}"); continue
            if v is not None:
                sets.append(f"{c}=%s"); took.append(c)
                vals.append(json.dumps(v) if c.endswith("_json") else v)
        if took:
            donor = next(s for s in src if s.get("sm"))
            cm = dict(me.get("custom_metadata_json") or {})
            for s in sms:                       # carry curation records (e.g. tissue_fill) as written
                for k, v in (s.get("custom_metadata_json") or {}).items():
                    cm.setdefault(k, v)
            cm["inherited_from"] = {"raw_path": donor["raw_path"], "fields": took,
                                    "rule": "same basename and same hive_path or paired search",
                                    "by": "fragdia_complete"}
            sets.append("custom_metadata_json=%s"); vals.append(json.dumps(cm))
            cur.execute(f"UPDATE delimp_sample_metadata SET {', '.join(sets)} WHERE raw_path=%s", vals + [rp])
            report["sample_filled"] += 1
            report["tissue"] += int("tissue_name" in took)

    # the search row, provenance, sources
    merged = {**(hits[0]["search_params_json"] or {}), **p}
    fin = m.get("finished_at") or None
    cur.execute("""UPDATE delimp_searches SET search_params_json=%s,
                          completed_at=COALESCE(completed_at, (%s::timestamp AT TIME ZONE 'America/Los_Angeles'))
                   WHERE id=%s""", (json.dumps(merged), fin, sid))
    prov = None
    if paired:
        cur.execute("SELECT * FROM delimp_search_provenance WHERE search_id = ANY(%s::uuid[])", (paired,))
        pr = cur.fetchall()
        sets, vals = [], []
        for c in PROV_COLS:
            try:
                v = agree([x.get(c) for x in pr if not (c == "scope" and x.get(c) == "unknown")])
            except ValueError:
                continue
            if v is not None:
                cond = "(scope IS NULL OR scope='unknown')" if c == "scope" else f"{c} IS NULL"
                sets.append(f"{c}=CASE WHEN {cond} THEN %s ELSE {c} END"); vals.append(v)
        note = f"FragDIA (FragPipe 25) benchmark re-search of the files in search {', '.join(paired)}; not a delivered result"
        sets.append("notes=COALESCE(notes, %s)"); vals.append(note)
        sets.append("updated_at=CURRENT_TIMESTAMP")
        cur.execute(f"UPDATE delimp_search_provenance SET {', '.join(sets)} WHERE search_id=%s", vals + [sid])
        prov = cur.rowcount
    cur.execute("DELETE FROM delimp_search_sources WHERE search_id=%s AND host='hive' AND file_role = ANY(%s)",
                (sid, [x[0] for x in SOURCES] + ["fasta_searched", "runs_file"]))
    n_src = 0
    files = [(role, os.path.join(m["fragdia_out"], rel)) for role, rel in SOURCES]
    files += [("fasta_searched", m.get("fasta_searched") or ""), ("runs_file", m.get("runs_file") or "")]
    for role, path in files:
        if path and os.path.exists(path):
            extra = {"sha256": m["parquet_sha256"]} if role == "precursor_table" else None
            cur.execute("""INSERT INTO delimp_search_sources (search_id,file_role,path,host,bytes,extracted)
                           VALUES (%s,%s,%s,'hive',%s,%s)""",
                        (sid, role, path, os.path.getsize(path), json.dumps(extra) if extra else None))
            n_src += 1
    print(f"  raw_files rows filled: {report['raw_filled']}/{len(mine)}; sample rows filled: "
          f"{report['sample_filled']} (tissue on {report['tissue']}); runs with no source row: "
          f"{report['no_source']}; conflicts: {report['conflicts']}; provenance rows updated: {prov}; "
          f"sources recorded: {n_src}; settings keys: {len(p.get('settings', {}))}; "
          f"engine-reported: {p.get('engine_log', {}).get('reported')}; "
          f"runs with mass offsets: {sum(1 for v in p.get('engine_log', {}).get('runs', {}).values() if 'ms1_offset_ppm' in v)}")
    # what is STILL empty after this, so it is said now and not found by a health scan later
    cur.execute("""SELECT count(*) AS runs, count(rf.instrument_model) AS instrument, count(rf.hive_path) AS hive_path,
                          count(sm.organism_taxon_id) AS organism, count(sm.tissue_name) AS tissue
                   FROM search_raw_files s JOIN raw_files rf USING (raw_path)
                   LEFT JOIN delimp_sample_metadata sm USING (raw_path) WHERE s.search_id=%s""", (sid,))
    print(f"  AFTER: {dict(cur.fetchone())}")
    if a.apply:
        cn.commit(); print("  APPLIED")
    else:
        cn.rollback(); print("  DRY RUN — rolled back; re-run with --apply")
    cn.close()


if __name__ == "__main__":
    main()
