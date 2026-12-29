"""fragdia_to_corpus.py — FragDIA (FragPipe 25) -> the DIA-NN-shaped frame corpus_ingest already reads.

FragDIA is FragPipe 25's own DIA engine. It is NOT the older FragPipe DIA chain (diaTracer ->
MSFragger -> ... -> bundled DIA-NN, engine `fragpipe`): there is no DIA-NN step and no report.tsv.
The result of record is `dia-quant-output/precursor.parquet`, one row per run x precursor, with
FragPipe's spaced column names. Everything below was measured on a real FragDIA 0.13.0 result
(timsTOF diaPASEF, 14 runs, 1,320,590 rows).

What this module settles, and why each matters:

1. UNITS. FragDIA writes retention times in SECONDS (apex 51-2,551 on a 42-minute gradient);
   DIA-NN and the corpus use MINUTES. Apex, start, end and FWHM are all divided by 60. Loading
   them unconverted would put every FragDIA precursor 60x later than the same precursor from any
   other engine. A result whose latest apex is under 200 is refused as "already minutes?" rather
   than divided again.

2. DECOYS. Filtered on `Is Decoy` and on the workflow's decoy tag in the protein columns, and
   counted. (This result was written with report-decoys=false and has none; a result written with
   it on would otherwise enter as identifications -- the Radiant bug class.)

3. LIBRARY Q-VALUE. `Library Precursor Q Value` is undocumented. It is stored as Lib.Q.Value only
   when it is constant per precursor across runs on the result at hand (a library-entry
   property); otherwise it stays NULL -- never 0.0, which would claim perfect library
   confidence. There is no Lib.PG.Q.Value equivalent.

3b. WHAT FRAGDIA REPORTS vs WHAT THE FILE HOLDS. precursor.parquet holds every row at run
   precursor q <= 1%. FragDIA's own counts and combined_* tables apply more: global precursor q,
   run AND global PEPTIDE q, global protein q (1%) and run protein q (5%) -- measured: 28,580
   precursors in the file, 26,746 reported. The corpus keeps the file's rows (as it does for
   DIA-NN's main report) and the q-values to filter them, EXCEPT the two peptide q-values, for
   which it has no column; the engine's own counts are recorded by fragdia_complete.py.

4. QUANTITIES. `Intensity` is FragDIA's normalised, blended MS1/MS2 value and goes to
   Precursor.Normalised. `MS2 Raw Intensity` (non-normalised, fragment level) goes to
   Precursor.Quantity and `MS1 Raw Intensity` / `MS1 Intensity` to Ms1.Area / Ms1.Normalised, so
   the corpus holds every quantity FragDIA wrote. Run-level protein MaxLFQ is read from
   combined_protein.tsv. With 2 runs FragDIA leaves `Intensity` empty; the raw values still load.

5. CONTAMINANTS. `Is Contaminant` was False on all 1,320,590 rows although 2,420 rows sit in
   `Cont_` protein groups. The flag is ignored; the corpus decides from the accession prefix, the
   same rule as every other engine (organism.is_contaminant_group).

6. MODIFICATIONS. The measured result has none at all -- not even a fixed mass on cysteine (the
   calculated peptide masses are the bare sequences). So FragPipe's notation here is implemented
   from its documented `Assigned Modifications` format ("5M(15.9949), N-term(42.0106)") and then
   CHECKED on every peptide: the mass of the sequence this module builds must equal FragDIA's own
   `Calculated Peptide Mass`. A fixed modification FragDIA applied without listing, or a notation
   this parser misreads, fails that check and the result is refused instead of stored wrong.

7. PRECURSOR M/Z. `Calculated M/Z` (theoretical, never NULL), matching what DIA-NN's Precursor.Mz
   holds. `Calibrated Observed M/Z` is NULL on some rows and is an observation, not an identity.

8. PROTEIN GROUPS are FragDIA's own inference and differ from DIA-NN's for shared peptides, so
   cross-engine agreement must be judged at precursor or peptide level, not protein group.

FragDIA writes no chromatograms and no observed fragment intensities (`pass_2_library.tsv` holds
LIBRARY intensities). Nothing here feeds the spectrum or XIC lanes; those come from FRAN's own
extractors reading the raw files.
"""
from __future__ import annotations

import os
import re

REQUIRED = ["Spectrum File", "Peptide", "Modified Peptide", "Charge", "Calculated M/Z",
            "Calculated Peptide Mass", "Assigned Modifications", "Precursor Q Value",
            "Global Precursor Q Value", "Protein Q Value", "Global Protein Q Value", "Intensity",
            "Is Decoy", "Protein Group", "Protein ID", "Gene", "Apex Retention Time",
            "Retention Time Start", "Retention Time End"]

# Monoisotopic residue masses, as corpus_ingest._AA.
_AA = {"G": 57.02146, "A": 71.03711, "S": 87.03203, "P": 97.05276, "V": 99.06841, "T": 101.04768,
       "C": 103.00919, "L": 113.08406, "I": 113.08406, "N": 114.04293, "D": 115.02694, "Q": 128.05858,
       "K": 128.09496, "E": 129.04259, "M": 131.04049, "H": 137.05891, "F": 147.06841, "R": 156.10111,
       "Y": 163.06333, "W": 186.07931, "U": 150.95364}
_H2O = 18.0105646
# (delta mass, UniMod id, residues it applies to or None for any). Residue matters only where two
# UniMod entries share a mass: -17.0265 is Gln->pyro-Glu on Q and ammonia loss on C.
_UNIMOD_BY_MASS = [(15.994915, 35, None), (57.021464, 4, None), (42.010565, 1, None),
                   (79.966331, 21, None), (0.984016, 7, None), (-18.010565, 27, None),
                   (-17.026549, 28, "Q"), (-17.026549, 385, "C")]
_MOD_TOL = 0.003        # FragPipe prints 4 decimals
MASS_TOL = 0.02         # sequence built here vs FragDIA's Calculated Peptide Mass, in Da
_TOKEN = re.compile(r"^(?:(\d+)([A-Z])|(N-term|C-term))\(([-+]?\d+(?:\.\d+)?)\)$")


class Refused(ValueError):
    """The result cannot be stored correctly. Raised instead of writing something wrong."""


def clean_run(raw: str) -> str:
    """Spectrum File -> run stem. FragDIA writes the bare stem; a path or extension comes off."""
    name = str(raw or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"\.(d|raw|mzml|mzbin)$", "", name, flags=re.I)


def _acc(entry: str) -> str:
    """'sp|ACC|NAME' / 'tr|Cont_X|NAME' / bare 'ACC' -> ACC."""
    p = str(entry or "").strip().split("|")
    return p[1] if len(p) >= 3 else p[0]


def _split(v) -> list[str]:
    return [x.strip() for x in re.split(r"[;,]", str(v)) if x.strip()] if isinstance(v, str) else []


def _mod_label(mass: float, residue: str | None) -> str:
    for m, uid, res in _UNIMOD_BY_MASS:
        if abs(mass - m) <= _MOD_TOL and (res is None or res == residue):
            return f"(UniMod:{uid})"
    return f"[{mass:+.4f}]"          # ProForma delta mass: kept exactly, never guessed into a name


def modified_sequence(peptide: str, assigned: str | None) -> tuple[str, float]:
    """(DIA-NN-style Modified.Sequence, total modification mass) from FragPipe's
    `Assigned Modifications`: comma-separated '<pos><residue>(<mass>)', 'N-term(<mass>)',
    'C-term(<mass>)', positions 1-based. Raises Refused on a token it cannot read."""
    pep = str(peptide)
    toks = [t.strip() for t in str(assigned or "").split(",") if t.strip()]
    if not toks:
        return pep, 0.0
    at: dict[int, list[str]] = {}
    total = 0.0
    for t in toks:
        m = _TOKEN.match(t)
        if not m:
            raise Refused(f"cannot read modification {t!r} on {pep}")
        mass = float(m.group(4))
        total += mass
        if m.group(3) == "N-term":
            at.setdefault(0, []).append(_mod_label(mass, pep[:1]))
        elif m.group(3) == "C-term":
            at.setdefault(len(pep) + 1, []).append(_mod_label(mass, None))
        else:
            pos, res = int(m.group(1)), m.group(2)
            if not (1 <= pos <= len(pep)) or pep[pos - 1] != res:
                raise Refused(f"modification {t!r} does not sit on a {res} in {pep}")
            at.setdefault(pos, []).append(_mod_label(mass, res))
    out = ["".join(at.get(0, []))]
    for i, aa in enumerate(pep, 1):
        out.append(aa + "".join(at.get(i, [])))
    out.append("".join(at.get(len(pep) + 1, [])))
    return "".join(out), total


def _bare_mass(peptide: str) -> float | None:
    try:
        return sum(_AA[c] for c in peptide) + _H2O
    except KeyError:
        return None


def decoy_tag(report_path: str) -> str:
    """`database.decoy-tag` from the fragpipe.workflow beside the result; FragPipe's default
    otherwise."""
    root = os.path.dirname(os.path.abspath(report_path))
    for cand in (os.path.join(root, "..", "fragpipe.workflow"), os.path.join(root, "fragpipe.workflow")):
        try:
            with open(cand, errors="replace") as fh:
                for line in fh:
                    if line.startswith("database.decoy-tag="):
                        return line.split("=", 1)[1].strip() or "rev_"
        except OSError:
            continue
    return "rev_"


def protein_maxlfq(report_path: str, table: str = "combined_protein.tsv", key: str = "Protein ID") -> dict | None:
    """(run, Protein ID) -> MaxLFQ intensity from the combined_protein.tsv beside the result, or
    None when the file is absent. Zero means "not quantified in this run" there, so zeros are
    dropped rather than stored as a quantity of 0. With table/key it reads combined_gene.tsv the
    same way."""
    path = os.path.join(os.path.dirname(os.path.abspath(report_path)), table)
    if not os.path.exists(path):
        return None
    import csv
    out = {}
    with open(path, newline="", errors="replace") as fh:
        rd = csv.reader(fh, delimiter="\t")
        head = next(rd, [])
        suffix = " MaxLFQ Intensity"
        cols = [(i, clean_run(h[:-len(suffix)])) for i, h in enumerate(head) if h.endswith(suffix)]
        if key not in head or not cols:
            return None
        pid = head.index(key)
        for row in rd:
            for i, run in cols:
                try:
                    v = float(row[i])
                except (ValueError, IndexError):
                    continue
                if v > 0:
                    out[(run, row[pid])] = v
    return out


def to_diann_frame(report_path: str, q_max: float = 0.01):
    """FragDIA precursor.parquet -> a DataFrame with DIA-NN column names, ready for corpus_ingest.

    The counts of what was dropped are printed and also left in `df.attrs["fragdia"]`."""
    import pandas as pd
    src = pd.read_parquet(report_path)
    miss = [c for c in REQUIRED if c not in src.columns]
    if miss:
        raise Refused(f"{report_path} is not a FragDIA precursor table: missing {', '.join(miss)}")
    protein_table = protein_maxlfq(report_path)
    gene_table = protein_maxlfq(report_path, "combined_gene.tsv", "Gene")
    n_in = len(src)

    tag = decoy_tag(report_path)
    decoy = src["Is Decoy"].fillna(False).astype(bool)
    # ...or a group in which EVERY member carries the decoy tag. A group that also names a
    # target is a real identification and stays.
    for col in ("Protein Group", "Protein ID"):
        decoy |= src[col].map(lambda v: bool(_split(v)) and all(x.startswith(tag) for x in _split(v)))
    src = src[~decoy]
    n_decoy = n_in - len(src)

    n_noq = int(src["Precursor Q Value"].isna().sum())
    src = src[src["Precursor Q Value"].notna()]
    before = len(src)
    src = src[src["Precursor Q Value"] <= q_max]
    n_q = before - len(src)
    if src.empty:
        raise Refused(f"no row left: {n_decoy:,} decoys, {n_noq:,} without a precursor q-value, "
                      f"{n_q:,} above q<={q_max}")
    if src["Charge"].isna().any():
        raise Refused(f"{int(src['Charge'].isna().sum()):,} rows have no Charge")
    src = src.copy()
    # A missing modification list means "none"; NaN must not become the text 'nan'.
    src["Assigned Modifications"] = src["Assigned Modifications"].where(
        src["Assigned Modifications"].notna(), "").astype(str)

    if float(src["Apex Retention Time"].max()) < 200:
        raise Refused("Apex Retention Time never exceeds 200: this does not look like seconds, "
                      "and dividing by 60 would be wrong. Check the FragDIA version.")

    # Modified sequences, built once per distinct (peptide, assigned mods) and mass-checked.
    pairs = src[["Peptide", "Assigned Modifications", "Calculated Peptide Mass"]].drop_duplicates(
        ["Peptide", "Assigned Modifications"])
    built, bad = {}, []
    for pep, assigned, calc in pairs.itertuples(index=False, name=None):
        modseq, dm = modified_sequence(pep, assigned)
        built[(pep, assigned)] = modseq
        bare = _bare_mass(pep)
        if bare is None or pd.isna(calc) or abs((bare + dm) - float(calc)) > MASS_TOL:
            bad.append((pep, assigned, calc, None if bare is None else round(bare + dm, 4)))
    if bad:
        ex = "; ".join(f"{p} [{a or 'no mods listed'}] FragDIA {c} vs built {b}" for p, a, c, b in bad[:3])
        raise Refused(f"{len(bad):,} of {len(pairs):,} peptides have a calculated mass that the "
                      f"listed modifications do not explain (a fixed modification FragDIA did not "
                      f"list, or a notation this parser misreads). Examples: {ex}")

    def col(name):
        return src[name] if name in src.columns else None

    df = pd.DataFrame(index=src.index)
    df["Run"] = src["Spectrum File"].map(clean_run)
    df["Stripped.Sequence"] = src["Peptide"].astype(str)
    df["Modified.Sequence"] = [built[k] for k in zip(src["Peptide"], src["Assigned Modifications"])]
    df["Precursor.Charge"] = src["Charge"].astype(int)
    df["Precursor.Id"] = df["Modified.Sequence"] + df["Precursor.Charge"].astype(str)
    df["Precursor.Mz"] = src["Calculated M/Z"]
    df["RT"] = src["Apex Retention Time"] / 60.0
    df["RT.Start"] = src["Retention Time Start"] / 60.0
    df["RT.Stop"] = src["Retention Time End"] / 60.0
    if col("Retention Time FWHM") is not None:
        df["FWHM"] = src["Retention Time FWHM"] / 60.0
    if col("Ion Mobility") is not None:
        df["IM"] = src["Ion Mobility"]
    if col("Library Ion Mobility") is not None:
        df["Predicted.IM"] = src["Library Ion Mobility"]
    df["Q.Value"] = src["Precursor Q Value"]
    df["Global.Q.Value"] = src["Global Precursor Q Value"]
    df["PG.Q.Value"] = src["Protein Q Value"]
    df["Global.PG.Q.Value"] = src["Global Protein Q Value"]
    if col("Probability") is not None:
        df["PEP"] = 1.0 - src["Probability"]
    df["Precursor.Normalised"] = src["Intensity"]          # the blended, normalised value: header, 4
    # FragDIA 0.13.0 also writes the values `Intensity` is blended from. The RAW ones are stored
    # where the corpus keeps non-normalised quantities, so a later comparison never has to go back
    # to the result file: MS2 Raw Intensity is the fragment-level quantity (what DIA-NN calls
    # Precursor.Quantity), MS1 Raw Intensity the precursor-level area. Absent in older results.
    if col("MS2 Raw Intensity") is not None:
        df["Precursor.Quantity"] = src["MS2 Raw Intensity"]
    if col("MS1 Raw Intensity") is not None:
        df["Ms1.Area"] = src["MS1 Raw Intensity"]
    if col("MS1 Intensity") is not None:
        df["Ms1.Normalised"] = src["MS1 Intensity"]
    # Library RT: stored as the predicted RT only if it is demonstrably in MINUTES on this
    # gradient (median |library - apex| under 15% of the apex span). A library on another scale
    # (iRT) stays out rather than being stored as minutes.
    if col("Library Retention Time") is not None and len(src):
        lib = src["Library Retention Time"].astype(float)
        apex = src["Apex Retention Time"].astype(float) / 60.0
        span = float(apex.max() - apex.min()) or 1.0
        if float((lib - apex).abs().median()) <= 0.15 * span:
            df["Predicted.RT"] = lib
    if protein_table is not None:
        # run-level MaxLFQ protein quantity from combined_protein.tsv, keyed (run, Protein ID)
        key = list(zip(src["Spectrum File"].map(clean_run), src["Protein ID"].astype(str)))
        df["PG.MaxLFQ"] = [protein_table.get(k) for k in key]
    if gene_table is not None:
        key = list(zip(src["Spectrum File"].map(clean_run), src["Gene"].astype(str)))
        df["Genes.MaxLFQ"] = [gene_table.get(k) for k in key]
    if col("Protein Probability") is not None:
        df["PG.PEP"] = 1.0 - src["Protein Probability"].astype(float)
    # `Library Precursor Q Value`: stored as the library-entry q-value ONLY if it behaves like
    # one on this result, i.e. it is the same number for a precursor in every run. If it varies by
    # run it is something else and stays out (never guessed into Lib.Q.Value).
    if col("Library Precursor Q Value") is not None and len(src):
        per = src.groupby(["Modified Peptide", "Charge"])["Library Precursor Q Value"].nunique(dropna=False)
        if int(per.max()) == 1:
            df["Lib.Q.Value"] = src["Library Precursor Q Value"]
    if col("Is Unique") is not None:
        df["Proteotypic"] = src["Is Unique"].map(lambda v: None if pd.isna(v) else int(bool(v)))

    pg = src["Protein Group"].where(
        src["Protein Group"].notna() & (src["Protein Group"].astype(str).str.strip() != ""),
        src["Protein ID"])
    df["Protein.Group"] = [";".join(dict.fromkeys(_split(v))) for v in pg]
    mapped = col("Mapped Proteins")
    indist = col("Indistinguishable Proteins")
    ids = []
    for i, g in enumerate(df["Protein.Group"]):
        extra = []
        for c in (indist, mapped):
            if c is not None:
                extra += [_acc(x) for x in _split(c.iloc[i])]
        ids.append(";".join(dict.fromkeys(g.split(";") + extra)))
    df["Protein.Ids"] = ids
    igenes = col("Indistinguishable Genes")
    genes = []
    for i, g in enumerate(src["Gene"]):
        parts = _split(g) + (_split(igenes.iloc[i]) if igenes is not None else [])
        genes.append(";".join(dict.fromkeys(parts)) or None)
    df["Genes"] = genes
    if col("Organism") is not None:
        df["Organism"] = src["Organism"]

    dup = int(df.duplicated(["Run", "Precursor.Id"]).sum())
    if dup:                                   # keep the most confident copy, in the original order
        best = df.sort_values("Q.Value", kind="stable").drop_duplicates(["Run", "Precursor.Id"]).index
        df = df.loc[df.index.isin(best)]
    n_cont = int(df["Protein.Group"].str.contains(r"(?:^|;)(?:Cont_|CON__|cRAP)", regex=True).sum())
    n_noint = int((~(df["Precursor.Normalised"] > 0)).sum())
    stats = {"rows_in": n_in, "dropped_decoy": n_decoy, "dropped_no_q": n_noq,
             "dropped_above_q": n_q,
             "dropped_duplicate": dup, "rows_out": len(df), "runs": int(df["Run"].nunique()),
             "precursors": int(df["Precursor.Id"].nunique()),
             "protein_groups": int(df["Protein.Group"].nunique()),
             "contaminant_rows": n_cont, "rows_without_intensity": n_noint,
             "modified_rows": int((df["Modified.Sequence"] != df["Stripped.Sequence"]).sum()),
             "decoy_tag": tag}
    df.attrs["fragdia"] = stats
    print(f"  fragdia: {n_in:,} rows -> dropped {n_decoy:,} decoys, {n_noq:,} without a q-value, {n_q:,} above q<={q_max}, "
          f"{dup:,} duplicates -> {len(df):,}; runs={stats['runs']}; "
          f"{stats['precursors']:,} precursors, {stats['protein_groups']:,} protein groups; "
          f"{n_cont:,} contaminant rows; {stats['modified_rows']:,} modified; "
          f"RT seconds -> minutes; library q-value {'stored' if 'Lib.Q.Value' in df else 'left NULL'}; "
          f"raw quantity {'stored' if 'Precursor.Quantity' in df else 'absent'}, "
          f"protein MaxLFQ {'stored' if 'PG.MaxLFQ' in df else 'absent'}, "
          f"predicted RT {'stored' if 'Predicted.RT' in df else 'left NULL'}", flush=True)
    return df


if __name__ == "__main__":
    import json
    import sys
    try:
        d = to_diann_frame(sys.argv[1])
    except Refused as e:
        sys.exit(f"fragdia_to_corpus: REFUSED: {e}")
    print(json.dumps(d.attrs["fragdia"], indent=2))
    print(d.head(3).T.to_string())
