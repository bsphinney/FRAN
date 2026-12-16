"""resolve_sample_tissue.py - work out what each run's sample WAS from what people wrote down.

delimp_sample_metadata.tissue_name has never had a writer: it is empty for every row. The marker
predictor (predict_tissue.py) is human-only and labels about 1% of runs. But people named most
samples somewhere. CoreOmics comes first, because the customer described the samples there; the file
name, the search name and the folders follow. It records WHICH source it used and the words matched.

A run reaches a CoreOmics submission by the link recorded at ingest, by a PROT number in its path or
search name, or by a service folder matched with high confidence (that last route is kept apart as
`coreomics (folder match)`: where it can be checked it disagrees with the recorded link ~1 in 5).

RULES
  * Every source is read for every run. A run is `resolved` only if all sources that say anything
    agree; otherwise it is `conflict` and lists them. Nothing is settled by majority.
  * A source that names several tissues (a submission with liver AND brain) is not evidence about one
    run, so it is ignored for that run and recorded as `mixed`.
  * Serum, plasma and blood cells are different materials and never merged.
  * No evidence is `unknown`. Species, customer or neighbouring plates are never used to guess.

Dry run by default and read-only. --tsv FILE writes the full table for review.
"""
import argparse
import csv
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# material -> pattern, matched on text already split at camelCase, digits and punctuation.
# House abbreviations (Plas, CaUrin, ReMedu, LeftVentricl, musc) come from real file names.
W = {
    "plasma": r"\bplas(m|ma|mas)?\b",
    "serum": r"\bserum\b|\bsera\b|\bserums\b",
    "blood cells": r"\brbcs?\b|\berythrocyt\w*|\bblood ?cells?\b|\bplatelets?\b|\bpbmcs?\b|\bleu[ck]ocyt\w*",
    "whole blood": r"\bwhole blood\b",
    # "Cat-blood" turned out to be lysed red cells: the word alone does not say which fraction.
    "blood (fraction not stated)": r"\bblood\b(?! ?cells?\b)",
    "urine": r"\burin(e|es|ary)?\b",
    "CSF": r"\bcsf\b|\bcerebrospinal\b",
    "sputum": r"\bsputum\b",
    "wound exudate": r"\bexudates?\b",
    "extracellular vesicles": r"\bevs?\b(?! ?\d)|\bexosom\w*|\bextracellular vesicles?\b",
    "wastewater": r"\bwaste ?wa(ter)?\b",
    "pollen": r"\bpollen\b",
    "grape/wine": r"\bgrapes?\b|\bwines?\b",
    "flour/grain": r"\bflours?\b|\bgrains?\b",
    "saliva": r"\bsalivas?\b|\bsaliv\b"
    r"|\bsaliva(by)\w*",
    "milk": r"\bmilk\b|\bcolostrum\b",
    "tears": r"\btears\b|\btear (fluid|film)\b",
    "synovial fluid": r"\bsynovial\b|\bsy ?fl\b",
    "liver": r"\blivers?\b|\bhepatic\b|\bhepatocyt\w*",
    "brain": r"\bbrains?\b|\bhippocamp\w*|\bcerebell\w*|\bcerebr(um|al)\b|\bcereb\b|\bstriat(um|al)\b|\bprefrontal\b|\bpfc\b",
    "kidney": r"\bkidneys?\b|\bkidni\b|\brenal\b|(?:\b|\d)re ?(?:medu|cort)\w*|\bglomerul\w*",
    "heart": r"\bhearts?\b|\bcardiac\b|\bmyocard\w*|\bleft ventricl\w*|\bivs\b|\bcardiomyocyt\w*",
    "lung": r"\blungs?\b|\bpulmonary\b",
    "lung lavage fluid": r"\b(lung|bronchoalveolar) ?lavage\b|\bbalf?\b",
    "skeletal muscle": r"\bmuscles?\b|\bquadriceps?\b|\bgastrocnem\w*|\bsoleus\b",
    "pancreas": r"\bpancrea\w*|\bislets?\b",
    "spleen": r"\bspleens?\b",
    "intestine": r"\bintestin\w*|\bcolon\b|\bjejun\w*|\bileum\b|\bduoden\w*",
    "stomach": r"\bstomach\b|\bgastric\b|\bgastro\b|\bmucosa\b",
    "skin": r"\bskin\b|\bepiderm\w*|\bdermal\b",
    "hair": r"\bhairs?\b|\bfur\b",
    "tooth enamel": r"\benamel\b|\bteeth\b|\btooth\b",
    "bone": r"\bbones?\b(?! marrow)",
    "bone marrow": r"\bbone marrow\b",
    "cartilage": r"\bcartilage\b|\bcartilaj\b|\bchondrocyt\w*",
    "tendon": r"\btendons?\b|\bligaments?\b",
    "eye": r"\bretinas?\b|\bcorneas?l?\b|\bvitreous\b|\baqueous humou?r\b",
    "adipose": r"\badipos\w*|\badipocyt\w*",
    "testis/sperm": r"\btestis\b|\btestes\b|\bsperm\w*|\bsemen\b",
    "ovary/oocyte": r"\bovar\w*|\boocyt\w*|\bfollicular\b",
    "placenta": r"\bplacent\w*",
    "mammary": r"\bmammary\b",
    "cell line": r"\bhe ?la\b|\bhel \d+|\bhek ?(293)?\b|\bk ?562\b|\ba ?549\b|\bhep ?g2\b|\bjurkat\b|\bmcf ?7\b|\bu2 ?os\b|\bcaco ?2\b|\bcho\b|\bcell lines?\b",
}
PAT = {k: re.compile(v, re.I) for k, v in W.items()}
# Words that name a compartment, a control, a library or a method, not the sample.
NOT_SAMPLE = re.compile(r"\bplasma membranes?\b|\bplasma (nrch|librar\w*|libra)\b|\bpurified from \w+ milk\b", re.I)
# In a submission these are control wells on a plate list. In a file name they ARE the sample.
CONTROLS = re.compile(r"\bhe ?la (pre|post|std|qc|control|\d+)\b|\bhela? \d+( ?ng)?\b", re.I)
VAGUE = "blood (fraction not stated)"
SOURCES = ("coreomics", "coreomics (folder match)", "file name", "search name", "folder")


def words(text):
    """Split the way people pack names: CatPlas-Dia_60m -> 'Cat Plas Dia 60 m'."""
    t = re.sub(r"([a-z])([A-Z])", r"\1 \2", text or "")
    t = re.sub(r"([A-Z]{2,})([A-Z][a-z])", r"\1 \2", t)
    # Split digits off long words only (Cat13LeftVentricl, plasma28iul21), so K562 and U2OS survive.
    t = re.sub(r"([A-Za-z]{3,})(\d)", r"\1 \2", t)
    t = re.sub(r"(\d)([A-Za-z]{4,})", r"\1 \2", t)
    t = re.sub(r"[^A-Za-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def tissues(text, submission=False):
    t = words(text)
    if submission:
        t = CONTROLS.sub(" ", t)
    t = NOT_SAMPLE.sub(" ", t)
    hit = {k: m.group(0) for k, p in PAT.items() for m in [p.search(t)] if m}
    if len(hit) > 1:            # any specific material beats the bare word "blood"
        hit.pop(VAGUE, None)
    if "lung lavage fluid" in hit:
        hit.pop("lung", None)
    return hit


def resolve(evidence):
    """evidence: {source: {tissue: matched words}} -> (status, tissue, source, matched, detail)."""
    single = {s: next(iter(h.items())) for s in SOURCES for h in [evidence.get(s) or {}] if len(h) == 1}
    mixed = [s for s in SOURCES if len(evidence.get(s) or {}) > 1]
    if any(t != VAGUE for t, _ in single.values()):     # bare "blood" cannot contradict "blood cells"
        single = {s: v for s, v in single.items() if v[0] != VAGUE}
    names = {t for t, _ in single.values()}
    detail = "; ".join(f"{s}={t}" for s, (t, _) in single.items())
    if len(names) == 1:
        s = next(s for s in SOURCES if s in single)
        return "resolved", single[s][0], s, single[s][1], detail
    if len(names) > 1:
        return "conflict", None, None, None, detail
    return ("mixed" if mixed else "unknown"), None, None, None, ",".join(mixed)


def load_curated(path):
    """Facts a person stated (a paper, a deposit, an email), one rule per line, first match wins:
    kind (stem|regex), pattern, organism regex, tissue, source, confidence.
    The file names customers and folders, so it is NOT in this public repo; pass it with --curated."""
    stems, rules = {}, []
    if path:
        with open(path, newline="") as fh:
            for r in csv.DictReader(fh, delimiter="\t"):
                if r["kind"] == "stem":
                    stems[r["pattern"]] = r
                else:
                    rules.append((re.compile(r["pattern"], re.I), re.compile(r["organism"] or ".*", re.I), r))
    return stems, rules


def curated(stem, organism, blob, facts):
    stems, rules = facts
    if stem in stems:
        return stems[stem]
    return next((r for pat, org, r in rules if pat.search(blob) and org.search(organism or "")), None)


NO_SAMPLE = re.compile(r"(^|[_\-\s])(blank|wash|none)([_\-\s\d]|$)", re.I)


def split_path(p):
    """(file name, folders). Inside a service directory every folder below the campus level counts."""
    parts = [x for x in re.split(r"[\\/]+", p or "") if x]
    if not parts:
        return "", []
    low = [x.lower() for x in parts]
    for i, x in enumerate(low[:-1]):
        if x in ("on_campus", "off_campus") and i and low[i - 1] == "service":
            return parts[-1], parts[i + 1:-1]
    return parts[-1], parts[-4:-1]


def load(cur):
    cur.execute("SELECT raw_path, organism_name FROM delimp_sample_metadata")
    org = dict(cur.fetchall())
    cur.execute("SELECT srf.raw_path, s.search_name, sp.coreomics_submission_id FROM search_raw_files srf "
                "JOIN delimp_searches s ON s.id = srf.search_id "
                "LEFT JOIN delimp_search_provenance sp ON sp.search_id = s.id")
    names, subs = defaultdict(set), defaultdict(set)
    for p, n, s in cur.fetchall():
        names[p].add(n or "")
        if s:
            subs[p].add(s)
    cur.execute("SELECT submission_id, internal_id, coalesce(description,'') || ' ' || coalesce(other_info,'') "
                "FROM coreomics_submissions_cache")
    text, prot = {}, {}
    for sid, iid, t in cur.fetchall():
        text[sid] = [t, ""]
        if iid:
            prot[iid.upper()] = sid
    cur.execute("SELECT submission_id, string_agg(coalesce(sample_name,'') || ' ' || coalesce(condition_name,''), ' / ') "
                "FROM coreomics_samples_cache GROUP BY 1")
    for sid, t in cur.fetchall():
        if sid in text:
            text[sid][1] = t
    cur.execute("SELECT submission_id, service_folder FROM delimp_submission_service_dir "
                "WHERE match_confidence = 'high' AND nullif(service_folder,'') IS NOT NULL")
    folders = defaultdict(set)
    for sid, f in cur.fetchall():
        folders[[x for x in re.split(r"[\\/]+", f.lower()) if x][-1]].add(sid)
    cur.execute("SELECT raw_path, hive_path FROM raw_files WHERE nullif(hive_path,'') IS NOT NULL")
    hive = defaultdict(set)
    for p, h in cur.fetchall():
        hive[p].add(h)
    return org, names, subs, text, prot, folders, hive


def submission_tissues(sids, text):
    """What the submission says. Its sample list is read only when the description names nothing."""
    if len(sids) != 1:
        return {}
    t = text.get(next(iter(sids)), ["", ""])
    # "MYMY+RAEG+RHFE+Bat Milk" is a plate list: its one tissue word describes a few wells, not all.
    if t[0].count("+") >= 2:
        return {}
    return tissues(t[0], True) or tissues(t[1], True)


def run_key(path):
    """One acquisition has a row per search. Copies share evidence when the file name is distinctive."""
    stem = re.sub(r"\.(d|raw|mzml|wiff)$", "", split_path(path)[0], flags=re.I).lower()
    return stem if len(stem) >= 12 and re.search(r"\d{3,}", stem) else path


def run(cur, facts=({}, [])):
    org, names, subs, text, prot, folders, hive = load(cur)
    groups = defaultdict(list)
    for p, o in org.items():
        groups[(run_key(p), o)].append(p)
    out = []
    for (_, o), paths in groups.items():
        nm = sorted({n for p in paths for n in names.get(p, ())})
        sb = {x for p in paths for x in subs.get(p, ())}
        places = list(paths) + [h for p in paths for h in hive.get(p, ())]
        if not sb:
            nums = re.findall(r"PROT[_-]?0*(\d{2,4})(?!\d)", " ".join(places + nm), re.I)
            sb = {prot[k] for k in (f"PROT_{int(n):04d}" for n in nums) if k in prot}
        fm = set() if sb else {x for pl in places for part in re.split(r"[\\/]+", pl.lower())[:-1]
                               for x in folders.get(part, ())}
        dirs = sorted({d for p in places for d in split_path(p)[1]})
        ev = {"coreomics": submission_tissues(sb, text),
              "coreomics (folder match)": submission_tissues(fm, text),
              "file name": tissues(split_path(paths[0])[0]), "search name": tissues(" / ".join(nm)),
              "folder": tissues(" / ".join(dirs))}
        if o and not o.startswith("Homo sapiens"):      # a HeLa QC mention says nothing about a bat
            ev = {k: {t: m for t, m in v.items() if t != "cell line"} for k, v in ev.items()}
        if set(ev["folder"]) == {"extracellular vesicles"} and (o or "").split(" ")[0] not in ("Homo", "Mus", "Canis"):
            ev["folder"] = {}       # one lab's parent folder says EV; its cow and macaque jobs are not
        got = resolve(ev)
        stem = re.sub(r"\.(d|raw|mzml|wiff)$", "", split_path(paths[0])[0], flags=re.I)
        fact = curated(stem.lower(), o, " | ".join([stem] + places + nm), facts)
        if NO_SAMPLE.search(stem):
            got = ("no sample", None, None, None, "blank or empty well")
        elif fact:
            got = ("resolved", fact["tissue"], fact["source"], "curated:" + fact["confidence"], got[4])
        out.extend((p, o) + got for p in paths)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--tsv")
    ap.add_argument("--curated", help="private TSV of stated facts, see load_curated()")
    ap.add_argument("--apply", action="store_true", help="write tissue_name (only rows that are empty or ours)")
    ap.add_argument("--undo", action="store_true", help="clear every tissue_name this script wrote")
    a = ap.parse_args()
    from coreomics_import import _conn
    conn = _conn()
    if a.undo:
        cur = conn.cursor()
        cur.execute("UPDATE delimp_sample_metadata SET tissue_name = NULL, "
                    "custom_metadata_json = nullif(custom_metadata_json - 'tissue_fill', '{}'::jsonb) "
                    "WHERE custom_metadata_json ? 'tissue_fill'")
        print("cleared", cur.rowcount)
        conn.commit()
        return
    cur = conn.cursor()
    rows = run(cur, load_curated(a.curated))
    conn.rollback()
    report(rows)
    if a.apply:
        print("written", apply(conn, rows))
    conn.close()
    if a.tsv:
        with open(a.tsv, "w", newline="") as fh:
            w = csv.writer(fh, delimiter="\t")
            w.writerow("raw_path organism status tissue source matched detail".split())
            w.writerows(rows)


def confidence(r):
    if (r[5] or "").startswith("curated:"):
        return r[5].split(":")[1]
    return "high" if r[4] == "coreomics" or r[6].count("=") > 1 else "medium"


def apply(conn, rows):
    """One transaction. Never touches a tissue someone else entered. Says where each value came from."""
    from psycopg2.extras import execute_values
    cur = conn.cursor()
    cur.execute("SET lock_timeout = '20s'")
    vals = [(r[0], r[3], r[4], confidence(r)) for r in rows if r[2] == "resolved"]
    sql = """UPDATE delimp_sample_metadata m SET tissue_name = t.tissue,
                     custom_metadata_json = coalesce(m.custom_metadata_json, '{}'::jsonb) || jsonb_build_object(
                       'tissue_fill', jsonb_build_object('source', t.src, 'confidence', t.conf,
                                                         'by', 'resolve_sample_tissue', 'on', current_date))
                   FROM (VALUES %s) AS t (raw_path, tissue, src, conf) WHERE m.raw_path = t.raw_path
                     AND (m.tissue_name IS NULL OR m.custom_metadata_json ? 'tissue_fill')
                     AND (m.tissue_name IS DISTINCT FROM t.tissue
                          OR m.custom_metadata_json #>> '{tissue_fill,source}' IS DISTINCT FROM t.src)"""
    n = 0
    for k in range(0, len(vals), 2000):      # the service account may not create temp tables
        execute_values(cur, sql, vals[k:k + 2000], page_size=2000)
        n += cur.rowcount
    if n > len(vals):
        conn.rollback()
        raise SystemExit(f"refusing: {n} updates for {len(vals)} values")
    conn.commit()
    return n


def report(rows):
    n = len(rows)
    print(f"{n:,} runs")
    for s, c in Counter(r[2] for r in rows).most_common():
        print(f"  {s:9s}{c:7,d}  {100 * c / n:5.1f}%")
    print("resolved, by source:", dict(Counter(r[4] for r in rows if r[2] == "resolved")))
    print("resolved, by tissue:", Counter(r[3] for r in rows if r[2] == "resolved").most_common())
    print("conflicts:", Counter(r[6] for r in rows if r[2] == "conflict").most_common(25))


if __name__ == "__main__":
    main()
