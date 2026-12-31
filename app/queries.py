"""
All SQL for the corpus browser. Every function:
  - names its `tables` so db.query() can enforce the public-layer allowlist,
  - uses %s / %(name)s placeholders only (no string interpolation of input),
  - leans on the schema's indexes (idx_prec_stripped_charge, idx_prec_search,
    idx_proteins_group, idx_proteins_gene, idx_consensus_stripped, etc.).
"""

from __future__ import annotations

import itertools
import os
import re
from functools import lru_cache
from typing import Any

from .db import (
    CACHE,
    SLOW_CACHE,
    elevated,
    estimate_distinct,
    estimate_non_null,
    estimate_rows,
    estimate_value_distribution,
    query,
)
from . import collab
from .mods import merge_forms
from .proforma import mod_name, sites_in_protein


def _exact_or_none(sql: str, table: str):
    """Exact COUNT for a small table; on any error (e.g. timeout) return None so
    the dashboard card shows "—" instead of 503-ing the whole overview."""
    try:
        return query(sql, tables=[table], fetch="val")
    except Exception:  # noqa: BLE001
        return None


MAX_PAGE = 200  # never let the browser pull more than this many rows at once

# A genuinely IDENTIFIED organism: non-null, non-empty, and not a junk sentinel string.
# Ingest canonicalizes these to NULL (organism.py), but an in-flight ingest (or a legacy
# row) can still carry the literal string "Unknown"/"nan"/etc — this read-side predicate
# is the safety net so such a value can NEVER render as a bogus species on any list/count.
# Single definition; reuse everywhere a species list/count is built (CLAUDE.md rule #3).
_SENTINEL_ORGS = ("unknown", "unknwon", "none", "nan", "null", "n/a", "na", "undetermined", "")
_REAL_ORG_PRED = (
    "organism_name IS NOT NULL AND organism_name <> '' "
    "AND lower(trim(organism_name)) NOT IN ('unknown','unknwon','none','nan','null','n/a','na','undetermined','standard') "
    # parse-artifact junk, not an organism. Uses starts_with() (not ILIKE '...%') ON PURPOSE: a
    # literal % in a predicate string collides with psycopg2's %s parameter parsing whenever the
    # surrounding query also binds params (e.g. LIMIT %s) -> IndexError, which silently emptied the
    # dashboard species doughnut. starts_with avoids the % entirely.
    "AND NOT starts_with(lower(trim(organism_name)), 'translate_table')"
)

# One species, one row. organism_name is stored as UniProt writes it, so the SAME organism arrives
# under several spellings — "Saccharomyces cerevisiae" and "Saccharomyces cerevisiae (strain ATCC
# 204508 / S288c)" are both 4932, and Toxoplasma gondii arrives three ways. Grouping by NAME (which
# is what this did while organism_taxon_id was only 70.7% populated, to stop a species splitting into
# a with-taxid row and a NULL row) therefore listed 8 species twice, over 346 runs.
#
# organism_taxon_id is now 96.8% populated — every row that has a name has a taxid except one parse
# artifact, which _REAL_ORG_PRED already excludes — so the taxid is the safe grouping key and the
# original split hazard is gone. Rows with no taxid still fall back to grouping by their own name.
_ORG_GROUP = "COALESCE(organism_taxon_id::text, 'name:' || organism_name)"

# Display label for a merged group: the name with strain/serotype/subspecies detail removed, so the
# heading reads "Oryza sativa" rather than whichever of subsp. indica / japonica sorted first. MIN()
# only picks between spellings that already agree after stripping. No % anywhere in these patterns —
# see the note above query() calls about psycopg2 parameter binding.
_ORG_LABEL = (
    r"MIN(regexp_replace(organism_name, "
    r"'\s*\(.*$|\s+subsp\..*$|\s+serotype\s.*$|\s+serovar\s.*$|\s+str\.\s.*$', ''))"
)
_ORG_STRIP_RE = r"'\s*\(.*$|\s+subsp\..*$|\s+serotype\s.*$|\s+serovar\s.*$|\s+str\.\s.*$'"

# How many SPECIES the corpus holds: taxa, then folded onto the display label, so two strain
# taxa of one species ("Saccharomyces cerevisiae" and its S288c strain) are one. The dashboard,
# the proteins showcase and the species showcase all use this, so they agree (135 taxa, 124
# species on 2026-12-29).
_N_SPECIES_SQL = (
    f"SELECT COUNT(DISTINCT lab) FROM (SELECT {_ORG_LABEL} AS lab FROM delimp_sample_metadata m "
    f"WHERE {_REAL_ORG_PRED} "
    "AND EXISTS (SELECT 1 FROM search_raw_files srf WHERE srf.raw_path = m.raw_path) "
    f"GROUP BY {_ORG_GROUP}) q"
)

# A RUN is one acquisition, identified by its file name. raw_files and delimp_sample_metadata are
# keyed by raw_path, and the same acquisition is stored under more than one path (copies on two
# drives, re-ingests): on 2026-12-29 there were 45,402 path rows for 19,011 file names, and
# COUNT(*) reported 20,738 human "runs" where there were 8,629. Every run count joins raw_files as
# rf and uses this. The engine-comparison pages already key runs the same way.
_N_RUNS_SQL = "COUNT(DISTINCT rf.raw_basename)"


def _org_names(name: str) -> list[str]:
    """Every stored spelling of the species `name` belongs to: the name itself, any name sharing
    its taxon id, and any name that reads as `name` once strain detail is stripped. Species lists
    show the stripped label, so a lookup by exact name alone found nothing for some species and
    only one spelling's data for others."""
    def _p() -> list[str]:
        try:
            rows = query(
                f"""SELECT DISTINCT organism_name FROM delimp_sample_metadata
                     WHERE organism_name = %s
                        OR regexp_replace(organism_name, {_ORG_STRIP_RE}, '') = %s
                        OR organism_taxon_id IN (
                             SELECT organism_taxon_id FROM delimp_sample_metadata
                              WHERE organism_taxon_id IS NOT NULL
                                AND (organism_name = %s
                                     OR regexp_replace(organism_name, {_ORG_STRIP_RE}, '') = %s))""",
                (name, name, name, name), tables=["delimp_sample_metadata"])
            names = sorted({r["organism_name"] for r in rows if r.get("organism_name")})
        except Exception:  # noqa: BLE001 - returned empty, which the cache does not keep
            names = []
        return names
    # A failed or empty lookup falls back to the one name for THIS request only; caching the
    # fallback would pin a species page to a single spelling for 30 minutes.
    return SLOW_CACHE.get_or_set(f"org_names_{name}", _p) or [name]


# Complement: a run whose organism is NOT identified (NULL/empty/sentinel) — counted as
# "pending species ID", never shown as a species.
_UNIDENTIFIED_ORG_PRED = (
    "(organism_name IS NULL OR organism_name = '' "
    "OR lower(trim(organism_name)) IN ('unknown','unknwon','none','nan','null','n/a','na','undetermined'))"
)

# Clean "distinct genes" = proteome depth. The raw `gene` field is dirty: DIA-NN writes accessions,
# isoform suffixes, and semicolon-joined MULTI-gene strings into it, so raw COUNT(DISTINCT gene) for
# human is ~29k — impossible (the human proteome is ~20k). Clean = first ';' token, upper-cased,
# dropping PURE UniProt accessions (10-char TrEMBL like A0A…, or 6-char [OPQ]#### ) → human ~19k.
# (No literal % so it's safe to interpolate alongside %s params.)
_N_GENES_SQL = ("COUNT(DISTINCT upper(split_part(gene,';',1))) FILTER (WHERE "
                "split_part(gene,';',1) ~ '^[A-Za-z]' AND "
                "upper(split_part(gene,';',1)) !~ '(^[A-Z][0-9][A-Z0-9]{8}$)|(^[OPQ][0-9][A-Z0-9]{3}[0-9]$)')")

# Python mirror of the clean-gene rule, for code paths that dedup genes in Python (species_detail).
_ACC_RE = re.compile(r"(^[A-Z][0-9][A-Z0-9]{8}$)|(^[OPQ][0-9][A-Z0-9]{3}[0-9]$)")
def _clean_gene_symbol(g: str | None) -> str | None:
    tok = (g or "").split(";")[0].strip()
    if not tok or not tok[0].isalpha():
        return None
    u = tok.upper()
    return None if _ACC_RE.match(u) else u


def _lab_institute_overrides() -> dict[str, str]:
    """pi_key (lowercased 'first last') -> institution, for labs whose CoreOmics `institute` is blank
    (AI-researched, stored in delimp_lab_institute_override). Cached; empty if the table is absent."""
    def _p() -> dict[str, str]:
        try:
            rows = query("SELECT pi_key, institute FROM delimp_lab_institute_override",
                         tables=["delimp_lab_institute_override"])
            return {r["pi_key"]: r["institute"] for r in rows if r.get("pi_key") and r.get("institute")}
        except Exception:  # noqa: BLE001 — table not created yet
            return {}
    return CACHE.get_or_set("lab_institute_overrides", _p)


def component_versions() -> list[dict[str, Any]]:
    """Latest recorded version per pipeline component, newest first.

    DISTINCT ON keeps one row per component out of an append-only log, so the endpoint shows what is
    current rather than every run ever. Empty list if the ingest side has not stamped anything yet."""
    def _p() -> list[dict[str, Any]]:
        try:
            return query(
                """SELECT DISTINCT ON (component)
                          component, version, git_sha, recorded_at
                     FROM delimp_component_version
                    ORDER BY component, recorded_at DESC""",
                tables=["delimp_component_version"])
        except Exception:  # noqa: BLE001 — table not created until the first stamped ingest
            return []
    return SLOW_CACHE.get_or_set("component_versions", _p)


def _proteome_reference() -> dict[int, dict[str, Any]]:
    """taxon_id -> {ncbi, reviewed, isoforms}: reference proteome sizes. ncbi = NCBI #protein-coding
    genes (the authoritative '% of proteome' denominator); reviewed/isoforms = UniProt Swiss-Prot
    (shown for context). Cached; empty if the table is absent."""
    def _p() -> dict[int, dict[str, Any]]:
        try:
            rows = query("SELECT taxon_id, ncbi_protein_coding, reviewed_count, reviewed_isoforms "
                         "FROM delimp_proteome_reference", tables=["delimp_proteome_reference"])
            return {int(r["taxon_id"]): {"ncbi": r["ncbi_protein_coding"], "reviewed": r["reviewed_count"],
                                         "isoforms": r["reviewed_isoforms"]}
                    for r in rows if r.get("taxon_id")}
        except Exception:  # noqa: BLE001
            return {}
    return CACHE.get_or_set("proteome_reference", _p)


def _pct_proteome(n_genes, taxon_id, ref=None):
    """ESTIMATE of gene coverage for species with no gene reference loaded: cleaned distinct gene
    names / NCBI protein-coding genes. The numerator is "distinct strings we saw" (aliases,
    non-coding and contaminant names included), so it can exceed the reference. When it does there
    is no estimate: pct is None and over_reference is set. It used to be capped, which printed
    "100% of human genes" from 26,011 names against 20,076 genes. None when no NCBI reference."""
    try:
        tid = int(taxon_id) if taxon_id else None
    except (TypeError, ValueError):
        tid = None
    r = (ref if ref is not None else _proteome_reference()).get(tid) if tid else None
    denom = (r or {}).get("ncbi") or 0
    if not denom or not n_genes:
        return None
    over = n_genes > denom
    return {"pct": None if over else round(100 * n_genes / denom), "ref_genes": denom,
            "measured": False, "over_reference": over, "n_observed_symbols": n_genes,
            "reviewed": (r or {}).get("reviewed"), "reviewed_isoforms": (r or {}).get("isoforms")}


# Evidence a gene needs before it counts as covered. "Seen at least once" is not a usable bar for a
# corpus this size: every search admits about 1% false protein groups, and over thousands of
# searches those add up to nearly every gene in the database. On 2026-12-29 the any-evidence count
# for human was 18,824 of 19,297 genes (98%), including 342 of the 419 olfactory receptor genes,
# which are not expressed in the tissues the corpus holds. With the bar below it was 15,392 (80%)
# and at most 5 olfactory receptors.
COVERAGE_EVIDENCE = {"min_peptides": 2, "min_searches": 2, "single_gene_group": True}


def _coverage_dict(n_any, n_confident, n_reference, n_observed_symbols=None):
    """Shape of a MEASURED coverage figure. pct is the confident one; pct_any is kept so the page
    can show how much the loose count overstates."""
    if not n_reference:
        return None
    return {"pct": round(100 * n_confident / n_reference), "ref_genes": int(n_reference),
            "measured": True, "over_reference": False,
            "n_covered": int(n_confident), "n_any": int(n_any),
            "pct_any": round(100 * n_any / n_reference),
            "n_observed_symbols": n_observed_symbols, "evidence": dict(COVERAGE_EVIDENCE)}


def _reference_taxa() -> set[int]:
    """Taxa with a gene reference loaded (approved symbols, aliases, previous symbols)."""
    def _p() -> set[int]:
        try:
            return {int(r["taxon_id"]) for r in query(
                "SELECT DISTINCT taxon_id FROM delimp_gene_reference",
                tables=["delimp_gene_reference"]) if r.get("taxon_id")}
        except Exception:  # noqa: BLE001 - table absent
            return set()
    return SLOW_CACHE.get_or_set("gene_reference_taxa", _p)


def _measured_gene_coverage(name: str, taxon_id, n_observed_symbols=None, names=None):
    """Coverage of the species' protein-coding genes, each observed symbol resolved through the
    gene reference. A gene is covered when some protein group names only that gene and was seen
    with min_peptides or more peptides in min_searches or more searches. None when the species
    has no reference or the query fails (callers fall back to the estimate)."""
    try:
        tid = int(taxon_id) if taxon_id else None
    except (TypeError, ValueError):
        tid = None
    if not tid or tid not in _reference_taxa():
        return None
    def _p():
        try:
            row = query(
                """WITH obs AS (
                     SELECT upper(btrim(g)) AS sym,
                            (array_length(string_to_array(gene, ';'), 1) = 1
                             AND max_pep >= %s AND n_searches >= %s) AS strong
                     FROM delimp_mv_species_proteins, unnest(string_to_array(gene, ';')) g
                     WHERE organism_name = ANY(%s) AND gene IS NOT NULL AND btrim(g) <> ''),
                   j AS (
                     SELECT r.approved_symbol AS a, bool_or(obs.strong) AS strong
                     FROM obs JOIN delimp_gene_reference r
                       ON r.taxon_id = %s AND r.symbol_upper = obs.sym
                     GROUP BY 1)
                   SELECT COUNT(*) AS n_any, COUNT(*) FILTER (WHERE strong) AS n_confident,
                          (SELECT COUNT(DISTINCT approved_symbol) FROM delimp_gene_reference
                            WHERE taxon_id = %s) AS n_reference
                   FROM j""",
                (COVERAGE_EVIDENCE["min_peptides"], COVERAGE_EVIDENCE["min_searches"],
                 list(names or [name]), tid, tid),
                tables=["delimp_mv_species_proteins", "delimp_gene_reference"],
                fetch="one", timeout_ms=30000)
        except Exception:  # noqa: BLE001
            return None
        if not row or not row.get("n_any"):
            return None
        return _coverage_dict(int(row["n_any"]), int(row["n_confident"] or 0),
                              int(row["n_reference"] or 0), n_observed_symbols)
    return SLOW_CACHE.get_or_set(f"gene_coverage_{name}_{tid}", _p)


def _species_coverage(name, n_genes, taxon_id, ref=None, names=None):
    """Measured coverage where a gene reference exists, else the estimate. One rule for the
    species page, the spotlight card and both tables, so they cannot disagree."""
    est = _pct_proteome(n_genes, taxon_id, ref)
    m = _measured_gene_coverage(name, taxon_id, n_genes, names)
    if not m:
        return est
    m["reviewed"] = (est or {}).get("reviewed")
    m["reviewed_isoforms"] = (est or {}).get("reviewed_isoforms")
    return m


def _page(limit: int | None, offset: int | None) -> tuple[int, int]:
    lim = min(int(limit or 50), MAX_PAGE)
    off = max(int(offset or 0), 0)
    return lim, off


# ---------------------------------------------------------------------------
# Overview dashboard (cached, cheap aggregates) — "watch it populate"
# ---------------------------------------------------------------------------
def overview_counts() -> dict[str, Any]:
    def _producer() -> dict[str, Any]:
        # Snapshot dashboard. Small tables get exact COUNT(*); the big
        # delimp_precursors / delimp_proteins counts (millions of rows) use the
        # planner's estimates (pg_class.reltuples / pg_stats.n_distinct) so a
        # page load is instant and never trips the 30s statement timeout — the
        # bug that left every card blank. Each value degrades to None ("—")
        # independently; the dashboard never 503s because one count is slow.
        searches = _exact_or_none(
            "SELECT COUNT(*) FROM delimp_searches", "delimp_searches"
        )
        raw_files = _exact_or_none("SELECT COUNT(*) FROM raw_files", "raw_files")
        # Count by organism NAME, not taxon_id — many species (e.g. Oncorhynchus, Aspergillus)
        # have a name but no taxon mapping, so counting taxon_id under-reports (showed "3").
        # Species, not spellings: grouped by taxon like the species chart, and only runs a search
        # references. Counting names gave 141 for 136 taxa.
        organisms = _exact_or_none(
            _N_SPECIES_SQL,
            "delimp_sample_metadata",
        )
        acquisitions = _exact_or_none(
            "SELECT COUNT(DISTINCT raw_basename) FROM raw_files "
            "WHERE raw_basename IS NOT NULL AND raw_basename <> ''", "raw_files")
        # Runs whose organism isn't identified yet (NULL/empty/sentinel) — shown as a caption
        # under the species chart, not as a bogus "Unknown" species slice. Only count runs an
        # actual search references (mirror species_distribution's orphan exclusion).
        unidentified_runs = _exact_or_none(
            f"SELECT {_N_RUNS_SQL} FROM delimp_sample_metadata m "
            f"JOIN raw_files rf ON rf.raw_path = m.raw_path WHERE {_UNIDENTIFIED_ORG_PRED} "
            "AND EXISTS (SELECT 1 FROM search_raw_files srf WHERE srf.raw_path = m.raw_path)",
            "delimp_sample_metadata",
        )
        # EXACT counts come from the precomputed delimp_mv_corpus_stats view. The planner's
        # estimates are unreliable here — n_distinct is ~8x low for high-cardinality columns
        # (peptides, protein groups) and reltuples runs ~6% low for raw row counts. A
        # COUNT(DISTINCT)/COUNT(*) is too slow to run live on PG Farm, so we read this 1-row
        # view. Per-field fallback to the planner estimate if the view isn't built yet.
        s: dict[str, Any] = {}
        try:
            srow = query("SELECT distinct_peptides, distinct_protein_groups, total_precursors, "
                         "total_proteins, im_bearing_precursors FROM delimp_mv_corpus_stats LIMIT 1",
                         tables=["delimp_mv_corpus_stats"])
            if srow:
                s = srow[0]
        except Exception:  # noqa: BLE001 - view not built yet -> estimate below
            pass

        def _exact(key, fallback):
            v = s.get(key)
            return v if v is not None else fallback()

        return {
            "searches": searches,
            "raw_files": raw_files,
            "acquisitions": acquisitions,
            "organisms": organisms,
            "unidentified_runs": unidentified_runs,
            "proteins": _exact("total_proteins", lambda: estimate_rows("delimp_proteins")),
            "precursors": _exact("total_precursors", lambda: estimate_rows("delimp_precursors")),
            "distinct_peptides": _exact("distinct_peptides",
                lambda: estimate_distinct("delimp_precursors", "stripped_seq")),
            "distinct_protein_groups": _exact("distinct_protein_groups",
                lambda: estimate_distinct("delimp_proteins", "protein_group")),
            "im_bearing_precursors": _exact("im_bearing_precursors",
                lambda: estimate_non_null("delimp_precursors", "im")),
            "estimated": not bool(s),  # exact when served from the view
        }

    return CACHE.get_or_set("overview_counts", _producer)


def species_distribution(limit: int = 15) -> list[dict[str, Any]]:
    def _producer() -> list[dict[str, Any]]:
        # Only count raw files that an actual search references — excludes ORPHAN
        # sample_metadata rows left behind when searches are deleted (raw_files /
        # sample_metadata are keyed by raw_path, not search_id, so they don't cascade).
        # Those orphans were inflating the "Unknown" slice.
        # IDENTIFIED species only — unidentified runs (organism_name NULL/empty) are NOT a
        # species, so they don't belong as a doughnut slice. Their count is surfaced
        # separately via overview_counts()["unidentified_runs"] and shown as an honest
        # caption ("N runs pending species ID"), never silently dropped.
        # group by NAME only (not name+taxid): the same species can carry both a resolved taxid and
        # NULL across runs, which split "Homo sapiens" into two rows. MAX(taxon_id) keeps the resolved
        # id; COUNT(*) sums runs across both. (This comment MUST stay in Python, NOT in the SQL — a
        # leading `--` makes the query not start with SELECT and db.query's read-only guard rejects it,
        # which is exactly what silently emptied the dashboard species doughnut.)
        rows = query(
            f"""
            SELECT {_ORG_LABEL} AS organism,
                   MAX(organism_taxon_id) AS organism_taxon_id,
                   {_N_RUNS_SQL} AS n_runs
            FROM delimp_sample_metadata m
            JOIN raw_files rf ON rf.raw_path = m.raw_path
            WHERE EXISTS (SELECT 1 FROM search_raw_files srf WHERE srf.raw_path = m.raw_path)
              AND {_REAL_ORG_PRED}
            GROUP BY {_ORG_GROUP}
            ORDER BY n_runs DESC
            LIMIT {int(limit)}
            """,
            tables=["delimp_sample_metadata", "search_raw_files", "raw_files"],
        )
        return rows

    return CACHE.get_or_set(f"species_dist_{limit}", _producer)


# Common (English) names for organisms — used so the global search matches "dog"/"yeast"/"bat".
# Display-side equivalent lives in app.js COMMON_NAMES; keep them roughly in sync (this set only
# needs the searchable terms, not every species).
_COMMON_NAMES = {
    "Homo sapiens": "human", "Mus musculus": "house mouse", "Rattus norvegicus": "rat",
    "Canis lupus familiaris": "dog", "Bos taurus": "cattle cow", "Sus scrofa": "pig",
    "Ovis aries": "sheep", "Oryctolagus cuniculus": "rabbit", "Macaca mulatta": "rhesus macaque monkey",
    "Macaca fascicularis": "crab-eating macaque monkey", "Gallus gallus": "chicken",
    "Saccharomyces cerevisiae": "baker's yeast", "Escherichia coli": "e. coli",
    "Oncorhynchus kisutch": "coho salmon", "Oreochromis niloticus": "nile tilapia",
    "Thunnus albacares": "yellowfin tuna", "Thunnus thynnus": "bluefin tuna",
    "Aspergillus oryzae": "koji mold", "Komagataella phaffii": "pichia yeast",
    "Komagataella pastoris": "pichia yeast", "Hypocrea jecorina": "trichoderma fungus",
    "Trichechus manatus latirostris": "florida manatee sea cow",
    "Octopus vulgaris": "common octopus", "Hypsibius dujardini": "tardigrade water bear",
    "Meloidogyne javanica": "root-knot nematode worm", "Toxoplasma gondii": "toxoplasma parasite",
    "Cannabis sativa": "cannabis hemp", "Cicer arietinum": "chickpea", "Gossypium hirsutum": "cotton",
    "Helianthus annuus": "sunflower", "Solanum tuberosum": "potato", "Pisum sativum": "pea",
    "Nicotiana tabacum": "tobacco", "Lupinus angustifolius": "lupin", "Digitaria exilis": "fonio millet",
    "Vigna radiata": "mung bean", "Cucurbita maxima": "squash pumpkin", "Cucurbita moschata": "squash",
    "Desmodus rotundus": "common vampire bat", "Diphylla ecaudata": "hairy-legged vampire bat",
    "Artibeus jamaicensis": "jamaican fruit bat", "Tadarida brasiliensis": "mexican free-tailed bat",
    "Pteronotus mesoamericanus": "mesoamerican mustached bat", "Eptesicus furinalis": "argentine brown bat",
    "Molossus nigricans": "black mastiff bat", "Haemorhous mexicanus": "house finch",
    "Zonotrichia querula": "harris's sparrow", "Junco hyemalis": "dark-eyed junco",
}


def search_species(q: str, limit: int = 60) -> dict[str, Any]:
    """Search identified species by scientific OR common name (e.g. 'dog' -> Canis lupus
    familiaris). Returns each match with run count + protein-group count, clickable through to
    its species detail page. Sentinel/unidentified rows never match (uses _REAL_ORG_PRED)."""
    q2 = (q or "").strip()
    if len(q2) < 2:
        return {"rows": [], "total": 0}
    lim = min(int(limit or 60), MAX_PAGE)
    ql = q2.lower()
    common_hits = [sci for sci, cn in _COMMON_NAMES.items() if ql in cn.lower()]
    params: list[Any] = [f"%{q2}%"]
    extra = ""
    if common_hits:
        extra = " OR organism_name = ANY(%s)"
        params.append(common_hits)
    # GROUP BY NAME only: organism_taxon_id is ~70.7% populated, so grouping on it too listed the
    # same species twice (once with a taxon, once with NULL). MAX(taxon_id) keeps the resolved id.
    # This comment MUST stay in Python, NOT in the SQL string: the literal % in "70.7%" collides
    # with psycopg2's %s parameter parsing (this query binds ILIKE %s and LIMIT %s), raising
    # ValueError: unsupported format character before the statement ever reaches Postgres. That is
    # exactly what 500'd every species search site-wide, including ones matching nothing.
    rows = query(
        f"""
        SELECT {_ORG_LABEL} AS organism, MAX(organism_taxon_id) AS organism_taxon_id,
               {_N_RUNS_SQL} AS n_runs
        FROM delimp_sample_metadata m
        JOIN raw_files rf ON rf.raw_path = m.raw_path
        WHERE EXISTS (SELECT 1 FROM search_raw_files srf WHERE srf.raw_path = m.raw_path)
          AND {_REAL_ORG_PRED}
          AND (organism_name ILIKE %s{extra})
        GROUP BY {_ORG_GROUP}
        ORDER BY n_runs DESC
        LIMIT %s
        """,
        (*params, lim + 1),
        tables=["delimp_sample_metadata", "search_raw_files", "raw_files"],
    )
    truncated = len(rows) > lim      # one extra row asked for, so "60" is never shown as a total
    rows = rows[:lim]
    # attach protein-group counts from the indexed matview
    if rows:
        names = [r["organism"] for r in rows]
        try:
            prot = query(
                f"""SELECT organism_name AS organism, COUNT(DISTINCT protein_group) AS n_protein_groups
                    FROM delimp_mv_species_proteins WHERE organism_name = ANY(%s)
                    GROUP BY organism_name""",
                (names,), tables=["delimp_mv_species_proteins"])
            pmap = {r["organism"]: int(r["n_protein_groups"] or 0) for r in prot}
        except Exception:  # noqa: BLE001
            pmap = {}
        for r in rows:
            r["n_protein_groups"] = pmap.get(r["organism"])
            r["common_name"] = _COMMON_NAMES.get(r["organism"])
            r["taxon_group"] = _taxon_group(r["organism"])
    return {"rows": rows, "total": len(rows), "truncated": truncated}


# Functional buckets by gene symbol (heuristic, first match wins). Lets the species page show a
# "blood proteins / liver proteins / muscle ..." breakdown without external tissue annotation.
_FUNC_CLASSES = [
    ("Blood / plasma", {"ALB", "TF", "HP", "PLG", "F2", "C3", "C4A", "C4B", "TTR", "AHSG", "ORM1",
                        "SERPINA1", "SERPINC1", "APOA1", "APOA2", "APOB", "APOE", "FGA", "FGB", "FGG"},
        ("HBA", "HBB", "HBD")),
    ("Liver / detox", set(), ("CYP", "ALDH", "ADH", "UGT", "GST")),
    ("Muscle", {"TTN", "DES", "CKM", "ACTA1", "ACTA2"}, ("MYH", "MYL", "TNN", "ACTN", "MYBPC")),
    ("Immune / antibody", {"LYZ", "JCHAIN", "C1QA", "C1QB"}, ("IGH", "IGK", "IGL", "HLA", "CD")),
    ("Structural / cytoskeleton", {"VIM", "ACTB", "ACTG1"}, ("KRT", "TUB", "FLN", "SPTB", "COL")),
    ("Energy / mitochondria", set(), ("ATP5", "NDUF", "COX", "SDH", "UQCR", "MT-")),
    ("Core metabolism", {"GAPDH", "PKM", "ENO1", "ENO2", "ALDOA", "LDHA", "LDHB", "PGK1", "TPI1", "PGAM1"}, ()),
    ("Histone / nuclear", set(), ("HIST", "H1", "H2A", "H2B", "H3", "H4")),
    ("Ribosome / translation", set(), ("RPL", "RPS", "EEF", "EIF", "MRPL", "MRPS")),
    ("Chaperone / stress", set(), ("HSP", "DNAJ", "CCT")),
]
# Genes with genuinely fun protein names — shown as the "coolest-named protein" when present.
_FUN_PROTEINS = {
    "SHH": ("Sonic Hedgehog", "yes — named after the SEGA video-game character"),
    "DHH": ("Desert Hedgehog", "of the whimsically-named Hedgehog signaling family"),
    "IHH": ("Indian Hedgehog", "another of the Hedgehog family"),
    "EGFLAM": ("Pikachurin", "named after Pikachu — it helps the eye track fast motion"),
    "LFNG": ("Lunatic Fringe", "a glycosyltransferase with a delightfully unhinged name"),
    "MFNG": ("Manic Fringe", "sibling of Lunatic Fringe"),
    "RFNG": ("Radical Fringe", "the third of the 'Fringe' family"),
    "ZBTB7A": ("Pokemon (POK factor)", "originally nicknamed 'Pokemon' until Nintendo objected"),
    "NKX2-5": ("Tinman", "its fly homolog is 'tinman' — no heart without it"),
    "DNAH1": ("Dynein heavy chain", "a molecular motor that literally walks along tracks"),
    "TTN": ("Titin", "the largest known protein — its full chemical name is ~189,819 letters long"),
}


# Flat O(1) lookups built once from _FUNC_CLASSES (the per-gene class loop was the proteins-showcase
# hot spot — ~200k DISTINCT genes × ~40 startswith each). First class in the list wins (setdefault).
_EXACT_LABEL: dict[str, str] = {}
_PREFIX_LABEL: dict[str, str] = {}
for _lbl, _exact, _prefixes in _FUNC_CLASSES:
    for _g in _exact:
        _EXACT_LABEL.setdefault(_g, _lbl)
    for _p in _prefixes:
        _PREFIX_LABEL.setdefault(_p, _lbl)
_PREFIX_LENS = sorted({len(p) for p in _PREFIX_LABEL}, reverse=True)  # try longest (most specific) first
# SQL fragments to pre-filter to class-relevant genes (so function_breakdown fetches thousands, not 200k)
_CLASS_EXACT = sorted(_EXACT_LABEL)
_CLASS_PREFIX_RE = "^(" + "|".join(sorted(_PREFIX_LABEL, key=len, reverse=True)) + ")"


def _classify_gene(gene: str) -> str:
    g = (gene or "").split(";")[0].strip().upper()
    if not g:
        return "Other"
    lab = _EXACT_LABEL.get(g)
    if lab:
        return lab
    for L in _PREFIX_LENS:
        lab = _PREFIX_LABEL.get(g[:L])
        if lab:
            return lab
    return "Other"


def species_detail(name: str) -> dict[str, Any]:
    """Protein 'cool stats' for one organism for the species detail page: counts, most/least
    abundant (by mean protein intensity), most-detected, a function breakdown (blood/liver/...),
    and a whimsically-named protein if present. Cached (per-species snapshot)."""
    def _p():
        # Read the PRECOMPUTED per-species protein matview (refreshed offline by
        # refresh_leaderboards). A live GROUP BY over delimp_proteins for a big species could
        # exceed the 30s live timeout -> exception -> a cached empty result -> a 30-min 404.
        names = _org_names(name)
        try:
            # Re-aggregated over every spelling of the species. Runs of different spellings are
            # different runs, so n_runs adds; n_searches is the largest single spelling's.
            rows = query(
                """SELECT protein_group, MAX(gene) AS gene, SUM(n_runs) AS n_runs,
                          MAX(n_searches) AS n_searches, SUM(sum_prec) AS sum_prec,
                          MAX(max_pep) AS max_pep, AVG(mean_int) AS mean_int, bool_or(contam) AS contam
                   FROM delimp_mv_species_proteins WHERE organism_name = ANY(%s)
                   GROUP BY protein_group
                   ORDER BY SUM(sum_prec) DESC NULLS LAST LIMIT 25000""",
                (names,), tables=["delimp_mv_species_proteins"])
        except Exception:  # noqa: BLE001
            rows = []
        # FALLBACK: a species ingested AFTER the matview's last refresh is on the dashboard but
        # not yet in the matview -> would 404. Compute it live (capped + bounded timeout). New
        # species are small, so this is fast; the matview still serves the big ones. This also
        # means we never cache an empty result for a real species (no 30-min cache-poisoning).
        if not rows:
            try:
                rows = query(
                    """SELECT p.protein_group, MAX(p.gene) AS gene,
                              COUNT(DISTINCT p.raw_path) AS n_runs, COUNT(DISTINCT p.search_id) AS n_searches,
                              SUM(p.n_precursors) AS sum_prec, MAX(p.n_unique_peptides) AS max_pep,
                              AVG(NULLIF(p.intensity,0)) AS mean_int, bool_or(p.is_contaminant) AS contam
                       FROM delimp_proteins p JOIN delimp_sample_metadata m ON m.raw_path = p.raw_path
                       WHERE m.organism_name = ANY(%s) AND p.protein_group IS NOT NULL AND p.protein_group <> ''
                       GROUP BY p.protein_group
                       ORDER BY SUM(p.n_precursors) DESC NULLS LAST LIMIT 25000""",
                    (names,), tables=["delimp_proteins", "delimp_sample_metadata"], timeout_ms=20000)
            except Exception:  # noqa: BLE001
                rows = []
        if not rows:
            return {"organism": name, "n_proteins": 0}
        # Runs and searches of the SPECIES, counted directly. These used to be the maxima over
        # protein groups (the run count of the single most-seen group): 17,513 for human on the
        # same day the dashboard said 20,747 and the true figure was 8,629 acquisitions.
        try:
            cnt = query(
                f"""SELECT {_N_RUNS_SQL} AS n_runs, COUNT(DISTINCT srf.search_id) AS n_searches
                      FROM delimp_sample_metadata m
                      JOIN raw_files rf ON rf.raw_path = m.raw_path
                      JOIN search_raw_files srf ON srf.raw_path = m.raw_path
                     WHERE m.organism_name = ANY(%s)""",
                (names,), tables=["delimp_sample_metadata", "raw_files", "search_raw_files"],
                fetch="one", timeout_ms=15000) or {}
        except Exception:  # noqa: BLE001
            cnt = {}
        n_runs = cnt.get("n_runs")          # None renders as a dash, never as a made-up number
        n_searches = cnt.get("n_searches")
        # function breakdown (exclude contaminants from the biology buckets)
        buckets: dict[str, int] = {}
        for r in rows:
            if r.get("contam"):
                continue
            buckets[_classify_gene(r.get("gene"))] = buckets.get(_classify_gene(r.get("gene")), 0) + 1
        func = sorted(({"label": k, "n": v} for k, v in buckets.items() if k != "Other"),
                      key=lambda x: -x["n"])
        # most-detected (breadth) and most/least abundant (by mean intensity, real proteins only)
        real = [r for r in rows if not r.get("contam")]
        top_seen = sorted(real, key=lambda r: (-(r["n_runs"] or 0), -(r["sum_prec"] or 0)))[:10]
        with_int = [r for r in real if r.get("mean_int")]
        most_ab = max(with_int, key=lambda r: r["mean_int"], default=None)
        least_ab = min((r for r in with_int if (r["n_runs"] or 0) >= 2), key=lambda r: r["mean_int"], default=None)
        # whimsical protein, else longest gene symbol as a light "longest name" pick
        cool = None
        genes = {(r.get("gene") or "").split(";")[0].upper(): r for r in real}
        for g, (nm, why) in _FUN_PROTEINS.items():
            if g in genes:
                cool = {"gene": g, "name": nm, "why": why, "protein_group": genes[g]["protein_group"]}
                break
        if not cool:
            lg = max((r for r in real if r.get("gene")), key=lambda r: len(r["gene"].split(";")[0]), default=None)
            if lg:
                cool = {"gene": lg["gene"].split(";")[0], "name": None,
                        "why": "longest gene symbol we identified here", "protein_group": lg["protein_group"]}

        def _clean_gene(g):
            # junk gene strings ('NaN'/'nan'/''/'None') -> None so the UI shows "—", not "NaN"
            return None if (g is None or str(g).strip().lower() in ("nan", "none", "na", "null", "")) else g
        def _slim(r):
            return None if not r else {"protein_group": r["protein_group"], "gene": _clean_gene(r.get("gene")),
                                       "n_runs": r["n_runs"], "n_searches": r.get("n_searches"),
                                       "sum_prec": r["sum_prec"],
                                       "max_pep": r["max_pep"], "mean_int": r.get("mean_int")}
        # distinct CLEAN genes = honest proteome depth: dedup semicolon multi-gene + drop
        # accessions-as-genes (raw was impossibly high — human ~29k vs ~20k proteome). See _clean_gene_symbol.
        # n_genes and n_protein_groups are EXACT, computed uncapped in SQL. They must never come
        # from `rows`, which is capped at 25,000 for the cool-stats sample: for human that cap took
        # an arbitrary 25,000 of 73,820 groups and reported 8,301 genes = 41% of the proteome, while
        # the species showcase — same metric, no cap — said 97%. A LIMIT may bound a SAMPLE; it must
        # never bound a COUNT.
        exact = query(
            f"""SELECT {_N_GENES_SQL} AS n_genes,
                       COUNT(DISTINCT protein_group) AS n_protein_groups,
                       COUNT(DISTINCT protein_group) FILTER (WHERE contam) AS n_contaminants
                FROM delimp_mv_species_proteins WHERE organism_name = ANY(%s)""",
            (names,), tables=["delimp_mv_species_proteins"], fetch="one", timeout_ms=15000) or {}
        n_genes = int(exact.get("n_genes") or 0)
        if not n_genes:      # matview miss (species newer than the last refresh) -> sample fallback
            n_genes = len({cg for r in rows if (cg := _clean_gene_symbol(r.get("gene")))})
        # % of proteome identified — resolve this species' taxon, then clean_genes / NCBI protein-coding.
        try:
            tax = query("SELECT MAX(organism_taxon_id) FROM delimp_sample_metadata WHERE organism_name = ANY(%s)",
                        (names,), tables=["delimp_sample_metadata"], fetch="val")
        except Exception:  # noqa: BLE001
            tax = None
        pct_proteome = _species_coverage(name, n_genes, tax, names=names)
        # n_proteins stays the SAMPLE size (it drives the cool-stats), but n_protein_groups is the
        # exact corpus figure -- reporting the cap (a flat 25,000 for human) as a count was the same
        # bug as n_genes.
        return {"organism": name, "n_proteins": len(rows),
                "n_protein_groups": int(exact.get("n_protein_groups") or 0)
                                    or len({r["protein_group"] for r in rows}),
                "n_genes": n_genes, "pct_proteome": pct_proteome, "organism_taxon_id": tax,
                "n_runs": n_runs, "n_searches": n_searches,
                # exact when the matview answered; the sample count only as a fallback
                "n_contaminants": (int(exact["n_contaminants"]) if exact.get("n_contaminants") is not None
                                   else sum(1 for r in rows if r.get("contam"))),
                "n_sampled": len(rows), "spellings": names,
                "function_breakdown": func, "top_seen": [_slim(r) for r in top_seen],
                "most_abundant": _slim(most_ab), "least_abundant": _slim(least_ab), "coolest_protein": cool}
    return SLOW_CACHE.get_or_set(f"species_detail_{name}", _p)


# ---------------------------------------------------------------------------
# Peptide "trading card" fun facts — physico-chem computed from the sequence
# (monoisotopic residue masses; never fabricated) + live corpus breadth stats.
# ---------------------------------------------------------------------------
_AA_MONO = {
    "G": 57.02146, "A": 71.03711, "S": 87.03203, "P": 97.05276, "V": 99.06841,
    "T": 101.04768, "C": 103.00919, "L": 113.08406, "I": 113.08406, "N": 114.04293,
    "D": 115.02694, "Q": 128.05858, "K": 128.09496, "E": 129.04259, "M": 131.04049,
    "H": 137.05891, "F": 147.06841, "R": 156.10111, "Y": 163.06333, "W": 186.07931,
}
_WATER_MONO = 18.010565
_PROTON_MONO = 1.007276
_KD_HYDRO = {
    "A": 1.8, "R": -4.5, "N": -3.5, "D": -3.5, "C": 2.5, "Q": -3.5, "E": -3.5,
    "G": -0.4, "H": -3.2, "I": 4.5, "L": 3.8, "K": -3.9, "M": 1.9, "F": 2.8,
    "P": -1.6, "S": -0.8, "T": -0.7, "W": -0.9, "Y": -1.3, "V": 4.2,
}


def peptide_physchem(stripped_seq: str) -> dict[str, Any]:
    """Sequence-intrinsic physico-chemical fun facts computed (not fabricated) from standard
    monoisotopic residue masses + Kyte-Doolittle hydropathy. No DB access."""
    seq = (stripped_seq or "").strip().upper()
    aa = [c for c in seq if c in _AA_MONO]
    n = len(aa)
    if not n:
        return {"valid": False, "length": 0}
    mass = round(sum(_AA_MONO[c] for c in aa) + _WATER_MONO, 4)
    gravy = round(sum(_KD_HYDRO[c] for c in aa) / n, 3)
    last = seq[-1]
    return {"valid": True, "length": n, "monoisotopic_mass": mass,
            "mz_2plus": round((mass + 2 * _PROTON_MONO) / 2, 4),
            "mz_3plus": round((mass + 3 * _PROTON_MONO) / 3, 4),
            "gravy": gravy, "hydrophobic": gravy > 0,
            "counts": {r: seq.count(r) for r in ("C", "W", "H", "P", "M", "K", "R")},
            "tryptic": last in ("K", "R"), "c_terminus": last}


def peptide_fun_facts(stripped_seq: str) -> dict[str, Any]:
    """Peptide trading-card data: physico-chem (computed) + live corpus breadth (cross-species,
    observations/charges/engines, ion mobility & RT/iRT spread, most-intense observation)."""
    seq = (stripped_seq or "").strip().upper()
    physchem = peptide_physchem(seq)
    if not seq.isalpha():
        return {"stripped_seq": seq, "found": False, "physchem": physchem}
    breadth = query(
        """SELECT COUNT(*) AS n_obs, COUNT(DISTINCT search_id) AS n_searches,
                  COUNT(DISTINCT raw_path) AS n_runs,
                  array_agg(DISTINCT charge ORDER BY charge) FILTER (WHERE charge BETWEEN 1 AND 8) AS charges,
                  MAX(n_engines_confirming) AS max_engines,
                  MIN(im) FILTER (WHERE im > 0.3) AS im_min, MAX(im) FILTER (WHERE im > 0.3) AS im_max,
                  COUNT(*) FILTER (WHERE im > 0.3) AS n_im,
                  MIN(rt) AS rt_min, MAX(rt) AS rt_max, MIN(irt) AS irt_min, MAX(irt) AS irt_max,
                  -- Median + IQR, not min/max: a peptide's RT/iRT min-max is set by a handful of
                  -- outliers and reads as a huge "spread" even when the distribution is tight
                  -- (AAQEEYIKR: 6 of 2,516 precursors stretch iRT to -70..-21 around a -29.4 median
                  -- whose IQR is 0.8 units wide). percentile_cont ignores NULL inputs.
                  percentile_cont(0.25) WITHIN GROUP (ORDER BY irt) AS irt_p25,
                  percentile_cont(0.50) WITHIN GROUP (ORDER BY irt) AS irt_p50,
                  percentile_cont(0.75) WITHIN GROUP (ORDER BY irt) AS irt_p75,
                  percentile_cont(0.25) WITHIN GROUP (ORDER BY rt)  AS rt_p25,
                  percentile_cont(0.50) WITHIN GROUP (ORDER BY rt)  AS rt_p50,
                  percentile_cont(0.75) WITHIN GROUP (ORDER BY rt)  AS rt_p75,
                  COUNT(*) FILTER (WHERE irt IS NOT NULL) AS n_irt, MAX(intensity) AS max_intensity
           FROM delimp_precursors WHERE stripped_seq = %s""",
        (seq,), tables=["delimp_precursors"], fetch="one")
    if not breadth or not breadth.get("n_obs"):
        return {"stripped_seq": seq, "found": False, "physchem": physchem}
    # WHICH ENGINES actually reported this peptide. It has to be derived, not read: the breadth
    # query above reports MAX(n_engines_confirming), and that column is a stub -- it is 1 on every
    # row in the corpus, because nothing ever computed it. So the card said "1 engine" for
    # IPSHAVVAR, which 213 Spectronaut searches, 17 DIA-NN searches and 1 Radiant search all
    # report. delimp_precursors carries no engine at all; the engine is on delimp_searches, so the
    # only honest answer needs the join.
    engines = query(
        """SELECT s.search_engine AS engine, COUNT(*) AS n,
                  COUNT(DISTINCT p.search_id) AS n_searches
             FROM delimp_precursors p
             JOIN delimp_searches s ON s.id = p.search_id
            WHERE p.stripped_seq = %s
            GROUP BY 1 ORDER BY n DESC""",
        (seq,), tables=["delimp_precursors", "delimp_searches"], timeout_ms=12000) or []
    organisms = query(
        """SELECT COALESCE(NULLIF(sm.organism_name, ''), 'Unknown') AS organism,
                  COUNT(DISTINCT pr.raw_path) AS n_runs
           FROM delimp_precursors pr LEFT JOIN delimp_sample_metadata sm ON sm.raw_path = pr.raw_path
           WHERE pr.stripped_seq = %s GROUP BY 1 ORDER BY n_runs DESC LIMIT 40""",
        (seq,), tables=["delimp_precursors", "delimp_sample_metadata"])
    named = [o for o in organisms if o["organism"] != "Unknown"]
    top = query(
        """SELECT pr.intensity, pr.raw_path, pr.charge,
                  COALESCE(NULLIF(sm.organism_name, ''), 'Unknown') AS organism
           FROM delimp_precursors pr LEFT JOIN delimp_sample_metadata sm ON sm.raw_path = pr.raw_path
           WHERE pr.stripped_seq = %s AND pr.intensity IS NOT NULL ORDER BY pr.intensity DESC LIMIT 1""",
        (seq,), tables=["delimp_precursors", "delimp_sample_metadata"], fetch="one")
    bd = {k: breadth.get(k) for k in ("n_obs", "n_searches", "n_runs", "max_engines",
                                     "n_im", "im_min", "im_max", "rt_min", "rt_max", "n_irt",
                                     "irt_min", "irt_max", "irt_p25", "irt_p50", "irt_p75",
                                     "rt_p25", "rt_p50", "rt_p75", "max_intensity")}
    bd["charges"] = list(breadth.get("charges") or [])
    bd["n_engines"] = len(engines)
    bd["engine_names"] = [e["engine"] for e in engines]
    return {"stripped_seq": seq, "found": True, "physchem": physchem,
            "engines": engines,
            "breadth": bd,
            "n_organisms": len(named), "organisms": named[:24],
            "n_unknown_runs": sum(o["n_runs"] for o in organisms if o["organism"] == "Unknown"),
            "most_intense": ({"organism": top["organism"], "raw_path": top["raw_path"],
                              "charge": top["charge"], "intensity": top["intensity"]} if top else None)}


def platform_distribution() -> list[dict[str, Any]]:
    def _producer() -> list[dict[str, Any]]:
        return query(
            """
            SELECT COALESCE(platform, 'other') AS platform,
                   COALESCE(acquisition_method, 'unknown') AS acquisition_method,
                   COALESCE(instrument_model, 'unknown') AS instrument_model,
                   COUNT(*) AS n_runs
            FROM raw_files
            GROUP BY platform, acquisition_method, instrument_model
            ORDER BY n_runs DESC
            """,
            tables=["raw_files"],
        )

    return CACHE.get_or_set("platform_dist", _producer)


def engine_distribution() -> list[dict[str, Any]]:
    def _producer() -> list[dict[str, Any]]:
        return query(
            """
            SELECT search_engine, COUNT(*) AS n_searches,
                   COALESCE(SUM(n_precursors_total), 0) AS n_precursors
            FROM delimp_searches
            GROUP BY search_engine
            ORDER BY n_searches DESC
            """,
            tables=["delimp_searches"],
        )

    return CACHE.get_or_set("engine_dist", _producer)


def recent_searches(limit: int = 10) -> list[dict[str, Any]]:
    # NOT cached (or very short) so freshly-ingested searches appear fast.
    return query(
        """
        SELECT id, search_name, search_engine, search_engine_version,
               pipeline_id, status, sharing_status,
               n_raw_files, n_precursors_total, n_proteins_total,
               completed_at, submitted_at, ingested_at, delimp_version
        FROM delimp_searches
        ORDER BY COALESCE(ingested_at, submitted_at) DESC
        LIMIT %s
        """,
        (limit,),
        tables=["delimp_searches"],
    )


def im_rt_density_sample(search_id: str | None = None, sample_n: int = 6000) -> dict[str, Any]:
    """ONE point per distinct precursor for the RT/iRT × 1/K0 scatter (DISTINCT ON
    dedups — avoids the old clump-per-peptide artifact from a bare LIMIT). PREFERS
    iRT (cross-run-comparable) when that column exists AND is populated, else raw RT;
    returns {points, x_axis} so the axis auto-switches to true iRT once iRT is ingested.
    Cached snapshot. Falls back to [] on timeout."""
    where = "AND search_id = %s" if search_id else ""
    extra = (search_id,) if search_id else ()

    def _q(with_irt):
        # Global view (no search_id): read the precomputed sample matview (the live
        # DISTINCT ON over millions of rows times out on PG Farm). Per-search view stays
        # live (small). The mv carries rt+irt so the axis logic below still applies.
        # delimp_precursors.intensity_log2 has NO WRITER and is 100% NULL corpus-wide (audit
        # 2026-09-16), so every read of it straight off the table returned NULL and this scatter
        # shipped a dead intensity dimension to the browser. Derive it from `intensity`, which is
        # populated. The matview carries the same derived expression (refresh_leaderboards.py),
        # so it is still selected there BY NAME — hence two column lists, not one.
        _log2_int = "CASE WHEN intensity > 0 THEN ln(intensity) / ln(2) END AS intensity_log2"
        mv_cols = "rt, im, charge, precursor_mz, intensity_log2" + (", irt" if with_irt else "")
        raw_cols = f"rt, im, charge, precursor_mz, {_log2_int}" + (", irt" if with_irt else "")
        if not search_id:
            try:  # precomputed sample (best)
                return query(f"SELECT {mv_cols} FROM delimp_mv_im_scatter LIMIT %s",
                             (sample_n,), tables=["delimp_mv_im_scatter"])
            except Exception:  # noqa: BLE001 - mv not built -> fast random TABLESAMPLE (no full scan/sort)
                return query(
                    f"SELECT {raw_cols} FROM delimp_precursors TABLESAMPLE SYSTEM (2) "
                    f"WHERE im > 0.3 AND rt IS NOT NULL LIMIT %s",
                    (sample_n,), tables=["delimp_precursors"], timeout_ms=20000)
        sel = f"stripped_seq, charge, rt, im, precursor_mz, {_log2_int}" + (", irt" if with_irt else "")
        out = "rt, im, charge, precursor_mz, intensity_log2" + (", irt" if with_irt else "")
        return query(
            f"""SELECT {out} FROM (
                  SELECT DISTINCT ON (stripped_seq, charge) {sel}
                  FROM delimp_precursors
                  WHERE im > 0.3 AND rt IS NOT NULL {where}
                  ORDER BY stripped_seq, charge
                ) q LIMIT %s""",
            (*extra, sample_n), tables=["delimp_precursors"], timeout_ms=28000)

    def _producer():
        rows = None
        for with_irt in (True, False):     # try iRT-aware; fall back if the column doesn't exist yet
            try:
                rows = _q(with_irt)
                break
            except Exception:  # noqa: BLE001
                continue
        if not rows:
            return {"points": [], "x_axis": "Retention time (min)"}

        def _pt(r, x):
            return {"rt": x, "im": r["im"], "charge": r["charge"],
                    "precursor_mz": r.get("precursor_mz"), "intensity_log2": r.get("intensity_log2")}

        # NEVER mix scales on one axis. Use iRT only when it covers the MAJORITY of the
        # sample, and then plot ONLY iRT-bearing precursors. Otherwise plot raw RT for all.
        # (Mixing iRT minutes-scale clump + raw RT was the two-population artifact.)
        n_irt = sum(1 for r in rows if r.get("irt") is not None)
        if n_irt and n_irt >= 0.5 * len(rows):
            return {"points": [_pt(r, r["irt"]) for r in rows if r.get("irt") is not None],
                    "x_axis": "Indexed retention time (iRT)"}
        return {"points": [_pt(r, r["rt"]) for r in rows],
                "x_axis": "Retention time (min)"}

    if search_id:
        return _producer()
    return SLOW_CACHE.get_or_set(f"im_scatter_{sample_n}", _producer)


def charge_distribution() -> list[dict[str, Any]]:
    def _producer() -> list[dict[str, Any]]:
        # Estimate from pg_stats (instant) — an exact GROUP BY over the 2.7M-row
        # precursors table hits the statement timeout and blanked the dashboard.
        est = estimate_value_distribution("delimp_precursors", "charge")
        if est:
            out = []
            for r in est:
                try:
                    ch = int(float(r["value"]))
                except (TypeError, ValueError):
                    continue
                out.append({"charge": ch, "n": r["n"]})
            return sorted(out, key=lambda x: x["charge"])
        return []

    return CACHE.get_or_set("charge_dist", _producer)


# ---------------------------------------------------------------------------
# Search / browse
# ---------------------------------------------------------------------------
_AA = frozenset("ACDEFGHIKLMNPQRSTVWY")

# Below this length a pure-AA string is far more likely a motif ("KKK") than a peptide the user
# expects to exist, so it keeps the substring behaviour instead of the sequence lookup.
_SEQ_LOOKUP_MIN_LEN = 5

# 2**n spellings are enumerated, so cap n. 12 I/L sites -> 4096 array elements, still a cheap
# indexed = ANY() probe; longer peptides fall through to the substring path.
_IL_MAX_SITES = 12


def _il_variants(seq: str) -> list[str]:
    """Every I/L spelling of `seq`, `seq` itself included.

    Leucine and isoleucine are isobaric, so MS cannot tell them apart and the search engine writes
    whichever letter its FASTA happened to carry. delimp_precursors therefore stores exactly ONE
    spelling per peptide, and searching the other one finds nothing (e.g. AAQEEYLKR -> 0 rows, while
    the corpus holds 2,919 precursors of AAQEEYIKR). Returns [] when there are too many I/L sites
    to enumerate.
    """
    sites = [i for i, c in enumerate(seq) if c in "IL"]
    if len(sites) > _IL_MAX_SITES:
        return []
    out = []
    for combo in itertools.product("IL", repeat=len(sites)):
        chars = list(seq)
        for i, c in zip(sites, combo):
            chars[i] = c
        out.append("".join(chars))
    return out


# Columns aggregated by every peptide search path (indexed lookup + substring fallback).
_PEPTIDE_SEARCH_COLS = """
    stripped_seq,
    COUNT(*)                              AS n_precursors,
    COUNT(DISTINCT modified_seq_proforma) AS n_modforms,
    COUNT(DISTINCT charge)                AS n_charges,
    COUNT(DISTINCT raw_path)              AS n_runs,
    COUNT(DISTINCT search_id)             AS n_searches,
    MIN(q_value)                          AS best_q_value,
    bool_or(im IS NOT NULL)               AS has_im,
    -- Left as-is deliberately. This aggregate runs over a LIST of matched peptides, so joining
    -- delimp_searches here would join once per peptide in a result page rather than once for one
    -- peptide. The single-peptide paths (peptide_detail, peptide_fun_facts) derive it correctly and
    -- are what the peptide page actually shows; this only feeds a header badge that stays hidden
    -- while the column reads 1.
    MAX(n_engines_confirming)             AS max_engines
"""


def _search_peptides_exact(seqs: list[str], lim: int, off: int) -> dict[str, Any]:
    """Aggregate every precursor whose stripped_seq is one of `seqs` — an indexed `= ANY()` probe
    against idx_prec_stripped_charge, so it needs no statement-timeout bound."""
    rows = query(
        f"""
        SELECT {_PEPTIDE_SEARCH_COLS}
        FROM delimp_precursors
        WHERE stripped_seq = ANY(%s)
        GROUP BY stripped_seq
        ORDER BY n_precursors DESC
        LIMIT %s OFFSET %s
        """,
        (seqs, lim, off),
        tables=["delimp_precursors"],
    )
    total = query(
        "SELECT COUNT(DISTINCT stripped_seq) FROM delimp_precursors WHERE stripped_seq = ANY(%s)",
        (seqs,),
        tables=["delimp_precursors"],
        fetch="val",
    )
    return {"rows": rows, "total": total or 0, "limit": lim, "offset": off}


# --- substring peptide search over the distinct-peptide trigram relation -----------------------
# delimp_peptide_index(stripped_seq PK, seq_il = replace(stripped_seq,'I','L'), + the list-row
# aggregates) with a pg_trgm GIN on seq_il. pg_trgm only indexes patterns with >= 3 characters; shorter ones would
# be a scan of ~4M rows returning an unreadable (~400k-peptide) list, so they are refused up front.
_PEPTIDE_INDEX = "delimp_peptide_index"
_SUBSTR_MIN_LEN = 3
_peptide_index_state: dict[str, Any] = {"ok": False, "checked": 0.0}


def _peptide_index_available() -> bool:
    """True once delimp_peptide_index exists. Positive result is cached for the process lifetime;
    a negative one is re-probed at most every 60 s so the app picks the relation up after the owner
    builds it, without a restart."""
    import time as _t
    st = _peptide_index_state
    if st["ok"]:
        return True
    if _t.time() - st["checked"] < 60:
        return False
    st["checked"] = _t.time()
    try:
        st["ok"] = bool(query(
            "SELECT to_regclass(%s) IS NOT NULL", (f"public.{_PEPTIDE_INDEX}",),
            tables=[], fetch="val", timeout_ms=3000))
    except Exception:  # noqa: BLE001 -- probe failure == not available; legacy path still works
        st["ok"] = False
    return st["ok"]


def _like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_peptides_trgm(seq: str, lim: int, off: int) -> dict[str, Any]:
    if len(seq) < _SUBSTR_MIN_LEN:
        return {"rows": [], "total": 0, "limit": lim, "offset": off, "degraded": True,
                "hint": f"Enter at least {_SUBSTR_MIN_LEN} letters to search for a peptide motif "
                        "(a 1-2 letter fragment matches a large share of all peptides). To look up a "
                        "short peptide exactly, tick \"exact peptide match\"."}
    # I and L are isobaric and the corpus stores only one spelling, so match on the I->L normalised
    # column. The pattern is normalised the same way; LIKE wildcards in user input are escaped.
    pat = "%" + _like_escape(seq.replace("I", "L")) + "%"
    tmo = _PROTEIN_FALLBACK_TIMEOUT_MS
    try:
        total = query(f"SELECT COUNT(*) FROM {_PEPTIDE_INDEX} WHERE seq_il LIKE %s", (pat,),
                      tables=[_PEPTIDE_INDEX], fetch="val", timeout_ms=tmo) or 0
        if not total:
            return {"rows": [], "total": 0, "limit": lim, "offset": off}
        # The list columns are precomputed IN the index relation: joining back to delimp_precursors
        # to aggregate them was measured at >120 s for the 10 most-observed peptides (millions of
        # precursors each) and 16 s even for a cold 36-peptide NEEDS page. Never touch the big table.
        rows = query(
            f"""
            SELECT stripped_seq, n_precursors, n_modforms, n_charges, n_runs, n_searches,
                   best_q_value, has_im, 1 AS max_engines
            FROM {_PEPTIDE_INDEX}
            WHERE seq_il LIKE %s
            ORDER BY n_precursors DESC, stripped_seq
            LIMIT %s OFFSET %s
            """,
            (pat, lim, off), tables=[_PEPTIDE_INDEX], timeout_ms=tmo)
    except Exception:  # noqa: BLE001 -- bounded; never a bare 503
        return {"rows": [], "total": 0, "limit": lim, "offset": off, "degraded": True,
                "hint": "The peptide search timed out, so this is NOT a statement that no peptide "
                        "matches. Try a longer, more specific motif."}
    return {"rows": rows, "total": total, "limit": lim, "offset": off}


def search_peptides(
    seq: str, exact: bool = False, limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    lim, off = _page(limit, offset)
    seq = (seq or "").strip().upper()
    if not seq:
        return {"rows": [], "total": 0}

    # A pure amino-acid string of peptide length is a LOOKUP, not a motif search. Resolve it against
    # the btree on stripped_seq over every I/L spelling (~0.3s) instead of the unindexed ILIKE below,
    # which cannot finish inside any bound a web request can wait for. Falls through to the substring
    # path when nothing matches, so motif search still works. (bug-sql #1, I/L blindness)
    if not exact and len(seq) >= _SEQ_LOOKUP_MIN_LEN and set(seq) <= _AA:
        variants = _il_variants(seq)
        if variants:
            hit = _search_peptides_exact(variants, lim, off)
            if hit["rows"]:
                if not any(r["stripped_seq"] == seq for r in hit["rows"]):
                    hit["il_note"] = (
                        f"No peptide is spelled {seq}. I and L are isobaric — the corpus stores the "
                        "spelling from the search FASTA — so these I/L-equivalent peptides are shown."
                    )
                return hit

    if exact:
        return _search_peptides_exact([seq], lim, off)

    # Substring (motif) search. Preferred path: the small distinct-peptide relation
    # delimp_peptide_index (one row per peptide, I/L-normalised, pg_trgm GIN) -- ~ms. It exists only
    # once the owner has applied ingest/migrations/2026-11-16_peptide_trgm_index.sql, so probe for it.
    if _peptide_index_available():
        return _search_peptides_trgm(seq, lim, off)

    # LEGACY fallback (index relation not built yet): there is NO trigram index on stripped_seq, so a
    # substring `ILIKE '%seq%'` is a full scan of the 763M-row (559 GB) precursors table -- measured
    # >30 s even at the 30 s cap. Bound it with a SHORT statement timeout and degrade
    # gracefully (like search_proteins) instead of riding the 30s connection cap to a 503. (bug-sql #1)
    where = "stripped_seq ILIKE %s"
    param: Any = f"%{seq}%"
    tmo = _PROTEIN_FALLBACK_TIMEOUT_MS
    try:
        rows = query(
            f"""
            SELECT {_PEPTIDE_SEARCH_COLS}
            FROM delimp_precursors
            WHERE {where}
            GROUP BY stripped_seq
            ORDER BY n_precursors DESC
            LIMIT %s OFFSET %s
            """,
            (param, lim, off),
            tables=["delimp_precursors"],
            timeout_ms=tmo,
        )
        total = query(
            f"SELECT COUNT(DISTINCT stripped_seq) FROM delimp_precursors WHERE {where}",
            (param,),
            tables=["delimp_precursors"],
            fetch="val",
            timeout_ms=tmo,
        )
    except Exception:  # noqa: BLE001 — substring scan exceeded the short bound
        return {"rows": [], "total": 0, "limit": lim, "offset": off, "degraded": True,
                "hint": "Substring peptide search is unindexed and timed out, so this is NOT a "
                        "statement that the peptide is absent. Search a full sequence (which is "
                        "matched exactly, I/L-insensitively) or use a longer, more specific substring."}
    return {"rows": rows, "total": total or 0, "limit": lim, "offset": off}


# Columns selected/aggregated by the protein search (same shape for fast path + fallback).
_PROTEIN_SEARCH_COLS = """
    protein_group,
    MAX(gene)                  AS gene,
    COUNT(DISTINCT search_id)  AS n_searches,
    COUNT(DISTINCT raw_path)   AS n_runs,
    SUM(n_unique_peptides)     AS sum_unique_peptides,
    SUM(n_precursors)          AS sum_precursors,
    bool_or(is_contaminant)    AS any_contaminant
"""

# Tight timeout for the OPTIONAL substring fallback (a full ILIKE '%term%' is a 17M-row seq scan
# on PG Farm). Bounded so a miss degrades gracefully instead of riding the 30s connection cap to a
# 503 — mirrors the per-statement timeout_ms pattern used in protein_detail().
_PROTEIN_FALLBACK_TIMEOUT_MS = int(os.environ.get("DELIMP_PROTEIN_FALLBACK_TIMEOUT_MS", "4000"))


def _case_variants(term: str) -> list[str]:
    """Case spellings of `term` to probe the case-sensitive btree on gene with an indexed equality
    (idx_proteins_gene). Genes are conventionally UPPER (human) or Title (mouse, e.g. 'Apoe'); we
    also include the verbatim and lower forms. De-duplicated, order-stable."""
    cands = [term, term.upper(), term.lower(), term.capitalize(), term.title()]
    seen: set[str] = set()
    out: list[str] = []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


# Sentinel appended to a prefix to build a collation-safe upper bound for an indexed range scan.
# This is subtle on the DB's en_US.utf8 (UCA) collation, where two "obvious" choices are WRONG:
#   * byte-incrementing the last char ('P02649' -> 'P0264:') breaks when it crosses a collation
#     class: ':' sorts BEFORE '9', so [prefix, prefix++) is empty/inverted -> full accessions were
#     silently falling through to the slow substring scan.
#   * U+FFFF / U+10FFFF are UCA-IGNORABLE (zero weight), so 'A0A077'||U+FFFF collates ~equal to
#     'A0A077' and sorts BEFORE 'A0A077S9R2' -> real continuations were excluded.
# U+00FF ('ÿ') is a real Latin letter whose primary collation weight sorts AFTER all digits and basic
# Latin letters, so `col >= prefix AND col < prefix||U+00FF` reliably covers every ASCII continuation
# of the prefix AND is served by the default-collation btree (idx_proteins_group) as an index range
# scan. Verified with EXPLAIN + row counts against accession prefixes (A0A077, P02649, P0, ...).
_PREFIX_HI = "ÿ"


def _prefix_range(prefix: str) -> tuple[str, str] | None:
    """Turn a prefix into a half-open, collation-SAFE btree range [prefix, prefix||U+FFFF) so the
    DEFAULT-collation btree (idx_proteins_group, en_US.utf8) can serve it via an index range scan.
    A plain LIKE 'p%' / ILIKE can NOT use this btree (no text_pattern_ops opclass), and a naive
    char-increment upper bound breaks under locale collation — see _PREFIX_HI."""
    if not prefix:
        return None
    return prefix, prefix + _PREFIX_HI


def _protein_prefix_clauses(term: str) -> tuple[str, list[Any]]:
    """Build the OR'd indexed protein_group prefix-range clauses for the case variants of `term`.
    Each variant contributes a `(protein_group >= %s AND protein_group < %s)` that the btree serves;
    Postgres ORs them under a single BitmapOr. Returns (sql_fragment, params)."""
    clauses: list[str] = []
    params: list[Any] = []
    seen: set[tuple[str, str]] = set()
    for v in _case_variants(term):
        rng = _prefix_range(v)
        if rng and rng not in seen:
            seen.add(rng)
            clauses.append("(protein_group >= %s AND protein_group < %s)")
            params.extend(rng)
    return (" OR ".join(clauses), params)


def search_proteins(
    term: str, limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    """Find protein groups by accession (protein_group) prefix or by exact gene symbol.

    INDEX-FAST common case (no pg_trgm needed): the search resolves to an indexed equality on `gene`
    (idx_proteins_gene) plus an indexed prefix-range on `protein_group` (idx_proteins_group). Both are
    btree-served via a BitmapOr — never the 17M-row seq scan that ILIKE '%term%' forced (the 503 cause).

    Only if that returns nothing do we OPTIONALLY try a substring fallback, bounded by a SHORT
    statement_timeout; a timeout there degrades gracefully ({"degraded": true, ...}) rather than 503.

    Return shape stays backward-compatible: {rows, total, limit, offset}. Extra keys
    (matched: "fast"|"substring", degraded, hint) are additive."""
    lim, off = _page(limit, offset)
    term = (term or "").strip()
    if not term:
        return {"rows": [], "total": 0, "limit": lim, "offset": off}

    # ---- FAST PATH: indexed gene-equality OR protein_group prefix-range ----
    gene_vars = _case_variants(term)
    prefix_sql, prefix_params = _protein_prefix_clauses(term)
    where_parts = ["gene = ANY(%s)"]
    where_params: list[Any] = [gene_vars]
    if prefix_sql:
        where_parts.append(prefix_sql)
        where_params.extend(prefix_params)
    fast_where = " OR ".join(where_parts)

    rows = query(
        f"""
        SELECT {_PROTEIN_SEARCH_COLS}
        FROM delimp_proteins
        WHERE {fast_where}
        GROUP BY protein_group
        ORDER BY sum_precursors DESC NULLS LAST
        LIMIT %s OFFSET %s
        """,
        (*where_params, lim, off),
        tables=["delimp_proteins"],
    )
    if rows:
        total = query(
            f"SELECT COUNT(DISTINCT protein_group) FROM delimp_proteins WHERE {fast_where}",
            tuple(where_params),
            tables=["delimp_proteins"],
            fetch="val",
        )
        return {"rows": rows, "total": total or 0, "limit": lim, "offset": off,
                "matched": "fast"}

    # ---- OPTIONAL SUBSTRING FALLBACK (only when the fast path found nothing) ----
    # A real infix match (e.g. searching "POE" to hit "APOE") needs a substring scan that the
    # btrees can't serve. Guard it with a SHORT timeout and degrade gracefully — NEVER 503.
    # (The real fix is a pg_trgm GIN index; see deploy/optimize_protein_search.sql.)
    like = f"%{term}%"
    try:
        rows = query(
            f"""
            SELECT {_PROTEIN_SEARCH_COLS}
            FROM delimp_proteins
            WHERE protein_group ILIKE %s OR gene ILIKE %s
            GROUP BY protein_group
            ORDER BY sum_precursors DESC NULLS LAST
            LIMIT %s OFFSET %s
            """,
            (like, like, lim, off),
            tables=["delimp_proteins"],
            timeout_ms=_PROTEIN_FALLBACK_TIMEOUT_MS,
        )
    except Exception:  # noqa: BLE001 - substring scan timed out/stalled -> degrade, never 503
        return {"rows": [], "total": 0, "limit": lim, "offset": off,
                "matched": "substring", "degraded": True,
                "hint": "Substring search timed out on this large table. Try the exact gene symbol "
                        "(e.g. APOE) or the accession prefix (e.g. P02649). A pg_trgm index "
                        "(deploy/optimize_protein_search.sql) makes substring search fast."}
    if not rows:
        return {"rows": [], "total": 0, "limit": lim, "offset": off, "matched": "substring"}
    # We have substring rows; an exact COUNT(DISTINCT) is the same heavy scan, so bound it too and
    # fall back to the page length rather than 503 if it stalls.
    try:
        total = query(
            "SELECT COUNT(DISTINCT protein_group) FROM delimp_proteins "
            "WHERE protein_group ILIKE %s OR gene ILIKE %s",
            (like, like),
            tables=["delimp_proteins"],
            fetch="val",
            timeout_ms=_PROTEIN_FALLBACK_TIMEOUT_MS,
        )
    except Exception:  # noqa: BLE001 - count stalled; return rows-so-far with a lower-bound total
        return {"rows": rows, "total": off + len(rows), "limit": lim, "offset": off,
                "matched": "substring", "degraded": True,
                "hint": "Exact match count unavailable (large-table scan timed out); total is a "
                        "lower bound. Install the pg_trgm index for fast counts."}
    return {"rows": rows, "total": total or 0, "limit": lim, "offset": off,
            "matched": "substring"}


# ---------------------------------------------------------------------------
# Detail views
# ---------------------------------------------------------------------------
def protein_detail(protein_group: str) -> dict[str, Any]:
    pg = (protein_group or "").strip()
    # All queries here hit the LIVE delimp_proteins table, which is heavily written during
    # ingestion -> on the shared PG Farm cluster even a tiny indexed read can stall for tens of
    # seconds. Give each a tight timeout + retry so a transient I/O stall degrades gracefully
    # instead of 503-ing the whole protein page. summary is retried (the page needs it); the
    # rest degrade to [].
    summary = query(
        """
        SELECT protein_group,
               MAX(gene) AS gene,
               COUNT(DISTINCT search_id) AS n_searches,
               COUNT(DISTINCT raw_path)  AS n_runs,
               SUM(n_unique_peptides)    AS sum_unique_peptides,
               SUM(n_precursors)         AS sum_precursors,
               AVG(NULLIF(intensity, 0)) AS avg_intensity,
               MIN(pg_q_value)           AS best_pg_q,
               bool_or(is_contaminant)   AS any_contaminant
        FROM delimp_proteins
        WHERE protein_group = %s
        GROUP BY protein_group
        """,
        (pg,),
        tables=["delimp_proteins"],
        fetch="one",
        timeout_ms=8000,
    )
    try:
        per_search = query(
            """
            SELECT p.search_id, s.search_name, s.search_engine,
                   p.raw_path, p.gene, p.n_unique_peptides, p.n_precursors,
                   p.intensity, p.normalized_intensity, p.pg_q_value
            FROM delimp_proteins p
            JOIN delimp_searches s ON s.id = p.search_id
            WHERE p.protein_group = %s
            ORDER BY p.intensity DESC NULLS LAST
            LIMIT %s
            """,
            (pg, MAX_PAGE),
            tables=["delimp_proteins", "delimp_searches"],
            timeout_ms=8000,
        )
    except Exception:  # noqa: BLE001 - transient ingestion-load stall -> per-run table degrades
        per_search = []
    # NOTE: the observed-peptide list is intentionally NOT computed here. api_protein computes it
    # ONCE via protein_coverage_peptides() (bounded + timed) and maps it onto the canonical
    # sequence. Computing it here too was pure waste — for a protein seen in many big runs it ran
    # a second multi-second precursor scan whose result api_protein discarded, ~doubling page time
    # and causing 503s on large proteins (e.g. dog proteins across 300+ runs).
    return {"summary": summary, "per_search": per_search, "peptides": []}


# ---------------------------------------------------------------------------
# Protein "trading card" — fun + cool stats for one protein group (real corpus data).
# ---------------------------------------------------------------------------
_CONTAMINANT_FLAIR = (
    ("krt", "keratin", "Keratin — basically skin, hair, wool or a stray dust mote. It's the "
            "proteomic fingerprint of whoever (or whatever) touched the sample, not the biology you were after."),
    ("k1c", "keratin", "Keratin — skin/hair/wool contamination; the fingerprint of whoever handled the sample."),
    ("k2c", "keratin", "Keratin — skin/hair/wool contamination; the fingerprint of whoever handled the sample."),
    ("tryp", "trypsin", "Trypsin — the digestion enzyme itself, autolysing and showing up in its own "
              "results. The one protein every bottom-up experiment is guaranteed to find."),
    ("alb", "albumin", "Serum albumin — the most abundant protein in blood, and a notorious tag-along "
             "from serum, FBS in cell media, or a fingertip."),
    ("cas", "casein", "Casein — milk protein, a classic contaminant from blocking buffers or a nearby coffee."),
)


# Gene-SPECIFIC contaminant identities (checked before the generic needles). Keyed by exact gene
# symbol (cRAP-/Cont_ prefix stripped, first gene of a group). Says WHAT it is + where it comes from.
_CONTAM_GENE = {
    # --- specific non-keratin contaminants ---
    "ALB":  ("albumin", "Serum albumin (ALB) — the most abundant blood protein; a classic tag-along from serum, FBS in cell media, or a fingertip."),
    "TF":   ("transferrin", "Serotransferrin (TF) — an abundant blood/serum protein; usually a serum or FBS carry-over."),
    "PRSS1":("trypsin", "Trypsin (PRSS1) — the digestion enzyme itself, autolysing and showing up in its own results. Every bottom-up run finds it."),
    "PRSS2":("trypsin", "Trypsin (PRSS2) — the digestion enzyme autolysing into the results."),
    "TRY1": ("trypsin", "Trypsin — the digestion enzyme autolysing into its own results."),
    "LYZ":  ("lysozyme", "Lysozyme (LYZ) — from tears, saliva or egg white; an environmental/handling tag-along."),
    "DCD":  ("sweat", "Dermcidin (DCD) — a sweat protein; literally fingerprint contamination from handling."),
    "HRNR": ("skin", "Hornerin (HRNR) — a cornified-envelope skin protein; skin/handling contamination."),
    "FLG":  ("skin", "Filaggrin (FLG) — an epidermal skin protein; skin-flake/handling contamination."),
    "FLG2": ("skin", "Filaggrin-2 (FLG2) — epidermal skin protein; skin/handling contamination."),
    "SBSN": ("skin", "Suprabasin (SBSN) — a skin/epidermis protein; handling contamination."),
    "JCHAIN":("antibody", "Ig J-chain (JCHAIN) — immunoglobulin; blood/serum or antibody-reagent carry-over."),
    "CSN1S1":("milk", "Casein αS1 (CSN1S1) — milk protein; from blocking buffers, BSA prep, or a nearby coffee."),
    "CSN2": ("milk", "Casein β (CSN2) — milk protein; from blocking buffer or BSA contamination."),
    "CSN3": ("milk", "Casein κ (CSN3) — milk protein; blocking-buffer/BSA contamination."),
}
# Keratin tissue by gene number — type-I hair (KRT31–40) & type-II hair (KRT71–86) + KRTAP = HAIR;
# the suprabasal/cornified epidermal keratins = SKIN flakes; cornea/mucosa; internal/simple epithelia.
_KERATIN_SKIN = {1, 2, 5, 6, 9, 10, 14, 15, 16, 17}     # epidermis (6/16/17 also nail)
_KERATIN_CORNEA = {3, 4, 12, 13}                         # cornea / mucosa
_KERATIN_SIMPLE = {7, 8, 18, 19, 20}                     # internal simple epithelia (may be real)


def _keratin_flair(gene_u: str) -> dict[str, str] | None:
    """Specific keratin identity from the gene symbol: hair vs skin vs cornea vs internal."""
    import re as _re_k
    if gene_u.startswith("KRTAP"):
        return {"kind": "hair keratin", "note": f"Hair keratin-associated protein ({gene_u}) — from hair; classic handling contamination."}
    m = _re_k.match(r"KRT(\d+)", gene_u)
    if not m:
        return None
    n = int(m.group(1))
    if 31 <= n <= 40 or 71 <= n <= 86:
        return {"kind": "hair keratin", "note": f"Hair keratin ({gene_u}) — a hard keratin of the hair shaft/follicle; a stray hair in the sample."}
    if n in _KERATIN_SKIN:
        nail = " (also nail)" if n in (6, 16, 17) else ""
        return {"kind": "skin keratin", "note": f"Skin keratin ({gene_u}){nail} — an epidermal keratin from skin flakes/dander; the fingerprint of whoever handled the sample."}
    if n in _KERATIN_CORNEA:
        return {"kind": "keratin (mucosa)", "note": f"Cornea/mucosa keratin ({gene_u}) — an epithelial keratin; usually handling/contact contamination."}
    if n in _KERATIN_SIMPLE:
        return {"kind": "keratin (epithelial)", "note": f"Simple-epithelium keratin ({gene_u}) — internal epithelial keratin; often a true ID, but listed in contaminant libraries."}
    return {"kind": "keratin", "note": f"Keratin ({gene_u}) — skin/hair contamination; the fingerprint of whoever handled the sample."}


def _contaminant_flair(protein_group: str, gene) -> dict[str, str]:
    """Map a known-contaminant identity to a SPECIFIC, plain-language note (one definition; UI renders it)."""
    g = (gene or "").split(";")[0].strip()
    g = re.sub(r"^(crap[-_]?|cont[_-])", "", g, flags=re.I).strip()
    gu = g.upper()
    if gu.startswith("KRT"):
        k = _keratin_flair(gu)
        if k:
            return k
    if gu in _CONTAM_GENE:
        kind, note = _CONTAM_GENE[gu]
        return {"kind": kind, "note": note}
    # fall back to substring needles, then generic
    hay = f"{(protein_group or '').lower()} {(gene or '').lower()}"
    for needle, label, note in _CONTAMINANT_FLAIR:
        if needle in hay:
            return {"kind": label, "note": note}
    return {"kind": "contaminant",
            "note": "Flagged as a common contaminant (cRAP / contaminant library) — usually a reagent or "
                    "environmental tag-along rather than your sample's biology."}


# Placeholder/custom-FASTA accessions: when a recombinant/engineered construct is searched it gets
# a made-up accession (P0000, P99999) + a throwaway gene ('whoKnows'), since it has no public entry.
# Detect these so the protein page shows a "custom construct" note instead of a dead UniProt link.
_PLACEHOLDER_GENES = {"whoknows", "who_knows", "test", "testing", "unknown", "custom", "construct",
                      "target", "recombinant", "placeholder", "mock", "dummy", "tbd", "xxx",
                      "na", "none", "fusion", "myprotein", "protein1", "seq1"}


def is_custom_accession(protein_group: str, gene=None) -> bool:
    """True if the leading accession looks like a custom-FASTA placeholder (no public DB entry)."""
    a = (protein_group or "").split(";")[0].strip()
    a = re.sub(r"^(crap|cont)[-_]?", "", a, flags=re.I)
    g = (gene or "").split(";")[0].strip().lower()
    if g in _PLACEHOLDER_GENES:
        return True
    if not a:
        return False
    # obviously-fake: a run of zeros/nines, or too short to be a real UniProt/RefSeq/GenBank accession
    if re.search(r"0{3,}", a) or re.search(r"9{4,}", a):
        return True
    if len(a) < 6 and re.match(r"^[A-Za-z]+\d+$", a):
        return True
    return False


def _looks_contaminant(protein_group: str) -> bool:
    pgl = (protein_group or "").lower()
    return pgl.startswith("crap") or pgl.startswith("cont_") or pgl.startswith("cont-")


def protein_card_stats(protein_group: str) -> dict[str, Any]:
    """Cool, real stats for the protein trading card: cross-species conservation, abundance percentile
    (sampled) vs the corpus, peak run/organism, detection breadth, best confidence, contaminant flair.
    Each sub-block degrades to None/[] independently. Cached briefly."""
    pg = (protein_group or "").strip()
    if not pg:
        return {}

    def _p() -> dict[str, Any]:
        out: dict[str, Any] = {"protein_group": pg}
        try:
            agg = query(
                """SELECT MAX(gene) AS gene, COUNT(DISTINCT search_id) AS n_searches,
                          COUNT(DISTINCT raw_path) AS n_runs, MAX(n_unique_peptides) AS max_unique_peptides,
                          SUM(n_precursors) AS sum_precursors, MIN(pg_q_value) AS best_pg_q,
                          AVG(NULLIF(intensity, 0)) AS mean_intensity, MAX(intensity) AS max_intensity,
                          bool_or(is_contaminant) AS any_contaminant
                   FROM delimp_proteins WHERE protein_group = %s GROUP BY protein_group""",
                (pg,), tables=["delimp_proteins"], fetch="one")
        except Exception:  # noqa: BLE001
            agg = None
        if not agg:
            return out
        out.update({k: agg.get(k) for k in ("gene", "n_searches", "n_runs", "max_unique_peptides",
                    "sum_precursors", "best_pg_q", "mean_intensity", "any_contaminant")})
        try:
            species = query(
                # GROUP BY the NAME only, and take MAX(taxon) for display.
                #
                # Grouping by (organism_name, organism_taxon_id) split ONE species into TWO whenever
                # some runs carry a taxon id and others do not: P61278 reported
                # "2 species", both 'Homo sapiens' — 150 runs at taxon 9606 and 14 at NULL.
                # organism_taxon_id is only 58.7% populated (11,670 of 19,874 raws), and five
                # species appear both with and without it (Homo sapiens, Mus musculus, Sus scrofa,
                # Rattus norvegicus, Canis lupus familiaris — 2,378 raws), so this inflated the
                # organism count on ~369k protein groups. The name is the identity here; the taxon is
                # an annotation that happens to be missing.
                # Since then the taxon is 96.8% populated, so species are grouped the way the
                # species chart groups them (taxon, else name), spellings of one species merge,
                # and names that are not a species ("Unknown", "translate_table: standard") drop.
                # Runs are acquisitions (file names), not path rows.
                f"""SELECT {_ORG_LABEL} AS organism, MAX(m.organism_taxon_id) AS taxon_id,
                          {_N_RUNS_SQL} AS n_runs
                   FROM delimp_proteins p JOIN delimp_sample_metadata m ON m.raw_path = p.raw_path
                   JOIN raw_files rf ON rf.raw_path = p.raw_path
                   WHERE p.protein_group = %s AND {_REAL_ORG_PRED}
                   GROUP BY {_ORG_GROUP} ORDER BY n_runs DESC LIMIT 61""",
                (pg,), tables=["delimp_proteins", "delimp_sample_metadata", "raw_files"]) or []
        except Exception:  # noqa: BLE001
            species = []
            out["species_unavailable"] = True     # a timeout is not "no species annotated"
        # 61 rows asked for so a full list is known to be cut: the card then says "60 or more".
        out["species_capped"] = len(species) > 60
        species = species[:60]
        out["species"] = species
        out["n_organisms"] = len(species)
        try:
            top_run = query(
                """SELECT p.raw_path, p.intensity, p.search_id, s.search_name, m.organism_name
                   FROM delimp_proteins p JOIN delimp_searches s ON s.id = p.search_id
                   LEFT JOIN delimp_sample_metadata m ON m.raw_path = p.raw_path
                   WHERE p.protein_group = %s AND p.intensity IS NOT NULL AND p.intensity <> 'NaN'
                   ORDER BY p.intensity DESC LIMIT 1""",
                (pg,), tables=["delimp_proteins", "delimp_searches", "delimp_sample_metadata"], fetch="one")
        except Exception:  # noqa: BLE001
            top_run = None
        out["top_run"] = top_run
        # No abundance percentile. It compared this protein's mean intensity, pooled over engines
        # whose scales differ about 100-fold, with single measurements from a page sample.
        if agg.get("any_contaminant") or _looks_contaminant(pg):
            out["contaminant"] = _contaminant_flair(pg, agg.get("gene"))
        return out

    return CACHE.get_or_set(f"prot_card_{pg}", _p)


# ---------------------------------------------------------------------------
# Proteins Showcase — a delightful, fact-filled tour (conservation / whimsy /
# function / contaminants / superlatives). One aggregate over the fast indexed
# delimp_mv_species_proteins matview, bucketed in Python, cached (SLOW_CACHE) —
# never a live GROUP BY over delimp_proteins. Reuses _FUN_PROTEINS / _classify_gene
# / _CONTAMINANT_FLAIR (one definition each).
# ---------------------------------------------------------------------------
import re as _re_showcase

_SHOWCASE_CONTAM_PREFIX = _re_showcase.compile(r"^(crap|cont[_-])", _re_showcase.I)


@lru_cache(maxsize=200_000)
def _showcase_first_gene(gene) -> str:
    return (gene or "").split(";")[0].strip()


@lru_cache(maxsize=200_000)
def _showcase_clean_gene(gene):
    g = _re_showcase.sub(r"^(crap-|cont[_-])", "", _showcase_first_gene(gene), flags=_re_showcase.I).strip()
    return None if g.lower() in ("", "nan") else g


@lru_cache(maxsize=500_000)  # protein_group is unique per row, but the regex match is the cost
def _showcase_is_contaminant(protein_group, contam) -> bool:
    return bool(contam) or bool(_SHOWCASE_CONTAM_PREFIX.match(protein_group or ""))


def proteins_showcase() -> dict[str, Any]:
    """Fun, data-grounded tour of the corpus proteins: hero stats, most well-traveled
    (cross-species), biology-only conservation, whimsically-named gallery, function breakdown,
    contaminant gallery, and superlatives. One aggregate over delimp_mv_species_proteins, cached."""
    # Reads the PRECOMPUTED per-protein-group rollup delimp_mv_protein_agg (refreshed offline) via tiny
    # top-N slices + a couple of COUNTs — NEVER a live 499k-row GROUP BY pulled into the web server
    # (that timed out → empty page on the App Service). Same "precompute, read small" pattern as the
    # peptides snapshot. CONT = the precomputed, INDEXED is_cont boolean (flag OR Cont_/cRAP prefix) —
    # using the column not a regex so the top-N gallery queries hit the (is_cont, …) indexes.
    CONT = "is_cont"
    COLS = "protein_group, gene, n_species, sum_runs, sum_searches, max_pep, peak_mean_int, contam, top_organism"

    def _p() -> dict[str, Any]:
        try:
            cc = query(
                f"""SELECT count(*) AS total, count(*) FILTER (WHERE n_species>1) AS n_multi,
                           count(*) FILTER (WHERE {CONT}) AS n_contam,
                           count(*) FILTER (WHERE NOT {CONT}) AS n_bio, max(n_species) AS max_reach
                    FROM delimp_mv_protein_agg""",
                tables=["delimp_mv_protein_agg"], timeout_ms=20000)
        except Exception:  # noqa: BLE001 - matview not built yet / transient timeout
            return {}
        if not cc or not cc[0]["total"]:
            return {}
        cc = cc[0]
        partial = False       # any block lost to a timeout: return it once, do not cache it
        try:
            # Species, the same count the dashboard shows (by taxon, real organisms, runs a search
            # references). It was COUNT(DISTINCT organism_name) over the matview: spellings, plus
            # entries such as "translate_table: standard".
            n_org = query(
                _N_SPECIES_SQL,
                tables=["delimp_sample_metadata", "search_raw_files"], fetch="val")
        except Exception:  # noqa: BLE001
            n_org, partial = None, True

        def _topq(where, order, lim):
            nonlocal partial
            try:
                return query(f"SELECT {COLS} FROM delimp_mv_protein_agg WHERE {where} ORDER BY {order} LIMIT {int(lim)}",
                             tables=["delimp_mv_protein_agg"], timeout_ms=15000)
            except Exception:  # noqa: BLE001
                partial = True
                return []

        def _item(r):
            is_cont = _showcase_is_contaminant(r["protein_group"], r["contam"])
            if is_cont:
                blurb = _contaminant_flair(r["protein_group"], r["gene"])["note"]
            else:
                cls = _classify_gene(r["gene"])
                blurb = "" if cls == "Other" else cls
            return {"protein_group": r["protein_group"], "gene": _showcase_clean_gene(r["gene"]),
                    "n_species": r["n_species"], "sum_runs": int(r["sum_runs"] or 0),
                    "top_organism": r.get("top_organism"), "is_contaminant": is_cont, "blurb": blurb}

        well_traveled = [_item(r) for r in _topq("protein_group <> 'UNKNOWN' AND n_species>=1",
                                                 "n_species DESC, sum_runs DESC", 20)]
        biology_conserved = [_item(r) for r in _topq(f"NOT {CONT} AND n_species>=1",
                                                     "n_species DESC, sum_runs DESC", 15)]
        contaminant_gallery = []
        for r in _topq(CONT, "n_species DESC, sum_runs DESC", 24):
            fl = _contaminant_flair(r["protein_group"], r["gene"])
            contaminant_gallery.append({"protein_group": r["protein_group"], "gene": _showcase_clean_gene(r["gene"]),
                                        "n_species": r["n_species"], "sum_runs": int(r["sum_runs"] or 0),
                                        "kind": fl["kind"], "note": fl["note"]})
        most_abundant = [{"protein_group": r["protein_group"], "gene": _showcase_clean_gene(r["gene"]),
                          "peak_mean_int": float(r["peak_mean_int"]), "n_species": r["n_species"],
                          "top_organism": r.get("top_organism")}
                         for r in _topq(f"NOT {CONT} AND peak_mean_int IS NOT NULL", "peak_mean_int DESC", 12)]
        most_peptides = [{"protein_group": r["protein_group"], "gene": _showcase_clean_gene(r["gene"]),
                          "max_pep": int(r["max_pep"]), "n_species": r["n_species"],
                          "top_organism": r.get("top_organism")}
                         for r in _topq(f"NOT {CONT} AND max_pep IS NOT NULL", "max_pep DESC", 12)]
        # whimsical: only the specific named genes (small targeted fetch, not a full scan)
        whimsical, seen_genes = [], set()
        try:
            whim = query(f"SELECT {COLS} FROM delimp_mv_protein_agg WHERE NOT {CONT} "
                         "AND upper(split_part(gene,';',1)) = ANY(%s)", (list(_FUN_PROTEINS.keys()),),
                         tables=["delimp_mv_protein_agg"], timeout_ms=15000)
        except Exception:  # noqa: BLE001
            whim, partial = [], True
        for r in sorted(whim, key=lambda r: -(r["sum_runs"] or 0)):
            g = _showcase_first_gene(r["gene"]).upper()
            if g in _FUN_PROTEINS and g not in seen_genes:
                seen_genes.add(g)
                nm, why = _FUN_PROTEINS[g]
                whimsical.append({"protein_group": r["protein_group"], "gene": g, "name": nm, "why": why,
                                  "n_species": r["n_species"], "sum_runs": int(r["sum_runs"] or 0),
                                  "top_organism": r.get("top_organism")})
        # function breakdown: PRE-FILTER in SQL to class-relevant genes only (exact set OR class prefix),
        # so we fetch a few thousand rows — NOT all ~200k distinct genes (that fetch+classify was the
        # remaining 45s cold-load cost). Then classify those (now O(1) via _EXACT/_PREFIX_LABEL).
        buckets: dict[str, int] = {}
        try:
            fb = query(
                f"""SELECT upper(split_part(gene,';',1)) AS g, count(*) AS n FROM delimp_mv_protein_agg
                    WHERE NOT {CONT} AND (upper(split_part(gene,';',1)) = ANY(%s)
                          OR upper(split_part(gene,';',1)) ~ %s) GROUP BY 1""",
                (_CLASS_EXACT, _CLASS_PREFIX_RE), tables=["delimp_mv_protein_agg"], timeout_ms=20000)
        except Exception:  # noqa: BLE001
            fb, partial = [], True
        for r in fb:
            lbl = _classify_gene(r["g"])
            if lbl != "Other":
                buckets[lbl] = buckets.get(lbl, 0) + (r["n"] or 0)
        function_breakdown = sorted(({"label": k, "n": v} for k, v in buckets.items()), key=lambda x: -x["n"])

        return {"hero": {"total_protein_groups": cc["total"], "n_biology": cc["n_bio"], "n_contaminants": cc["n_contam"],
                         "n_multi_species": cc["n_multi"], "n_organisms": (int(n_org) if n_org is not None else None),
                         "n_whimsical": len(whimsical),
                         "max_species_reach": cc["max_reach"] or 0},
                "well_traveled": well_traveled, "biology_conserved": biology_conserved, "whimsical": whimsical,
                "function_breakdown": function_breakdown, "contaminant_gallery": contaminant_gallery,
                "most_abundant": most_abundant, "most_peptides": most_peptides,
                "_partial": partial}
    return SLOW_CACHE.get_or_set("proteins_showcase", _p)


# ---------------------------------------------------------------------------
# Species Showcase — a cross-species "fun facts" tour of every organism in the
# corpus. Built entirely from cheap, indexed sources: species_distribution's
# orphan-excluded run counts (delimp_sample_metadata + search_raw_files) and the
# precomputed delimp_mv_species_proteins matview (indexed on organism_name) for
# per-species protein-group counts — NEVER a live GROUP BY over delimp_proteins.
# Every superlative names a real organism and is clickable -> species detail page.
# Cached (SLOW_CACHE). Each sub-query degrades to empty independently.
# ---------------------------------------------------------------------------
# Heuristic taxonomic grouping by GENUS (first token of organism_name). Explicit
# lookup only — we never infer taxonomy we can't justify from the genus name.
# Labeled "heuristic" in the UI; genera not listed fall into "Other / unclassified".
_TAXON_GROUPS: dict[str, str] = {
    # Bats (the vampire-bat & Neotropical bat project)
    "Desmodus": "Bats", "Diphylla": "Bats", "Artibeus": "Bats", "Tadarida": "Bats",
    "Pteronotus": "Bats", "Eptesicus": "Bats", "Molossus": "Bats", "Lasiurus": "Bats",
    "Noctilio": "Bats", "Bauerus": "Bats",
    # Birds
    "Haemorhous": "Birds", "Zonotrichia": "Birds", "Junco": "Birds", "Gallus": "Birds",
    # Other mammals
    "Homo": "Mammals", "Mus": "Mammals", "Rattus": "Mammals", "Canis": "Mammals",
    "Bos": "Mammals", "Sus": "Mammals", "Ovis": "Mammals", "Oryctolagus": "Mammals",
    "Macaca": "Mammals", "Equus": "Mammals", "Felis": "Mammals", "Capra": "Mammals",
    "Trichechus": "Mammals",  # Florida manatee
    # Fish
    "Oncorhynchus": "Fish", "Danio": "Fish", "Salmo": "Fish",
    "Oreochromis": "Fish",  # Nile tilapia
    "Thunnus": "Fish",      # tuna (yellowfin / bluefin)
    "Gadus": "Fish", "Cyprinus": "Fish",
    # Bacteria
    "Escherichia": "Bacteria", "Xylella": "Bacteria", "Bacillus": "Bacteria",
    "Pseudomonas": "Bacteria", "Staphylococcus": "Bacteria", "Salmonella": "Bacteria",
    # Fungi / yeast
    "Saccharomyces": "Fungi / yeast", "Aspergillus": "Fungi / yeast",
    "Candida": "Fungi / yeast", "Pichia": "Fungi / yeast",
    "Komagataella": "Fungi / yeast",  # = Pichia pastoris (expression host)
    "Hypocrea": "Fungi / yeast",      # = Trichoderma reesei
    "Trichoderma": "Fungi / yeast", "Neurospora": "Fungi / yeast",
    # Plants
    "Arabidopsis": "Plants", "Oryza": "Plants", "Zea": "Plants",
    "Triticum": "Plants", "Glycine": "Plants",
    "Cannabis": "Plants", "Cicer": "Plants", "Cucurbita": "Plants",
    "Digitaria": "Plants", "Gossypium": "Plants", "Helianthus": "Plants",
    "Lupinus": "Plants", "Nicotiana": "Plants", "Pisum": "Plants",
    "Solanum": "Plants", "Vigna": "Plants", "Hordeum": "Plants",
    "Brassica": "Plants", "Medicago": "Plants", "Phaseolus": "Plants",
    # Invertebrates (mollusks, tardigrades, nematodes, insects)
    "Octopus": "Invertebrates", "Hypsibius": "Invertebrates",
    "Meloidogyne": "Invertebrates", "Caenorhabditis": "Invertebrates",
    "Drosophila": "Invertebrates", "Apis": "Invertebrates", "Daphnia": "Invertebrates",
    "Arachis": "Plants", "Vicia": "Plants",  # peanut, fava bean
    # more bacteria
    "Acinetobacter": "Bacteria", "Akkermansia": "Bacteria", "Edwardsiella": "Bacteria",
    "Flavobacterium": "Bacteria", "Lactococcus": "Bacteria", "Mesomycoplasma": "Bacteria",
    "Vibrio": "Bacteria",
    # more fish + insects(invertebrates)
    "Acipenser": "Fish",  # sterlet sturgeon
    "Aedes": "Invertebrates", "Galleria": "Invertebrates", "Spodoptera": "Invertebrates",  # insects
    # Algae / diatoms (stramenopiles — not true plants)
    "Ectocarpus": "Algae", "Saccharina": "Algae", "Thalassiosira": "Algae",
    # Amphibians
    "Xenopus": "Amphibians",  # African clawed frog
    # Protozoa / parasites
    "Toxoplasma": "Protozoa / parasites", "Plasmodium": "Protozoa / parasites",
    "Trypanosoma": "Protozoa / parasites", "Leishmania": "Protozoa / parasites",
    "Naegleria": "Protozoa / parasites",      # brain-eating amoeba
    "Spironucleus": "Protozoa / parasites",   # diplomonad (Giardia relative)
    "Tetrahymena": "Protozoa / parasites",    # ciliate
    "Stentor": "Protozoa / parasites",        # ciliate (Stentor coeruleus)
    # genera added as the corpus grew (were falling into "Other / unclassified")
    "Vitis": "Plants", "Sorghum": "Plants", "Populus": "Plants", "Olea": "Plants",
    "Juglans": "Plants", "Trifolium": "Plants", "Spirodela": "Plants", "Avena": "Plants",
    "Ananas": "Plants",  # pineapple
    "Neisseria": "Bacteria", "Enhygromyxa": "Bacteria", "Fusobacterium": "Bacteria",
    "Peromyscus": "Mammals", "Mesocricetus": "Mammals",  # deer mouse, golden hamster
    "Coccidioides": "Fungi / yeast",  # Valley-fever fungus
}


def _taxon_group(organism_name: str) -> str:
    """Map an organism to a broad group by its GENUS (explicit lookup, heuristic).
    Unlisted genera -> 'Other / unclassified'. Never guesses taxonomy."""
    genus = (organism_name or "").strip().split(" ")[0]
    return _TAXON_GROUPS.get(genus, "Other / unclassified")


def species_showcase() -> dict[str, Any]:
    """Cross-species fun facts: hero totals, most-sampled species (by run count),
    the rarest 'seen once' club, species with the most protein groups identified,
    a heuristic taxonomic-breadth breakdown, and a spotlight species. Every value
    is from real corpus data over cheap indexed sources. Cached (SLOW_CACHE)."""
    def _p() -> dict[str, Any]:
        # --- run counts per IDENTIFIED species (mirror species_distribution's orphan
        # exclusion + non-empty-name filter, but with NO LIMIT) ---
        try:
            runs = query(
                f"""
                SELECT {_ORG_LABEL} AS organism,
                       MAX(organism_taxon_id) AS organism_taxon_id,
                       ARRAY_AGG(DISTINCT organism_name) AS names,
                       {_N_RUNS_SQL} AS n_runs
                FROM delimp_sample_metadata m
                JOIN raw_files rf ON rf.raw_path = m.raw_path
                WHERE EXISTS (SELECT 1 FROM search_raw_files srf WHERE srf.raw_path = m.raw_path)
                  AND {_REAL_ORG_PRED}
                GROUP BY {_ORG_GROUP}
                ORDER BY n_runs DESC
                """,
                tables=["delimp_sample_metadata", "search_raw_files", "raw_files"],
            )
        except Exception:  # noqa: BLE001
            runs = []
        if not runs:
            return {"available": False, "_partial": True}

        total_species = len({r["organism"] for r in runs})
        # Counted directly: a file stored under two species labels is in two rows above, so
        # their sum ran past the corpus (19,513 for 19,011 acquisitions).
        try:
            total_runs = int(query(
                f"""SELECT {_N_RUNS_SQL} FROM delimp_sample_metadata m
                    JOIN raw_files rf ON rf.raw_path = m.raw_path
                    WHERE EXISTS (SELECT 1 FROM search_raw_files srf WHERE srf.raw_path = m.raw_path)
                      AND {_REAL_ORG_PRED}""",
                tables=["delimp_sample_metadata", "search_raw_files", "raw_files"], fetch="val"))
        except Exception:  # noqa: BLE001
            total_runs = None

        def _run_item(r):
            return {"organism": r["organism"], "organism_taxon_id": r.get("organism_taxon_id"),
                    "n_runs": int(r["n_runs"] or 0)}

        most_sampled = [_run_item(r) for r in runs[:8]]
        # rarest = fewest runs (n_runs >= 1); the "only seen once/twice" club.
        rarest = sorted((r for r in runs if (r["n_runs"] or 0) >= 1),
                        key=lambda r: ((r["n_runs"] or 0), r["organism"]))
        rarest_items = [_run_item(r) for r in rarest[:8]]
        n_seen_once = sum(1 for r in runs if (r["n_runs"] or 0) == 1)

        # --- per-species protein-group counts from the indexed matview (cheap) ---
        prot_failed = False
        try:
            # n_genes = honest "proteome depth". Two layers of over-count to strip:
            #  1. protein_group STRINGS triple-count (same protein in many group combos across FASTAs).
            #  2. the raw `gene` field is dirty — DIA-NN puts ACCESSIONS, isoform suffixes, and
            #     semicolon-joined MULTI-gene strings in it, so raw COUNT(DISTINCT gene) for human was
            #     ~29k (impossible; the proteome is ~20k). Clean = first ';' token, upper-cased,
            #     excluding pure UniProt accessions → human ~19k (defensible). See _N_GENES_SQL.
            prot = query(
                f"""SELECT organism_name AS organism,
                          {_N_GENES_SQL} AS n_genes,
                          COUNT(DISTINCT protein_group) AS n_protein_groups
                   FROM delimp_mv_species_proteins
                   WHERE {_REAL_ORG_PRED}
                   GROUP BY organism_name
                   ORDER BY n_genes DESC""",
                tables=["delimp_mv_species_proteins"])
        except Exception:  # noqa: BLE001 - matview not built yet
            prot, prot_failed = [], True
        # One row per SPECIES. The matview is keyed by stored spelling, and one species arrives
        # under several, so its rows are folded onto the species label the run list uses, keeping
        # the spelling with the most genes (distinct counts cannot be added across spellings).
        # Names that are not a species at all ("translate_table: standard") have no run row and drop.
        label_of = {n: r["organism"] for r in runs for n in (r.get("names") or [])}
        names_by_org = {r["organism"]: list(r.get("names") or [r["organism"]]) for r in runs}
        folded: dict[str, dict] = {}
        for r in prot:
            lab = label_of.get(r["organism"])
            if not lab:
                continue
            if lab not in folded or int(r["n_genes"] or 0) > int(folded[lab]["n_genes"] or 0):
                folded[lab] = dict(r, organism=lab)
        prot = sorted(folded.values(), key=lambda r: -int(r["n_genes"] or 0))
        pref = _proteome_reference()
        tid_by_org = {r["organism"]: r.get("organism_taxon_id") for r in runs}
        most_proteins = [{"organism": r["organism"], "n_genes": int(r["n_genes"] or 0),
                          "n_protein_groups": int(r["n_protein_groups"] or 0),
                          "pct_proteome": _species_coverage(r["organism"], int(r["n_genes"] or 0), tid_by_org.get(r["organism"]), pref,
                                                            names=names_by_org.get(r["organism"]))}
                         for r in prot[:8]]

        # --- heuristic taxonomic breadth (by genus) ---
        gbuckets: dict[str, dict[str, int]] = {}
        for r in runs:
            g = _taxon_group(r["organism"])
            b = gbuckets.setdefault(g, {"n_species": 0, "n_runs": 0})
            b["n_species"] += 1
            b["n_runs"] += int(r["n_runs"] or 0)
        taxonomic_breadth = sorted(
            ({"group": k, "n_species": v["n_species"], "n_runs": v["n_runs"]}
             for k, v in gbuckets.items()),
            key=lambda x: (-x["n_species"], -x["n_runs"]))

        # --- spotlight: the species with the most protein groups identified (deepest
        # proteome in the corpus), enriched with its run count if we have it ---
        spotlight = None
        if most_proteins:
            top = most_proteins[0]
            runs_by_org = {r["organism"]: int(r["n_runs"] or 0) for r in runs}
            spotlight = {"organism": top["organism"],
                         "n_genes": top.get("n_genes"),
                         "n_protein_groups": top["n_protein_groups"],
                         "pct_proteome": top.get("pct_proteome"),
                         "n_runs": runs_by_org.get(top["organism"]),
                         "organism_taxon_id": tid_by_org.get(top["organism"]),
                         "taxon_group": _taxon_group(top["organism"])}

        # --- the FULL clickable directory: every identified species, with run + protein
        # counts, common name and group. This is the "table of all species" — sorted by runs. ---
        prot_by_org = {r["organism"]: int(r["n_protein_groups"] or 0) for r in prot}
        genes_by_org = {r["organism"]: int(r["n_genes"] or 0) for r in prot}
        all_species = [{
            "organism": r["organism"],
            "organism_taxon_id": r.get("organism_taxon_id"),
            "n_runs": int(r["n_runs"] or 0),
            "n_genes": genes_by_org.get(r["organism"]),
            "n_protein_groups": prot_by_org.get(r["organism"]),
            "pct_proteome": _species_coverage(r["organism"], genes_by_org.get(r["organism"]), r.get("organism_taxon_id"), pref,
                                              names=names_by_org.get(r["organism"])),
            "taxon_group": _taxon_group(r["organism"]),
        } for r in runs]

        return {
            "available": True, "_partial": prot_failed,
            "hero": {"total_species": total_species, "total_runs": total_runs,
                     "n_seen_once": n_seen_once,
                     "n_with_proteome": len(prot)},
            "most_sampled": most_sampled,
            "rarest": rarest_items,
            "most_proteins": most_proteins,
            "taxonomic_breadth": taxonomic_breadth,
            "spotlight": spotlight,
            "all_species": all_species,
        }
    return SLOW_CACHE.get_or_set("species_showcase", _p)


# ---------------------------------------------------------------------------
# Corpus leaderboards ("most common ...") — heavy GROUP BYs, long-cached.
# "Common" = most reproducibly OBSERVED (across runs/searches), which is the
# meaningful signal and gets richer as the corpus diversifies. Failures raise
# (so they are NOT cached); the endpoint wraps each in a safe fallback.
# ---------------------------------------------------------------------------
def top_peptides(limit: int = 40) -> list[dict[str, Any]]:
    def _p():
        try:  # fast path: precomputed materialized view (refreshed offline)
            return query(
                "SELECT stripped_seq, n_obs, n_runs, n_searches, n_charges, has_im "
                "FROM delimp_mv_top_peptides ORDER BY n_runs DESC, n_obs DESC LIMIT %s",
                (int(limit),), tables=["delimp_mv_top_peptides"],
            )
        except Exception:  # noqa: BLE001 - mv not built -> instant pg_stats approximation
            mcv = estimate_value_distribution("delimp_precursors", "stripped_seq") or []
            mcv.sort(key=lambda m: -m["n"])
            return [{"stripped_seq": m["value"], "n_obs": m["n"], "n_runs": None,
                     "n_searches": None, "n_charges": None, "has_im": None, "approximate": True}
                    for m in mcv[:int(limit)]]
    return SLOW_CACHE.get_or_set(f"top_pep_{limit}", _p)


def peptide_flyability(stripped_seq: str) -> dict[str, Any] | None:
    """Precomputed Koina PFly flyability for one peptide (0 = poor flyer, 1 = strong flyer)
    plus the 4 class probabilities. Returns None if not yet scored."""
    try:
        rows = query(
            "SELECT stripped_seq, flyability, c1, c2, c3, c4, n_obs, mean_log2_intensity, model "
            "FROM delimp_peptide_flyability WHERE stripped_seq = %s",
            (stripped_seq.strip().upper(),), tables=["delimp_peptide_flyability"])
    except Exception:  # noqa: BLE001 - table not built yet
        return None
    return rows[0] if rows else None


def flyability_scatter(sample_n: int = 8000) -> list[dict[str, Any]]:
    """Predicted flyability vs observed mean intensity, one point per peptide — the
    Highlights scatter. The table is small (~tens of thousands of rows) so a direct read
    is fast; cached. Empty list until flyability_ingest.py has run."""
    def _p():
        try:
            # also return the argmax PFly class (1..4) so the scatter can color points by the
            # SAME most-likely-class metric the breakdown bar uses (the collapsed 0-1 score bins
            # don't line up with argmax, which made the two views look inconsistent).
            return query(
                """SELECT stripped_seq, flyability, mean_log2_intensity, n_obs,
                          CASE WHEN c4 >= c1 AND c4 >= c2 AND c4 >= c3 THEN 4
                               WHEN c3 >= c1 AND c3 >= c2 AND c3 >= c4 THEN 3
                               WHEN c2 >= c1 AND c2 >= c3 AND c2 >= c4 THEN 2
                               ELSE 1 END AS klass
                   FROM delimp_peptide_flyability
                   WHERE flyability IS NOT NULL AND mean_log2_intensity IS NOT NULL
                   ORDER BY n_obs DESC LIMIT %s""",
                (int(sample_n),), tables=["delimp_peptide_flyability"])
        except Exception:  # noqa: BLE001
            return []
    return SLOW_CACHE.get_or_set(f"fly_scatter_{sample_n}", _p)


def flyability_summary() -> dict[str, Any]:
    """Corpus-wide flyability category breakdown: % of distinct peptides whose MOST-LIKELY
    PFly class (argmax of the 4 softmax probs c1..c4) is each of the four ordinal classes —
    non-flyer / weak / intermediate / strong (PFly, J.Proteome Res. 2024). This is the
    discrete classification, distinct from the continuous 0-1 score the scatter plots."""
    def _p():
        try:
            rows = query(
                """WITH cat AS (
                       SELECT CASE
                                WHEN c4 >= c1 AND c4 >= c2 AND c4 >= c3 THEN 4
                                WHEN c3 >= c1 AND c3 >= c2 AND c3 >= c4 THEN 3
                                WHEN c2 >= c1 AND c2 >= c3 AND c2 >= c4 THEN 2
                                ELSE 1 END AS klass
                       FROM delimp_peptide_flyability WHERE c1 IS NOT NULL)
                   SELECT klass, COUNT(*) AS n FROM cat GROUP BY klass""",
                tables=["delimp_peptide_flyability"])
        except Exception:  # noqa: BLE001 - table not built yet
            return {"total": 0, "categories": []}
        counts = {int(r["klass"]): int(r["n"]) for r in rows}
        total = sum(counts.values())
        labels = {1: "Non-flyer", 2: "Weak flyer", 3: "Intermediate", 4: "Strong flyer"}
        cats = [{"klass": k, "label": labels[k], "n": counts.get(k, 0),
                 "pct": round(100 * counts.get(k, 0) / total, 1) if total else 0.0}
                for k in (4, 3, 2, 1)]  # strong -> non-flyer, for display
        return {"total": total, "categories": cats}
    return SLOW_CACHE.get_or_set("fly_summary", _p)


def top_proteins(limit: int = 40) -> list[dict[str, Any]]:
    def _p():
        try:
            return query(
                "SELECT protein_group, gene, n_searches, n_runs, sum_precursors, any_contaminant "
                "FROM delimp_mv_top_proteins ORDER BY n_runs DESC, sum_precursors DESC NULLS LAST LIMIT %s",
                (int(limit),), tables=["delimp_mv_top_proteins"],
            )
        except Exception:  # noqa: BLE001 - mv not built -> instant pg_stats approximation
            mcv = estimate_value_distribution("delimp_proteins", "protein_group") or []
            mcv.sort(key=lambda m: -m["n"])
            return [{"protein_group": m["value"], "gene": None, "n_searches": None,
                     "n_runs": None, "sum_precursors": m["n"], "any_contaminant": None,
                     "approximate": True} for m in mcv[:int(limit)]]
    return SLOW_CACHE.get_or_set(f"top_prot_{limit}", _p)


def _fold_gene_case(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per gene symbol ignoring case: ALB (human, cow) and Alb (mouse, rat) are one gene
    stored two ways, and the leaderboard listed them as two. A run is one species in nearly every
    case, so the run counts of the spellings add; searches and groups add the same way. The
    most-seen spelling is kept as the name, and `spellings` lists them all when there are several.
    Composite names ("ALB;AFP") are left alone: their runs overlap the single-gene rows."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        k = (r["gene"] or "").strip().upper()
        cur = out.get(k)
        if cur is None:
            out[k] = dict(r, spellings=[r["gene"]])
            continue
        for c in ("n_runs", "n_searches", "n_groups"):
            cur[c] = (cur[c] or 0) + (r[c] or 0)
        cur["spellings"].append(r["gene"])
    res = sorted(out.values(), key=lambda r: (-(r["n_runs"] or 0), -(r["n_searches"] or 0)))
    for r in res:
        if len(r["spellings"]) == 1:
            del r["spellings"]
    return res


def top_genes(limit: int = 40) -> list[dict[str, Any]]:
    def _p():
        try:
            rows = query(
                "SELECT gene, n_groups, n_searches, n_runs FROM delimp_mv_top_genes "
                "WHERE lower(gene) NOT IN ('nan', 'none', 'null', 'na') "
                "ORDER BY n_runs DESC, n_searches DESC LIMIT %s",
                (int(limit) * 4,), tables=["delimp_mv_top_genes"],
            )
            rows = _fold_gene_case(rows)[:int(limit)]
            # Mark genes that are mostly contaminant entries. The list is led by keratins and
            # trypsin (KRT10, KRT1, KRT9, KRT2, PRSS1 on 2026-12-29), which are handling and
            # reagent, not the most common biology. "Mostly" and not "ever": one flagged group
            # must not mark a real gene such as C3 or ALB.
            try:
                fl = query(
                    """SELECT gene, AVG(contam::int) AS share FROM delimp_mv_species_proteins
                        WHERE gene = ANY(%s) GROUP BY gene""",
                    ([g for r in rows for g in r.get("spellings", [r["gene"]])],),
                    tables=["delimp_mv_species_proteins"])
                share = {}
                for r in fl:        # a gene keeps the highest share among its spellings
                    k = (r["gene"] or "").strip().upper()
                    share[k] = max(share.get(k, 0.0), float(r["share"] or 0))
                for r in rows:
                    g = (r["gene"] or "").upper()
                    # keratins and trypsin are handling and reagent in nearly every sample
                    r["mostly_contaminant"] = bool(re.match(r"^(KRT\d|KRTAP|PRSS[12]$)", g))
                    # ALB, C3 and the like are in contaminant lists (bovine serum) AND are real
                    # biology in plasma, so they get a softer note, not the contaminant tag
                    r["in_contaminant_lists"] = (not r["mostly_contaminant"]
                                                 and share.get(g.strip(), 0) >= 0.5)
            except Exception:  # noqa: BLE001 - flag unavailable; the list still shows
                pass
            return rows
        except Exception:  # noqa: BLE001 - mv not built -> instant pg_stats approximation
            mcv = estimate_value_distribution("delimp_proteins", "gene") or []
            mcv = [m for m in mcv if m["value"]]
            mcv.sort(key=lambda m: -m["n"])
            return [{"gene": m["value"], "n_groups": None, "n_searches": None,
                     "n_runs": m["n"], "approximate": True} for m in mcv[:int(limit)]]
    return SLOW_CACHE.get_or_set(f"top_gene_{limit}", _p)


def word_leaderboard(scan_n: int = 30000) -> list[dict[str, Any]]:
    """Fun: English words / names / spicy words hidden in the corpus peptides.

    Prefers the PRECOMPUTED leaderboard (delimp_word_leaderboard), which scripts/wordhunt_all.py
    builds by scanning EVERY distinct peptide (~2M) offline — so the hunt covers the whole corpus,
    not just the top-N. Falls back to a live scan of the top-peptides matview if that table isn't
    built yet."""
    def _p():
        from . import wordhunt
        try:  # precomputed over ALL peptides (cheap read — a few hundred word rows)
            rows = query(
                "SELECT word, category, n_peptides, n_obs, example FROM delimp_word_leaderboard "
                "ORDER BY n_obs DESC, n_peptides DESC, word LIMIT 20000",
                tables=["delimp_word_leaderboard"],
            )
            if rows:
                # scrub hidden (e.g. spicy/red) words still sitting in the precomputed table
                rows = [r for r in rows
                        if not wordhunt.is_hidden(r.get("word"), r.get("category"))]
                for r in rows:  # tag common vs uncommon (frequency-list membership) for the UI filter
                    r["common"] = wordhunt.is_common(r.get("word"), r.get("category"))
                return rows
        except Exception:  # noqa: BLE001 - table not built yet -> fall back below
            pass
        try:  # fallback: scan the precomputed top peptides (mv) instead of a live full GROUP BY
            peps = query(
                "SELECT stripped_seq, n_obs FROM delimp_mv_top_peptides ORDER BY n_obs DESC LIMIT %s",
                (int(scan_n),), tables=["delimp_mv_top_peptides"],
            )
        except Exception:  # noqa: BLE001 - mv not built -> scan the pg_stats MCV peptides (instant)
            mcv = estimate_value_distribution("delimp_precursors", "stripped_seq") or []
            peps = [{"stripped_seq": m["value"], "n_obs": m["n"]} for m in mcv]
        res = wordhunt.scan(peps)
        for r in res:
            r["common"] = wordhunt.is_common(r.get("word"), r.get("category"))
        return res
    return SLOW_CACHE.get_or_set("wordhunt_all", _p)


def weekly_poem() -> dict[str, Any] | None:
    """A 'Found Poem of the Week' assembled from the COMMON words actually hidden in the corpus'
    peptides — deterministic per ISO week (rotates weekly), so it's stable within a week and new
    each week. Pure procedural found-poetry (no LLM): rhyming couplets built from real hidden words,
    each word still clickable to its peptides. Returns {title, lines:[[{t,w}]], year, week, ...}."""
    import datetime
    y, w, _ = datetime.date.today().isocalendar()
    seed = y * 100 + w

    def _p() -> dict[str, Any] | None:
        import random
        from collections import defaultdict
        lb = word_leaderboard() or []
        # readable building blocks: common dictionary words + a few names, 4-7 letters
        pool = [x["word"].capitalize() for x in lb
                if x.get("common") and x.get("category") in ("word", "name")
                and x.get("word") and x["word"].isalpha() and 4 <= len(x["word"]) <= 7]
        # dedupe preserve order
        seen = set(); pool = [p for p in pool if not (p in seen or seen.add(p))]
        if len(pool) < 24:
            return None
        rng = random.Random(seed)
        rng.shuffle(pool)
        rhyme = defaultdict(list)
        for word in pool:
            rhyme[word[-2:].lower()].append(word)
        couplets = [grp for grp in rhyme.values() if len(grp) >= 2]
        rng.shuffle(couplets)
        glue_open = ["O", "And", "The", "In", "We", "All", "Here", "Now", "Soft", "Wild", "Through", "Of"]
        glue_mid = ["and", "the", "of", "in", "like", "with", "a", "or", "to", "beneath", "among"]
        used = set(); lines = []
        def _avail():
            return next((p for p in pool if p not in used), None)
        def _mkline(endword):
            toks = [{"t": rng.choice(glue_open), "w": False}]
            mid = _avail()
            if mid:
                used.add(mid); toks.append({"t": mid, "w": True})
            toks.append({"t": rng.choice(glue_mid), "w": False})
            used.add(endword)
            toks.append({"t": endword, "w": True})
            return toks
        for grp in couplets:
            if len(lines) >= 8:
                break
            g = [x for x in grp if x not in used]
            if len(g) < 2:
                continue
            rng.shuffle(g)
            lines.append(_mkline(g[0]))
            lines.append(_mkline(g[1]))
        if len(lines) < 4:
            return None
        titles = ["Ode to the Proteome", "A Peptide Lullaby", "Song of the Spectra",
                  "The Found Sequence", "Ballad of the Hidden Words", "Sonnet for the Singletons",
                  "Carol of the Corpus", "Hymn of the Hidden Letters"]
        return {"title": titles[seed % len(titles)], "lines": lines[:8],
                "year": y, "week": w, "n_source_words": len(pool)}

    return SLOW_CACHE.get_or_set(f"weekly_poem_{y}_{w}", _p)


# AI-curated "best of" — hand-picked from the full scan (real substrings; see scripts/proteome_code.py
# output). These are the coherent / funny / spicy / tech gems, shown as "decoded transmissions".
_CURATED_PHRASES = [
    {"text": "WILD SWAP", "peptide": "QPVLPDWILDSWAPLEK"},
    {"text": "DVDS EVIL", "peptide": "VHGSSEAFWILVEDVDSEVILHHEYFLLK"},
    {"text": "EAGLES SEES", "peptide": "FIIASEAGLESSEESWEVVDK"},
    {"text": "PIKE SLEEPS", "peptide": "VPIPIKESLEEPSAK"},
    {"text": "EVENT SMILE", "peptide": "KEVENTSMILELIIK"},
    {"text": "TIED ELVIS", "peptide": "TIAAVLHLGNVEFQTIEDELVISNK"},
    {"text": "WALK EAST", "peptide": "VLPGDYEILATHPTWALKEASTTVR"},
    {"text": "TIDE RAIN", "peptide": "MINLSVPDTIDERAINK"},
    {"text": "LADY DIED", "peptide": "DPNINLADYDIEDR"},
    {"text": "DEAD GIT", "peptide": "LASVFRDQGDEADGITAR"},
    {"text": "DEALT NASA", "peptide": "MDEALTNASAIGDQR"},
    {"text": "FATE NASA", "peptide": "TEEHVFATENASASIAK"},
    {"text": "IDLE MPEG", "peptide": "GSDLAISDPSIDLEMPEGK"},
    {"text": "HDTV DAN", "peptide": "AYALQDQGHDTVDANLLLNLPADAR"},
    {"text": "GREG ENDIF", "peptide": "VEIGAEIGSGREGENDIFEGI"},
    {"text": "KYLE DEAR", "peptide": "KYLEDEAR"},
    {"text": "EYES SAIL", "peptide": "VQNDEYESSAILQLNNIISGLK"},
    {"text": "DEER MEET", "peptide": "NYYAESYGVIFVVDSSDEERMEETK"},
    {"text": "GREW GAME", "peptide": "GREWGAMER"},
    {"text": "INDIA NICE", "peptide": "ISFINDIANICER"},
    {"text": "LEAN SEAL", "peptide": "KSDLEANSEALIQEIDFLR"},
    {"text": "VEGAS TEAM", "peptide": "QEVEGASTEAMR"},
    {"text": "FIND LISA", "peptide": "LNFINDLISAGLK"},
    {"text": "DAVE WAVE", "peptide": "FVGLDAVEWAVEAER"},
    {"text": "DICK EVAL", "peptide": "VDICKEVALLAAK"},
    {"text": "WANK MEAL", "peptide": "SWANKMEALTSK"},
    {"text": "TWAT YALE", "peptide": "NGQTWATYALETAAAANAK"},
    {"text": "REAL HELL", "peptide": "DIREALHELLCCTNVSTK"},
    {"text": "DEAD SMTP", "peptide": "IVILDEADSMTPGAQQALR"},
    {"text": "SKYPE APPS", "peptide": "VECGSKYPEAPPSVR"},
    {"text": "EVER KNEE", "peptide": "EVERKNEELSVLLK"},
    {"text": "KISS EDGE", "peptide": "ASKISSEDGEETR"},
    {"text": "MEDAL LYNN FIST", "peptide": "MEDALLYNNFISTPAYTGFLK"},
    {"text": "SEAS SANS DEAR", "peptide": "DSEASSANSDEAR"},
    {"text": "DENY FINE EDEN", "peptide": "NEDADENYFINEEDENLPHYDEK"},
    {"text": "SELL LADY FEED", "peptide": "SELLLADYFEEDPK"},
]
_CURATED_PROPHECIES = [
    # Each message is REORDERED from the content-words this protein literally hides in its peptides
    # (every word is a real substring) — arranged to actually READ, with the word-salad dropped.
    {"text": "Wise wind, lead well.", "protein_group": "P16546"},
    {"text": "Damn evil eyes. Neil, stay.", "protein_group": "A0A571BF58"},
    {"text": "Dean, dive less. Laser step.", "protein_group": "V6LX80"},
    {"text": "Mean peer, leave. Evil shade.", "protein_group": "Q04747"},
    {"text": "Five days. Angel died.", "protein_group": "V6LIK0"},
    {"text": "Save idea, Dave. Mind ends.", "protein_group": "A0A6A5BE73"},
    {"text": "Seal cell. Mass, flesh.", "protein_group": "A2AAJ9"},
    {"text": "Deaf Neil, sell deal.", "protein_group": "Q9QXS1"},
    {"text": "Alice gave Pete lean life.", "protein_group": "I7M9J2"},
    {"text": "Neal, stay. Miss past plan.", "protein_group": "P48415"},
    {"text": "Emma, tell. Task laden.", "protein_group": "Q92616"},
    {"text": "Deny reel. Wise wind, lead.", "protein_group": "A3KGU5"},
    # search-level prophecies — words pulled from across ALL proteins in one search, reordered to read.
    {"text": "Save teen, give life. Meet, feel, stay.",
     "search_id": "2258d7ad-f8d3-5043-96a0-b78bd70a2a71", "search_name": "PFC1-9"},
    {"text": "Same game. Save team. Keep self, tell.",
     "search_id": "4322178a-36f5-5b5d-b73c-19a2c9f7595d", "search_name": "Maribel-1-research"},
    {"text": "Want file. Send, keep, tell.",
     "search_id": "8316e5b3-f2bd-5613-bcf9-5debe72025af", "search_name": "JY_ReV_DB_REAL"},
]


def proteome_code() -> dict[str, Any]:
    """THE PROTEOME CODE 🔮 — AI-curated 'decoded transmissions' (the best hidden phrases + protein
    prophecies, hand-picked) plus the full auto-scan (delimp_proteome_code) as 'the raw signal', and
    a deterministic 'transmission of the week' rotating through the curated prophecies."""
    import datetime
    y, w, _ = datetime.date.today().isocalendar()

    key = f"proteome_code_{y}_{w}"
    hit = SLOW_CACHE.cached(key)
    if hit is not None:
        return hit

    def _p() -> tuple[dict[str, Any], bool]:
        # The CURATED set is unconditional (hardcoded) — it must always render, even if the dynamic
        # raw-signal scan errors on the live container. So build the curated payload first, then try
        # to enrich with the auto-scan; any failure there degrades to empty raw-signal, never blanks.
        # Returns (payload, raw_ok); we only CACHE when raw_ok, so a transient cold-start DB blip
        # returns the curated-only view but self-heals on the very next request (instead of caching
        # an empty raw signal for the whole 30-min TTL).
        out = {
            "available": True,
            "featured_phrases": _CURATED_PHRASES, "featured_prophecies": _CURATED_PROPHECIES,
            "transmission_of_week": _CURATED_PROPHECIES[(y * 100 + w) % len(_CURATED_PROPHECIES)],
            "phrases": [], "prophecies": [], "search_prophecies": [],
            "n_phrases": 0, "n_prophecies": 0, "n_search": 0, "week": w, "year": y,
        }
        raw_ok = False
        try:
            from . import wordhunt
            rows = query("SELECT kind, text, n_words, peptide, protein_group, search_id, words "
                         "FROM delimp_proteome_code", tables=["delimp_proteome_code"])

            # The machine 'prophecy' rows are a frequency-bag of content words from a whole
            # protein/search — they are inherently word-salad (no syntax), so we DON'T surface
            # them raw; the curated/hand-arranged transmissions above are the readable ones.
            # The raw signal we DO show is the genuinely-readable phrases only: a clean 2-word
            # English pair (both common words, >=4 letters) that actually reads, e.g. LIST DATA,
            # NAME SIGN, FEED NEED. This is the "filter the word salad" pass.
            def _reads(words):
                ws = [w for w in (words or []) if w]
                return (len(ws) == 2 and all(len(w) >= 4 for w in ws)
                        and all(wordhunt.is_common(w) for w in ws)
                        # drop phrases containing a hidden (spicy/red) word, e.g. DICK EVAL, WANK MEAL
                        and not any(wordhunt.is_hidden(w) for w in ws))

            phrases = [r for r in rows if r["kind"] == "phrase" and _reads(r.get("words"))]
            for r in phrases:
                r["sense"] = wordhunt.sense_score(r.get("words") or [])
            phrases.sort(key=lambda r: r["sense"])
            out.update({"phrases": phrases[:200], "prophecies": [], "search_prophecies": [],
                        "n_phrases": len(phrases), "n_prophecies": len(_CURATED_PROPHECIES),
                        "n_search": 0})
            raw_ok = True
        except Exception as e:  # noqa: BLE001 - raw-signal best-effort; curated already in `out`
            out["_raw_err"] = f"{type(e).__name__}: {e}"[:300]
        return out, raw_ok

    payload, raw_ok = _p()
    if raw_ok:
        SLOW_CACHE.put(key, payload)
    return payload


# ---------------------------------------------------------------------------
# Peptides showcase — a fact-filled tour of the corpus' peptides.
# PERFORMANCE: never a live GROUP BY over delimp_precursors (19M rows -> 30s
# timeout). Built entirely from the bounded precomputed matviews:
#   - delimp_mv_top_peptides (20k rows): superlatives + composition + words
#   - delimp_peptide_flyability (~383k, PK on stripped_seq, ORDER BY ... LIMIT
#     is index-fast): best/worst flyer extremes
# plus reuse of flyability_summary() and word_leaderboard(). The physico-chem
# stats are computed in-memory in Python over the bounded sequence list using
# peptide_physchem() — the same monoisotopic-mass / GRAVY math used on the
# peptide page. Long-cached (snapshot, not live).
# ---------------------------------------------------------------------------
def _peptides_showcase_pool(scan_n: int = 100000) -> list[dict[str, Any]]:
    """The bounded peptide pool the superlatives are computed over: the most-
    observed `scan_n` distinct peptides from delimp_mv_top_peptides (20k rows,
    fast). Each row already carries n_obs / n_runs / n_charges / has_im."""
    try:
        return query(
            "SELECT stripped_seq, n_obs, n_runs, n_charges, has_im "
            "FROM delimp_mv_top_peptides ORDER BY n_obs DESC LIMIT %s",
            (int(scan_n),), tables=["delimp_mv_top_peptides"],
        )
    except Exception:  # noqa: BLE001 - mv not built -> pg_stats MCV peptides (instant)
        mcv = estimate_value_distribution("delimp_precursors", "stripped_seq") or []
        mcv.sort(key=lambda m: -m["n"])
        return [{"stripped_seq": m["value"], "n_obs": m["n"], "n_runs": None,
                 "n_charges": None, "has_im": None} for m in mcv[:int(scan_n)]]


def _peptides_showcase_flyers() -> dict[str, Any]:
    """Best & worst predicted flyers from the precomputed flyability table.
    ORDER BY flyability ... LIMIT on a small (~383k) table is index/fast — never
    a full scan of delimp_precursors. Returns the continuous-score extremes."""
    cols = "stripped_seq, flyability, n_obs, mean_log2_intensity"
    try:
        best = query(
            f"SELECT {cols} FROM delimp_peptide_flyability "
            "WHERE flyability IS NOT NULL ORDER BY flyability DESC, n_obs DESC LIMIT 12",
            tables=["delimp_peptide_flyability"])
        worst = query(
            f"SELECT {cols} FROM delimp_peptide_flyability "
            "WHERE flyability IS NOT NULL ORDER BY flyability ASC, n_obs DESC LIMIT 12",
            tables=["delimp_peptide_flyability"])
    except Exception:  # noqa: BLE001 - table not built yet
        return {"best": [], "worst": []}
    return {"best": best or [], "worst": worst or []}


# ---------------------------------------------------------------------------
# INTERNAL (private deployment only) — collaborator / provenance browser.
# Reads delimp_search_provenance, which is ONLY in the allowlist when DELIMP_INTERNAL_MODE=1.
# Lets the core facility see "all searches for collaborator X" with real names + file locations.
# ---------------------------------------------------------------------------
def internal_collaborators() -> dict[str, Any]:
    """The private collaborator directory, keyed on the deterministic SERVICE-DIRECTORY customer
    folder (delimp_search_provenance.service_customer), merged to canonical + flagged via the curated
    map (collab/service_customer_aliases.json). This replaces the old grouping on `client`, which
    collapsed all 453 on-campus searches into a single generic "UC Davis" (the real lab lived in `pi`).

    Returns {collaborators: [...keep...], excluded: [...internal/standard...], n_internal_standard,
    n_unattributed_searches}. CoreOmics PI/institute is ADVISORY (confidence confirmed|suggested) and
    never overrides the folder name. `keep` is sorted by `last_run` (raw_files.acquisition_date,
    an ISO date or None — when work was ACQUIRED, not ingested) descending, undated last."""
    rows = query(
        """
        SELECT p.service_customer AS raw,
               COUNT(DISTINCT p.search_id) AS n_searches,
               COUNT(DISTINCT NULLIF(p.pi,'')) AS n_pis,
               COUNT(DISTINCT NULLIF(p.project,'')) AS n_projects,
               COUNT(DISTINCT p.search_id) FILTER (WHERE p.coreomics_submission_id IS NOT NULL
                                   OR p.sample_submission_id IS NOT NULL) AS n_lims_linked,
               MAX(p.service_campus) AS campus, MAX(p.service_source) AS source,
               MAX(rf.acquisition_date)::date AS last_run
        FROM delimp_search_provenance p
        LEFT JOIN search_raw_files srf ON srf.search_id = p.search_id
        LEFT JOIN raw_files rf ON rf.raw_path = srf.raw_path
        WHERE p.service_customer IS NOT NULL
        GROUP BY p.service_customer
        """,
        tables=["delimp_search_provenance", "search_raw_files", "raw_files"],
    )
    n_unattributed = query(
        "SELECT COUNT(*) FROM delimp_search_provenance WHERE service_customer IS NULL",
        tables=["delimp_search_provenance"], fetch="val") or 0

    merged: dict[str, dict[str, Any]] = {}
    for r in rows:
        info = collab.resolve(r["raw"])
        ck = collab._norm(info["canonical"])
        m = merged.get(ck)
        if m is None:
            m = merged[ck] = {"client": info["canonical"], "flag": info.get("flag", "keep"),
                              "campus": info.get("campus") or r["campus"], "scope": "customer",
                              "n_searches": 0, "n_pis": 0, "n_projects": 0, "n_lims_linked": 0,
                              "co_pi": None, "co_institute": None, "co_confidence": None,
                              "last_run": None, "_sources": set()}
        m["n_searches"] += r["n_searches"] or 0
        m["n_pis"] += r["n_pis"] or 0
        m["n_projects"] += r["n_projects"] or 0
        m["n_lims_linked"] += r["n_lims_linked"] or 0
        # A canonical collaborator can span several raw service_customer folders — take the MAX
        # acquisition date across all of them, not just the one from the last row merged in.
        m["last_run"] = max([x for x in (m.get("last_run"), r["last_run"]) if x], default=None)
        if r["source"]:
            m["_sources"].add(r["source"])
        co = info.get("coreomics")
        if co and not m["co_pi"]:
            m["co_pi"], m["co_institute"], m["co_confidence"] = (
                co.get("pi"), co.get("institute"), co.get("confidence"))

    for m in merged.values():
        m["source"] = ",".join(sorted(m.pop("_sources")))
    # Most recent acquisition first; collaborators with no dated raw file (no NULLIF-safe join hit)
    # sort LAST, not first — an undated collaborator must never sit above one acquired last week.
    keep = sorted((m for m in merged.values() if m["flag"] == "keep"),
                  key=lambda m: (m["last_run"] is not None, m["last_run"] or "", m["n_searches"]),
                  reverse=True)
    excluded = sorted((m for m in merged.values() if m["flag"] != "keep"),
                      key=lambda m: (-m["n_searches"], m["client"]))
    return {"collaborators": keep, "excluded": excluded,
            "n_internal_standard": len(excluded), "n_unattributed_searches": int(n_unattributed)}


def internal_labs_by_institution() -> dict[str, Any]:
    """PRIVATE: EVERY lab in the submission system that we have data for — analyzed in FRAN OR located
    on the share but not yet ingested (from the AI disk-match). Grouped by canonical institution (UC
    Davis spelling variants merged), deduped by PI, UC Davis labs annotated with college/department.
    Each lab carries a status (analyzed vs on-share/un-ingested) so core staff see the FULL customer
    base, not just what's in the corpus. Powers the 'Labs by institution' section; each lab clickable."""
    rows = query(
        """
        SELECT COALESCE(NULLIF(co.institute,''), '(institute not given)') AS institute,
               co.pi_first_name, co.pi_last_name,
               COUNT(DISTINCT co.submission_id) AS n_submissions,
               COUNT(DISTINCT p.search_id)      AS n_searches,
               COUNT(DISTINCT sd.submission_id) FILTER (WHERE sd.in_fran) AS n_analyzed_subs
        FROM coreomics_submissions_cache co
        LEFT JOIN delimp_search_provenance p ON p.coreomics_submission_id = co.submission_id
        LEFT JOIN delimp_submission_service_dir sd ON sd.submission_id = co.submission_id
        WHERE COALESCE(co.pi_last_name,'') <> ''
          AND (p.search_id IS NOT NULL OR sd.submission_id IS NOT NULL)
        GROUP BY 1, 2, 3
        """,
        tables=["coreomics_submissions_cache", "delimp_search_provenance", "delimp_submission_service_dir"],
    )
    overrides = _lab_institute_overrides()  # AI-researched institute for blank-institute labs
    insts: dict[str, dict[str, Any]] = {}
    for r in rows:
        pi = " ".join(x for x in (r.get("pi_first_name"), r.get("pi_last_name")) if x) or r.get("pi_last_name")
        raw_inst = r["institute"]
        # when CoreOmics gave no institute, fall back to the override map (keyed on the PI string) so
        # the lab lands under its real institution instead of "(institute not given)".
        if (not (raw_inst or "").strip()) or raw_inst == "(institute not given)":
            raw_inst = overrides.get((pi or "").strip().lower()) or raw_inst
        inst = collab.canonical_institute(raw_inst)
        bucket = insts.setdefault(inst, {"institute": inst, "labs": {}, "n_searches": 0})
        lab = bucket["labs"].setdefault(pi, {"pi": pi, "n_submissions": 0, "n_searches": 0,
                                             "n_analyzed": 0, "_raw": set()})
        lab["n_submissions"] += r["n_submissions"] or 0
        lab["n_searches"] += r["n_searches"] or 0
        lab["n_analyzed"] += r["n_analyzed_subs"] or 0
        lab["_raw"].add(r["institute"])
        bucket["n_searches"] += r["n_searches"] or 0
    out = []
    for b in insts.values():
        labs = []
        for lab in b["labs"].values():
            analyzed = lab["n_searches"] > 0 or lab["n_analyzed"] > 0
            entry = {"pi": lab["pi"], "n_submissions": lab["n_submissions"], "n_searches": lab["n_searches"],
                     "status": "analyzed" if analyzed else "on_share"}
            if b["institute"] == "UC Davis":
                college, dept = collab.uc_davis_affiliation(lab["_raw"])
                entry["college"], entry["department"] = college, dept
            labs.append(entry)
        # analyzed labs first (most searches), then un-ingested (most submissions)
        labs.sort(key=lambda l: (l["status"] != "analyzed", -l["n_searches"], -l["n_submissions"], l["pi"]))
        out.append({"institute": b["institute"], "labs": labs, "n_searches": b["n_searches"],
                    "n_labs": len(labs), "n_uningested": sum(1 for l in labs if l["status"] != "analyzed")})
    out.sort(key=lambda x: (-x["n_searches"], -x["n_labs"], x["institute"]))
    return {"n_institutions": len(out), "n_labs": sum(i["n_labs"] for i in out), "institutions": out}


def internal_collaborator_searches(client: str) -> dict[str, Any]:
    """All searches for one collaborator with REAL names, PI, project, report + raw-file paths,
    and LIMS links — for the private core-facility view."""
    c = (client or "").strip()
    # `c` is a CANONICAL collaborator name from the directory; map it back to the raw service_customer
    # folder value(s) the DB stores, and also match the legacy `client` column as a safety net.
    raws = collab.raws_for_canonical(c)
    cond = "(p.service_customer = ANY(%s) OR p.client = %s)"
    params = [raws, c]
    rows = query(
        f"""
        SELECT p.search_id, p.real_search_name, p.pi, p.project, p.scope, p.campus,
               p.report_path, p.n_raw_files, p.coreomics_submission_id, p.sample_submission_id,
               p.customer_contact, p.linkage_status, p.recorded_at,
               s.search_engine, s.n_precursors_total, s.n_proteins_total,
               -- CoreOmics submission identity (the authoritative LIMS link), when matched:
               co.pi_first_name, co.pi_last_name, co.submitter_first_name, co.submitter_last_name,
               co.institute AS co_institute, co.submitted_at::date AS co_submitted,
               co.num_samples AS co_num_samples, co.proteomics_type AS co_type, co.organism AS co_organism,
               (SELECT m.organism_name FROM search_raw_files srf
                  JOIN delimp_sample_metadata m ON m.raw_path = srf.raw_path
                 WHERE srf.search_id = p.search_id AND m.organism_name IS NOT NULL LIMIT 1) AS organism
        FROM delimp_search_provenance p
        LEFT JOIN delimp_searches s ON s.id = p.search_id
        LEFT JOIN coreomics_submissions_cache co ON co.submission_id = p.coreomics_submission_id
        WHERE {cond}
        ORDER BY p.recorded_at DESC NULLS LAST, p.real_search_name
        """,
        tuple(params),
        tables=["delimp_search_provenance", "delimp_searches", "search_raw_files",
                "delimp_sample_metadata", "coreomics_submissions_cache"],
    )
    return {"client": c, "n_searches": len(rows), "searches": rows}


def internal_missing_sample_info(q: str = "", limit: int = 25, offset: int = 0) -> dict[str, Any]:
    """PRIVATE: searches whose runs have no recorded tissue, most runs first, with the clues a person
    needs to look the answer up (lab, project, contact, submission, dates, example file names).

    "Missing" means tissue_name IS NULL. That includes microbes and other samples that have no tissue,
    and runs where the sources disagree, so a row here is a question, not an error. A run used by two
    searches is listed under both; `n_runs_missing` in the result counts each run once."""
    term = (q or "").strip()
    limit, offset = max(1, min(int(limit), 100)), max(0, int(offset))
    like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = query(
        """
        SELECT p.search_id, p.real_search_name, p.service_customer, p.client, p.pi, p.project,
               p.customer_contact, co.internal_id AS submission, co.pi_last_name, co.submitter_last_name,
               co.submitted_at::date AS submitted, g.n_runs, g.n_missing, g.example_files,
               g.first_run, g.last_run, g.organisms,
               COUNT(*) OVER () AS total_searches
        FROM (SELECT s.search_id, COUNT(*) AS n_runs,
                     COUNT(*) FILTER (WHERE m.tissue_name IS NULL) AS n_missing,
                     (array_agg(r.raw_basename ORDER BY r.raw_basename)
                        FILTER (WHERE m.tissue_name IS NULL))[1:8] AS example_files,
                     MIN(r.acquisition_date)::date AS first_run, MAX(r.acquisition_date)::date AS last_run,
                     array_remove(array_agg(DISTINCT m.organism_name), NULL) AS organisms
              FROM search_raw_files s
              LEFT JOIN raw_files r ON r.raw_path = s.raw_path
              LEFT JOIN delimp_sample_metadata m ON m.raw_path = s.raw_path
              GROUP BY s.search_id
              HAVING COUNT(*) FILTER (WHERE m.tissue_name IS NULL) > 0) g
        JOIN delimp_search_provenance p ON p.search_id = g.search_id
        LEFT JOIN coreomics_submissions_cache co ON co.submission_id = p.coreomics_submission_id
        WHERE %(term)s = '' OR concat_ws(' | ', p.real_search_name, p.service_customer, p.client, p.pi,
              p.project, p.customer_contact, co.internal_id, co.pi_last_name, co.submitter_last_name,
              array_to_string(g.example_files, ' ')) ILIKE %(like)s
        ORDER BY g.n_missing DESC, p.real_search_name, p.search_id
        LIMIT %(limit)s OFFSET %(offset)s
        """,
        {"term": term, "like": like, "limit": limit, "offset": offset},
        tables=["search_raw_files", "raw_files", "delimp_sample_metadata",
                "delimp_search_provenance", "coreomics_submissions_cache"],
        timeout_ms=20000) or []
    total = rows[0]["total_searches"] if rows else 0
    for r in rows:
        r.pop("total_searches", None)
    n_missing = query("SELECT COUNT(*) AS n FROM delimp_sample_metadata WHERE tissue_name IS NULL",
                      tables=["delimp_sample_metadata"], fetch="one", timeout_ms=8000) or {}
    return {"q": term, "n_runs_missing": n_missing.get("n"), "total_searches": total,
            "limit": limit, "offset": offset, "searches": rows}


def internal_people_search(q: str, limit: int = 80) -> dict[str, Any]:
    """PRIVATE: find searches by the PEOPLE / LIMS identity behind them — CoreOmics PI name,
    submitter name, submission number, institute — plus the provenance path-hint (client / pi /
    project / real search name). Powers the confidential search box's 'People / Submissions' tab.

    Matches against the linked CoreOmics submission when one exists, AND against the person
    resolved for unlinked searches (customer_contact, linkage_status='person:*'), so typing a PI's
    surname surfaces their data even where we couldn't pin an exact submission."""
    term = (q or "").strip()
    if len(term) < 2:
        return {"q": term, "total": 0, "rows": []}
    ref = normalize_submission_ref(term)          # '0123' -> 'PROT_0123', else None
    like = f"%{term}%"
    rows = query(
        """
        SELECT p.search_id, p.real_search_name, p.client, p.pi AS path_hint, p.project,
               p.coreomics_submission_id, p.customer_contact, p.linkage_status,
               co.pi_first_name, co.pi_last_name, co.submitter_first_name, co.submitter_last_name,
               co.institute AS co_institute, co.submitted_at::date AS co_submitted,
               co.num_samples AS co_num_samples,
               s.search_engine, s.n_precursors_total
        FROM delimp_search_provenance p
        LEFT JOIN coreomics_submissions_cache co ON co.submission_id = p.coreomics_submission_id
        LEFT JOIN delimp_searches s ON s.id = p.search_id
        WHERE co.pi_last_name ILIKE %(like)s OR co.pi_first_name ILIKE %(like)s
           OR co.submitter_last_name ILIKE %(like)s OR co.submitter_first_name ILIKE %(like)s
           OR co.institute ILIKE %(like)s OR p.coreomics_submission_id::text ILIKE %(like)s
           OR co.internal_id ILIKE %(like)s OR co.internal_id = %(ref)s
           OR p.customer_contact ILIKE %(like)s
           OR p.client ILIKE %(like)s OR p.pi ILIKE %(like)s OR p.project ILIKE %(like)s
           OR p.real_search_name ILIKE %(like)s
        ORDER BY (p.coreomics_submission_id IS NOT NULL) DESC, p.recorded_at DESC NULLS LAST,
                 p.real_search_name
        LIMIT %(limit)s
        """,
        {"like": like, "ref": ref, "limit": int(limit)},
        tables=["delimp_search_provenance", "coreomics_submissions_cache", "delimp_searches"],
    )
    subs = query(
        """
        SELECT co.submission_id, co.internal_id, co.institute,
               co.pi_first_name, co.pi_last_name,
               co.submitter_first_name, co.submitter_last_name,
               co.submitted_at::date AS co_submitted, co.num_samples AS co_num_samples
        FROM coreomics_submissions_cache co
        WHERE co.internal_id IS NOT NULL
          AND (co.internal_id ILIKE %(like)s OR co.internal_id = %(ref)s
               OR co.institute ILIKE %(like)s
               OR co.pi_last_name ILIKE %(like)s OR co.submitter_last_name ILIKE %(like)s)
        ORDER BY co.submitted_at DESC NULLS LAST
        LIMIT %(limit)s
        """,
        {"like": like, "ref": ref, "limit": int(limit)},
        tables=["coreomics_submissions_cache"],
    )
    have = {r.get("coreomics_submission_id") for r in rows}
    for s in subs:
        if s["submission_id"] not in have:          # do not duplicate a submission already listed
            s["kind"] = "submission"
            rows.append(s)
    for r in rows:
        r.setdefault("kind", "search")
    return {"q": term, "total": len(rows), "rows": rows}


_SUB_REF = re.compile(r"^\s*(?:prot[_-]?)?(\d{1,4})\s*$", re.I)


def normalize_submission_ref(ref: str) -> str | None:
    """'0123' / '123' / 'prot_0123' -> 'PROT_0123'. Anything else -> None.

    Submission numbers are what people actually have in hand — they appear on the folder
    (PROT_0123), in the CoreOmics UI and in conversation. The hex submission_id is the join key
    everywhere else and nobody quotes it. Note a hex id like '1ed8b74497e4' must NOT match: it can
    contain digits, and silently reading it as a number would resolve the wrong submission.

    The {1,4} digit cap above is a safety constraint, not a convenience. Every CoreOmics
    submission_id is exactly 12 lowercase hex characters (measured across all 4,488 rows on
    2026-09-08), and 14 of those 4,488 happen to be entirely numeric. A looser digit bound would
    silently accept one of those 12-digit hex ids as a submission number and resolve into the
    wrong customer's submission. Widening this bound requires re-checking that invariant first.
    """
    m = _SUB_REF.match(ref or "")
    return f"PROT_{int(m.group(1)):04d}" if m else None


def internal_submission(submission_id: str) -> dict[str, Any]:
    """PRIVATE: one CoreOmics submission (PI / submitter / institute / date / samples) plus EVERY
    FRAN search linked to it. Powers the submission-ID page. Returns {submission, searches:[...]}."""
    sid = (submission_id or "").strip()
    ref = normalize_submission_ref(sid)
    if ref:
        # internal_id is the human number; every other table joins on the hex submission_id.
        hit = query(
            "SELECT submission_id FROM coreomics_submissions_cache WHERE internal_id = %s",
            (ref,), tables=["coreomics_submissions_cache"])
        if hit:
            sid = hit[0]["submission_id"]
    sub_rows = query(
        """
        SELECT submission_id, pi_first_name, pi_last_name, submitter_first_name, submitter_last_name,
               institute, submitted_at::date AS submitted_at, num_samples, proteomics_type, organism
        FROM coreomics_submissions_cache WHERE submission_id::text = %s LIMIT 1
        """,
        (sid,), tables=["coreomics_submissions_cache"],
    )
    submission = sub_rows[0] if sub_rows else None
    samples = query(
        """SELECT unique_id, sample_name, condition_name
           FROM coreomics_samples_cache WHERE submission_id::text = %s ORDER BY sample_name""",
        (sid,), tables=["coreomics_samples_cache"],
    )
    searches = query(
        """
        SELECT p.search_id, p.real_search_name, p.client, p.pi AS path_hint, p.linkage_status,
               s.search_engine, s.n_precursors_total, s.n_proteins_total,
               (SELECT m.organism_name FROM search_raw_files srf
                  JOIN delimp_sample_metadata m ON m.raw_path = srf.raw_path
                 WHERE srf.search_id = p.search_id AND m.organism_name IS NOT NULL LIMIT 1) AS organism
        FROM delimp_search_provenance p
        LEFT JOIN delimp_searches s ON s.id = p.search_id
        WHERE p.coreomics_submission_id::text = %s
        ORDER BY p.recorded_at DESC NULLS LAST, p.real_search_name
        """,
        (sid,),
        tables=["delimp_search_provenance", "delimp_searches", "search_raw_files",
                "delimp_sample_metadata"],
    )
    # Service-directory location (from the AI disk-match) — where this submission's raw data lives on
    # the share, and whether it's analyzed in FRAN or still un-ingested.
    loc = query(
        """SELECT service_folder, service_folder_win, in_fran, run_count, match_confidence
           FROM delimp_submission_service_dir WHERE submission_id::text = %s LIMIT 1""",
        (sid,), tables=["delimp_submission_service_dir"])
    return {"submission_id": sid, "submission": submission,
            "samples": samples, "searches": searches, "n_searches": len(searches),
            "service_dir": (loc[0] if loc else None)}


def internal_submissions(q: str | None = None, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    """PRIVATE: every numbered CoreOmics submission, newest first, with what FRAN knows about it.

    Three states per row, and none of them is a blank cell: it has searches in FRAN; or its data is
    located on the share and not ingested; or we have no location for it at all. The third is
    common and honest — delimp_submission_service_dir was written once on 2026-06-24 and knows
    nothing after PROT_0724 — so the caller is also told when locations were last determined.
    """
    ref = normalize_submission_ref(q or "") if q else None
    like = f"%{(q or '').strip()}%"
    where, params = "", {"limit": int(limit), "offset": int(offset)}
    if q:
        where = """AND (co.internal_id ILIKE %(like)s OR co.internal_id = %(ref)s
                        OR co.institute ILIKE %(like)s OR co.pi_last_name ILIKE %(like)s
                        OR co.submitter_last_name ILIKE %(like)s
                        OR co.submitter_email ILIKE %(like)s)"""
        params.update({"like": like, "ref": ref})
    rows = query(
        f"""
        SELECT co.internal_id, co.submission_id, co.institute,
               NULLIF(TRIM(CONCAT_WS(' ', co.pi_first_name, co.pi_last_name)), '')        AS pi,
               NULLIF(TRIM(CONCAT_WS(' ', co.submitter_first_name, co.submitter_last_name)), '') AS submitter,
               co.num_samples, co.submitted_at::date AS submitted_at,
               (SELECT COUNT(*) FROM delimp_search_provenance p
                 WHERE p.coreomics_submission_id = co.submission_id)                       AS n_searches,
               sd.in_fran, sd.run_count, sd.service_folder, sd.service_folder_win
          FROM coreomics_submissions_cache co
          LEFT JOIN delimp_submission_service_dir sd ON sd.submission_id = co.submission_id
         WHERE co.internal_id IS NOT NULL {where}
         ORDER BY co.submitted_at DESC NULLS LAST, co.internal_id DESC
         LIMIT %(limit)s OFFSET %(offset)s
        """,
        params,
        tables=["coreomics_submissions_cache", "delimp_search_provenance",
                "delimp_submission_service_dir"],
    )
    total = query(
        f"""SELECT COUNT(*) FROM coreomics_submissions_cache co
             WHERE co.internal_id IS NOT NULL {where}""",
        params, tables=["coreomics_submissions_cache"], fetch="val") or 0
    with_searches = query(
        f"""SELECT COUNT(*) FROM coreomics_submissions_cache co
             WHERE co.internal_id IS NOT NULL
               AND EXISTS (SELECT 1 FROM delimp_search_provenance p
                            WHERE p.coreomics_submission_id = co.submission_id) {where}""",
        params, tables=["coreomics_submissions_cache", "delimp_search_provenance"],
        fetch="val") or 0
    as_of = query("SELECT MAX(matched_at)::date AS d FROM delimp_submission_service_dir",
                  tables=["delimp_submission_service_dir"])
    return {"submissions": rows, "total": int(total),
            # Corpus-wide under the SAME filter, not a count of the returned page. `total` beside it
            # is corpus-wide, so a page-scoped sibling in the same dict reads as "0 of 790 have
            # searches" at the default limit of 100 when the real answer is 160.
            "n_with_searches": with_searches,
            "locations_as_of": (as_of[0]["d"] if as_of else None)}


_LAB_STOP = {"lab", "laboratory", "the", "dr", "prof", "mr", "ms", "mrs", "group", "core",
             "university", "california", "department", "institute", "center", "centre"}


def internal_lab(pi: str) -> dict[str, Any]:
    """PRIVATE: a lab page keyed on a PI name — every CoreOmics submission for that PI plus every
    FRAN search behind them (submission-linked OR person-resolved). Drill path: people-search ->
    lab -> submission -> search.

    CoreOmics pi_last_name is messy ("Dr. Smith Lab", full lab strings), so we match on the
    identity TOKENS of the passed name (alpha tokens >=4 chars, minus stopwords) as substrings of
    pi_last_name / submitter_last_name / customer_contact / provenance pi-hint — not exact equality."""
    name = (pi or "").strip()
    toks = [t for t in re.findall(r"[A-Za-z]{4,}", name.lower()) if t not in _LAB_STOP]
    if not toks:
        return {"pi": name, "surname": name, "institutes": [], "n_submissions": 0,
                "submissions": [], "n_searches": 0, "searches": []}
    # Match ALL name tokens (AND) against the person's FULL name (first + last) — NOT any-token OR on
    # last_name, which made "Maria Marco" match every PI/submitter named Maria. A submission belongs to
    # this lab if every token appears in the PI's full name OR in the submitter's full name.
    # WORD-BOUNDARY match on the PI's full name ONLY. Two prior bugs this fixes: (a) substring
    # matching made "Chen" hit "Muchena"/"Feschenko"; (b) OR-ing the submitter's full name pulled a
    # lab's SUBMITTER (who submits for several PIs) onto the wrong PI's page — rendering one PI's
    # CONFIDENTIAL data under another's name. \m..\M are Postgres regex word boundaries; toks are
    # alpha-only (>=4 chars) so they need no regex escaping.
    _pi_full = "lower(concat_ws(' ', pi_first_name, pi_last_name))"
    sub_or = " AND ".join(f"{_pi_full} ~ %(t{i})s" for i in range(len(toks)))
    params = {f"t{i}": r"\m" + t + r"\M" for i, t in enumerate(toks)}
    submissions = query(
        f"""
        SELECT submission_id, pi_first_name, pi_last_name, submitter_first_name, submitter_last_name,
               institute, submitted_at::date AS submitted_at, num_samples, proteomics_type, organism,
               description, sample_prep, prot_or_pep, mass_spec_wanted, dia, tmt
        FROM coreomics_submissions_cache
        WHERE {sub_or}
        ORDER BY submitted_at DESC NULLS LAST
        """,
        params, tables=["coreomics_submissions_cache"],
    )
    _hint = "lower(concat_ws(' ', p.customer_contact, p.pi))"
    s_or = "(" + " AND ".join(f"{_hint} ~ %(t{i})s" for i in range(len(toks))) + ")"
    searches = query(
        f"""
        SELECT p.search_id, p.real_search_name, p.client, p.pi AS path_hint,
               p.coreomics_submission_id, p.customer_contact, p.linkage_status,
               s.search_engine, s.n_precursors_total, s.n_proteins_total,
               (SELECT m.organism_name FROM search_raw_files srf
                  JOIN delimp_sample_metadata m ON m.raw_path = srf.raw_path
                 WHERE srf.search_id = p.search_id AND m.organism_name IS NOT NULL LIMIT 1) AS organism
        FROM delimp_search_provenance p
        LEFT JOIN delimp_searches s ON s.id = p.search_id
        WHERE p.coreomics_submission_id IN (
                SELECT submission_id FROM coreomics_submissions_cache WHERE {sub_or})
           OR {s_or}
        ORDER BY p.recorded_at DESC NULLS LAST, p.real_search_name
        """,
        params,
        tables=["delimp_search_provenance", "delimp_searches", "coreomics_submissions_cache",
                "search_raw_files", "delimp_sample_metadata"],
    )
    # Attach per-submission DATA-LOCATION status (the AI disk-match): is the data analyzed in FRAN,
    # sitting un-ingested on the share, or not located? Makes this a complete customer page.
    sub_ids = [s["submission_id"] for s in submissions]
    if sub_ids:
        sd = {r["submission_id"]: r for r in query(
            """SELECT submission_id, service_folder, service_folder_win, in_fran, run_count, match_confidence
               FROM delimp_submission_service_dir WHERE submission_id = ANY(%(ids)s)""",
            {"ids": sub_ids}, tables=["delimp_submission_service_dir"])}
        # SINGLE definition of "analyzed": the data is in FRAN. A linked provenance search PROVES that
        # regardless of the disk-match's in_fran flag (which can lag — it's folder-matched, not
        # search-derived). This matches the institution page (n_searches>0 OR in_fran) so the same
        # submission can't read "analyzed" there and "on_share" here. (bug-logic #6)
        linked = {str(x.get("coreomics_submission_id")) for x in searches if x.get("coreomics_submission_id")}
        for s in submissions:
            d = sd.get(s["submission_id"])
            if d:
                s["service_folder"] = d["service_folder"]
                s["service_folder_win"] = d["service_folder_win"]
                s["run_count"] = d["run_count"]
                s["match_confidence"] = d["match_confidence"]
            if str(s["submission_id"]) in linked or (d and d["in_fran"]):
                s["data_status"] = "analyzed"
            elif d:
                s["data_status"] = "on_share"
            else:
                s["data_status"] = "not_located"
    n_analyzed = sum(1 for s in submissions if s.get("data_status") == "analyzed")
    n_on_share = sum(1 for s in submissions if s.get("data_status") == "on_share")
    institutes = sorted({s["institute"] for s in submissions if s.get("institute")})
    pi_full = name
    for s in submissions:
        if s.get("pi_last_name"):
            pi_full = " ".join(x for x in (s.get("pi_first_name"), s.get("pi_last_name")) if x)
            break

    # ── Lab SEARCH STATS (for core-facility staff): most-identified proteins across this lab's
    # searches, organisms studied, engines used, totals, date span. ───────────────────────────────
    search_ids = [s["search_id"] for s in searches]
    top_proteins = []
    if search_ids:
        try:
            top_proteins = query(
                # cast the PARAM array to uuid[] (NOT the column to text) so the search_id index is used
                # — the ::text form forced a full scan of delimp_proteins (~33s vs ~0.2s).
                """SELECT COALESCE(NULLIF(gene,''), protein_group) AS protein,
                          COUNT(DISTINCT search_id) AS n_searches
                   FROM delimp_proteins
                   WHERE search_id = ANY(%(sids)s::uuid[]) AND is_contaminant IS NOT TRUE
                     AND COALESCE(NULLIF(gene,''), protein_group) IS NOT NULL
                   GROUP BY 1 ORDER BY n_searches DESC, protein LIMIT 15""",
                {"sids": search_ids}, tables=["delimp_proteins"])
        except Exception:  # noqa: BLE001 — stats are best-effort; never break the page
            top_proteins = []
    dates = [s["submitted_at"] for s in submissions if s.get("submitted_at")]
    stats = {
        "top_proteins": top_proteins,
        "organisms": sorted({s["organism"] for s in searches if s.get("organism")}),
        "engines": sorted({s["search_engine"] for s in searches if s.get("search_engine")}),
        "total_precursors": sum(s.get("n_precursors_total") or 0 for s in searches),
        "total_proteins": sum(s.get("n_proteins_total") or 0 for s in searches),
        "first_submission": str(min(dates)) if dates else None,
        "last_submission": str(max(dates)) if dates else None,
    }
    # ── External PI PROFILE (grants / lab website / photo), pre-fetched into delimp_pi_profile by the
    # enrichment pipeline. Shown when present; absent until enrichment runs (page never blocks on it).
    profile = None
    try:
        prof = query(
            """SELECT pi_name, institute, lab_url, photo_url, research_blurb, grants_json, updated_at
               FROM delimp_pi_profile WHERE lower(pi_name) = lower(%(pi)s) LIMIT 1""",
            {"pi": pi_full}, tables=["delimp_pi_profile"])
        if prof:
            profile = prof[0]
    except Exception:  # noqa: BLE001
        profile = None

    return {"pi": pi_full, "surname": toks[-1], "institutes": institutes,
            "n_submissions": len(submissions), "submissions": submissions,
            "n_searches": len(searches), "searches": searches,
            "n_analyzed": n_analyzed, "n_on_share": n_on_share,
            "stats": stats, "profile": profile}


# ── Tiered portal: lab-user (PI / submitter) scoping ──────────────────────────────────────────────
def submissions_for_email(email: str) -> list[str]:
    """The CoreOmics submission_ids a logged-in user is entitled to as a LAB user — where their login
    email is the submission's pi_email OR submitter_email (case-insensitive). [] = not a lab user.
    Runs `elevated` (a FIXED, parameterized query) because it's called at AUTH time, before the
    request's own scope is set. Briefly cached; only matches (truthy) cache, so it stays fresh as new
    submissions arrive."""
    em = (email or "").strip().lower()
    if "@" not in em:
        return []
    key = f"subs_for_email::{em}"
    hit = CACHE.cached(key)
    if hit is not None:
        return hit
    with elevated():
        rows = query(
            """SELECT submission_id FROM coreomics_submissions_cache
               WHERE lower(pi_email) = %(e)s OR lower(submitter_email) = %(e)s""",
            {"e": em}, tables=["coreomics_submissions_cache"],
        )
    subs = sorted({r["submission_id"] for r in rows if r.get("submission_id")})
    CACHE.put(key, subs)
    return subs


def search_submission_id(search_id):
    """The CoreOmics submission_id a search belongs to (for the lab-user export ownership check), or
    None. Reads delimp_search_provenance (internal table — only reachable on an internal request)."""
    rows = query("SELECT coreomics_submission_id FROM delimp_search_provenance WHERE search_id = %s LIMIT 1",
                 (search_id,), tables=["delimp_search_provenance"])
    return rows[0]["coreomics_submission_id"] if rows else None


def my_data(submission_ids) -> dict[str, Any]:
    """A LAB user's OWN data: their CoreOmics submissions + every FRAN search linked to them, with REAL
    names/paths (their own data — authorized). STRICTLY scoped to submission_ids; reads nothing else.
    The caller (main) must only pass the scope's own submission_ids."""
    ids = sorted({s for s in (submission_ids or []) if s})
    if not ids:
        return {"n_submissions": 0, "submissions": [], "n_searches": 0, "searches": []}
    submissions = query(
        """SELECT submission_id, pi_first_name, pi_last_name, submitter_first_name, submitter_last_name,
                  pi_email, submitter_email, institute, submitted_at::date AS submitted_at,
                  num_samples, proteomics_type, organism, status, description
           FROM coreomics_submissions_cache WHERE submission_id = ANY(%(ids)s)
           ORDER BY submitted_at DESC NULLS LAST""",
        {"ids": ids}, tables=["coreomics_submissions_cache"],
    )
    searches = query(
        """SELECT p.search_id, p.real_search_name, p.project, p.coreomics_submission_id,
                  p.report_path, p.n_raw_files, p.recorded_at,
                  s.search_engine, s.n_precursors_total, s.n_proteins_total
           FROM delimp_search_provenance p
           LEFT JOIN delimp_searches s ON s.id = p.search_id
           WHERE p.coreomics_submission_id = ANY(%(ids)s)
           ORDER BY p.recorded_at DESC NULLS LAST, p.real_search_name""",
        {"ids": ids},
        tables=["delimp_search_provenance", "delimp_searches"],
    )
    return {"n_submissions": len(submissions), "submissions": submissions,
            "n_searches": len(searches), "searches": searches}


def _peptides_showcase_distributions() -> dict[str, Any]:
    """Precursor m/z + ion-mobility (1/K0) distributions for the peptides page, binned server-side
    over the precomputed 20k-row delimp_mv_im_scatter sample (rt/irt/im/charge/precursor_mz) — cheap,
    never a live scan of delimp_precursors. Returns histograms [{x: bin_center, n}]. IM is only
    populated for timsTOF runs, so the IM chart reflects the ion-mobility subset (labeled as such)."""
    def _hist(col, lo, hi, nbins, where=""):
        try:
            rows = query(
                f"""SELECT width_bucket({col}, %s, %s, %s) AS b, COUNT(*) AS n
                    FROM delimp_mv_im_scatter
                    WHERE {col} IS NOT NULL {where}
                    GROUP BY b ORDER BY b""",
                (lo, hi, nbins), tables=["delimp_mv_im_scatter"])
        except Exception:  # noqa: BLE001 - mv not built
            return []
        w = (hi - lo) / nbins
        # bucket 0 = below lo, nbins+1 = above hi; clamp into the visible range
        out = []
        for r in rows:
            b = int(r["b"])
            if b < 1 or b > nbins:
                continue
            out.append({"x": round(lo + (b - 0.5) * w, 3), "n": int(r["n"])})
        return out
    return {
        "mz": _hist("precursor_mz", 300.0, 1300.0, 50),
        "im": _hist("im", 0.6, 1.7, 50, where="AND im > 0.3"),
    }


def _is_palindrome(seq: str) -> bool:
    return len(seq) >= 4 and seq == seq[::-1]


def _superlatives_from_pool(pool: list[dict[str, Any]]) -> dict[str, Any]:
    """The POOL-dependent half of the peptides showcase: physico-chemical / composition / fun
    superlatives + hero aggregates over whatever peptide pool is passed. Pure compute (the only DB
    call is via the pool the caller supplies). The app runs this over the top-100k matview live;
    scripts/peptides_survey_all.py runs it over EVERY peptide seen >=2x and stores the result as a
    snapshot (delimp_peptide_superlatives_snapshot) so the page can survey the whole corpus cheaply."""
    if True:
        # enrich each pooled peptide with computed physico-chem (no DB, pure fn)
        enriched: list[dict[str, Any]] = []
        for r in pool:
            seq = (r.get("stripped_seq") or "").strip().upper()
            if not seq or not seq.isalpha():
                continue
            pc = peptide_physchem(seq)
            if not pc.get("valid"):
                continue
            enriched.append({
                "stripped_seq": seq,
                "n_obs": r.get("n_obs"), "n_runs": r.get("n_runs"),
                "n_charges": r.get("n_charges"), "has_im": r.get("has_im"),
                "length": pc["length"], "mass": pc["monoisotopic_mass"],
                "gravy": pc["gravy"], "counts": pc["counts"],
                "c_terminus": pc["c_terminus"], "tryptic": pc["tryptic"],
            })

        if not enriched:
            return {"available": False, "pool_size": 0}

        n = len(enriched)
        # --- hero aggregates over the pool ---
        lengths = [p["length"] for p in enriched]
        masses = [p["mass"] for p in enriched]
        gravies = [p["gravy"] for p in enriched]
        n_tryptic = sum(1 for p in enriched if p["tryptic"])
        n_palindrome = sum(1 for p in enriched if _is_palindrome(p["stripped_seq"]))

        def _slim(p: dict[str, Any], extra: dict[str, Any] | None = None) -> dict[str, Any]:
            base = {"stripped_seq": p["stripped_seq"], "length": p["length"],
                    "mass": p["mass"], "n_obs": p["n_obs"], "n_runs": p["n_runs"]}
            return {**base, **(extra or {})}

        def _top(key, n_top=8, reverse=True):
            return [_slim(p, {"value": key(p)}) for p in
                    sorted(enriched, key=key, reverse=reverse)[:n_top]]

        # composition fraction helper: count of one residue / length
        def _frac(res):
            return lambda p: (p["counts"].get(res, 0) / p["length"]) if p["length"] else 0.0

        # superlatives (each entry: list of peptides + the metric "value")
        superlatives = {
            "longest": _top(lambda p: p["length"]),
            "heaviest": _top(lambda p: p["mass"]),
            "most_observed": _top(lambda p: (p["n_obs"] or 0)),
            "most_runs": _top(lambda p: (p["n_runs"] or 0)),
            "most_charges": _top(lambda p: (p["n_charges"] or 0)),
            "most_hydrophobic": _top(lambda p: p["gravy"]),
            "most_hydrophilic": _top(lambda p: p["gravy"], reverse=False),
            # composition oddities — fraction of the sequence that is one residue
            "most_cys": _top(_frac("C")),
            "most_trp": _top(_frac("W")),
            "most_pro": _top(_frac("P")),
            "most_his": _top(_frac("H")),
            "most_met": _top(_frac("M")),
        }
        # composition cards only make sense for peptides that contain the residue
        for key in ("most_cys", "most_trp", "most_pro", "most_his", "most_met"):
            superlatives[key] = [s for s in superlatives[key] if s["value"] > 0]

        # palindromes (rare + delightful) — shortest first so they're readable
        palindromes = sorted(
            [_slim(p) for p in enriched if _is_palindrome(p["stripped_seq"])],
            key=lambda p: (p["length"], -(p["n_obs"] or 0)))[:16]

        # "low-alphabet" peptides — built from very few distinct amino acids
        low_alpha = sorted(
            [_slim(p, {"value": len(set(p["stripped_seq"]))})
             for p in enriched if p["length"] >= 6 and len(set(p["stripped_seq"])) <= 4],
            key=lambda p: (p["value"], -p["length"]))[:12]

        # length histogram (over the pool, for a Chart.js bar)
        from collections import Counter
        lc = Counter(lengths)
        length_hist = [{"length": L, "n": lc[L]} for L in sorted(lc)]

        return {
            "available": True,
            "pool_size": n,
            "hero": {
                "n_peptides": n,
                "mean_length": round(sum(lengths) / n, 1),
                "min_length": min(lengths), "max_length": max(lengths),
                "mean_mass": round(sum(masses) / n, 1),
                "mean_gravy": round(sum(gravies) / n, 3),
                "pct_tryptic": round(100 * n_tryptic / n, 1),
                "n_palindrome": n_palindrome,
            },
            "superlatives": superlatives,
            "palindromes": palindromes,
            "low_alphabet": low_alpha,
            "length_hist": length_hist,
            # detection-frequency (long-tail) histogram over THIS pool's n_obs (the batch overrides
            # this with the all-peptides version so singletons show). log2 buckets: 1, 2-3, 4-7, ...
            "obs_histogram": obs_histogram([p["n_obs"] for p in enriched]),
        }


def obs_histogram(n_obs_values: list) -> list[dict[str, Any]]:
    """Long-tail histogram of 'how many times a peptide is seen': log2 buckets [1],[2-3],[4-7],...
    Each entry {label, lo, hi, n_peptides}. Showing the steep drop-off from 1-hit-wonders is the point."""
    from collections import Counter
    buckets: Counter = Counter()
    for v in n_obs_values:
        v = int(v or 0)
        if v < 1:
            continue
        b = v.bit_length() - 1            # floor(log2(v)): 1->0, 2..3->1, 4..7->2, ...
        buckets[b] += 1
    out = []
    for b in sorted(buckets):
        lo, hi = 2 ** b, 2 ** (b + 1) - 1
        out.append({"label": (str(lo) if lo == hi else f"{lo}–{hi}"),
                    "lo": lo, "hi": hi, "n_peptides": buckets[b]})
    return out


def _peptide_superlatives_snapshot() -> dict[str, Any] | None:
    """Read the precomputed all-peptides (>=2x) superlatives snapshot, if scripts/peptides_survey_all.py
    has built it. Returns the stored payload dict (jsonb) or None."""
    try:
        row = query("SELECT payload FROM delimp_peptide_superlatives_snapshot ORDER BY computed_at DESC "
                    "LIMIT 1", tables=["delimp_peptide_superlatives_snapshot"], fetch="one")
        return row["payload"] if row and row.get("payload") else None
    except Exception:  # noqa: BLE001 - table not built yet
        return None


def peptides_showcase() -> dict[str, Any]:
    """Everything the Peptides showcase page renders, in one cached payload. The pool-dependent half
    (hero + superlatives + histograms) comes from the all-peptides snapshot when available (surveys
    the WHOLE corpus), else a live scan of the top-100k matview. The corpus-wide parts (m/z & IM
    distributions, flyability extremes, hidden-words hunt) are added live (cheap, their own sources)."""
    def _p() -> dict[str, Any]:
        snap = _peptide_superlatives_snapshot()
        core = snap or _superlatives_from_pool(_peptides_showcase_pool())
        if not core.get("available"):
            return {"available": False, "pool_size": 0}
        # describe what was surveyed: the snapshot = every peptide seen >=2x; the live fallback = top-100k
        if not core.get("survey_scope"):
            core["survey_scope"] = ("every peptide seen ≥2× across the corpus" if snap
                                    else "the 100,000 most-observed peptides (the full ≥2× survey is still building)")
        return {
            **core,
            "distributions": _peptides_showcase_distributions(),
            "flyers": _peptides_showcase_flyers(),
            "flyability_summary": flyability_summary(),
            "words": (word_leaderboard() or [])[:1000],  # full dictionary hunt — buttons page through these
        }

    return SLOW_CACHE.get_or_set("peptides_showcase", _p)


def protein_coverage_peptides(protein_group: str, limit: int = 4000,
                              search_id: str | None = None) -> dict[str, Any]:
    """Candidate observed peptides for a protein group (coverage map). CACHED: api_protein and
    api_protein_coverage BOTH call this for the same page, and a re-load re-calls it — caching means
    one successful scan serves all of them (consistent: no more 'map shows 83 but table shows 0' when
    one of the parallel calls times out). A failed/empty scan returns falsy -> NOT cached (get_or_set
    skips falsy) -> retried next time, so a transient timeout doesn't stick.

    With search_id, each peptide gains "here": whether THIS search saw it. Without it the return is
    unchanged, so every existing caller is untouched. The cache key includes the scope; sharing one
    key between scoped and unscoped calls would serve one shape to a caller expecting the other.

    A degraded scoped result (the corpus scan succeeded but the "here" lookup itself failed) comes
    back with peptides but no "here" keys, plus scope_unavailable=True, and is deliberately NOT
    cached — same reasoning as the falsy-result case below: a transient failure on that one
    statement shouldn't stick for the whole TTL when the very next request might just work. (Manual
    cached()/put() rather than get_or_set because get_or_set can only decide "cache" vs "don't" from
    truthiness, and this result must be truthy — it carries real peptides — while still not caching.)

    Same rule for sites_unavailable=True (fix round 1, MAJOR #5): a failed sites aggregate must not
    be cached as "no modifications", or a transient stall sticks for the whole TTL and every viewer
    in that window sees a clean-looking unmodified protein that was really just a timeout.
    """
    pg = (protein_group or "").strip()
    key = f"covpep_{pg}" if not search_id else f"covpep_{pg}_{search_id}"
    hit = CACHE.cached(key)
    if hit is not None:
        return hit
    result = _protein_coverage_peptides(pg, limit, search_id)
    if (result and not result.get("scope_unavailable") and not result.get("sites_unavailable")
            and not result.get("corpus_unavailable")):
        CACHE.put(key, result)
    # A FAILED scan (result is None) is distinguishable from a genuinely empty one: scan_failed.
    # Without it the route rendered a timeout as "0 peptides, 0% coverage".
    return result or {"gene": None, "peptides": [], "sites": [], "scan_failed": True}


def _protein_coverage_peptides(pg: str, limit: int, search_id: str | None = None) -> dict[str, Any] | None:
    gene = None
    if search_id:
        # SEARCH-SCOPED FIRST (0.2 s on the heaviest histone). The unscoped lookup below is a
        # corpus-wide scan of delimp_proteins by protein_group that measured 8.2 s for P62805
        # (H4C1) -- over its own 6 s timeout, so the gene silently came back None for exactly the
        # abundant proteins a search page's heatmap ranks first.
        try:
            gene = query(
                "SELECT MAX(gene) AS gene FROM delimp_proteins WHERE protein_group = %s AND search_id = %s",
                (pg, search_id), tables=["delimp_proteins"], fetch="val", timeout_ms=6000,
            )
        except Exception:  # noqa: BLE001
            gene = None
    if not gene:
        try:  # live table under ingestion load -> tight timeout, degrade to no gene rather than 503
            gene = query(
                "SELECT MAX(gene) AS gene FROM delimp_proteins WHERE protein_group = %s",
                (pg,), tables=["delimp_proteins"], fetch="val", timeout_ms=6000,
            )
        except Exception:  # noqa: BLE001
            gene = None
    # EXACT: delimp_precursors.protein_group, indexed by idx_prec_protein_group (2026-07-30).
    #
    # This replaced a co-observation HEURISTIC that was biased by abundance. That version took 8
    # arbitrary runs of however many reported the protein, collected every peptide co-observed in
    # them, kept the top 4,000 by frequency, and only then mapped onto the canonical sequence. For
    # P61278 (SST, 116 aa) those 8 runs held 123,432 distinct peptides and SST's own three ranked
    # 8,065 / 21,541 / 72,197 — truncated before the mapping step, so the page reported
    # "0 observed peptides" for a protein with 224 precursors across 164 runs. It worked for abundant
    # proteins and silently returned 0 for low-abundance ones, which is indistinguishable from "not
    # observed".
    #
    # The heuristic existed because the code believed there was no precursor->protein link. There
    # was: the column existed and was 100% populated, it just had no index, so the exact filter
    # seq-scanned 416M rows and timed out. With the index the same lookup is ~0.2 s.
    # PRECOMPUTED FIRST. delimp_protein_peptides holds this exact aggregate for every protein group,
    # rebuilt offline (ingest/refresh_protein_peptides.py). The live query below is 0.3 s for an
    # ordinary protein but 79 s for albumin (1.26M precursors) and 22 s for haemoglobin beta: past
    # the 25 s cap, so the most-searched proteins waited 25 s and then rendered "0 peptides",
    # uncached, for every visitor. A group the table does not hold (ingested since the last rebuild,
    # or the table not built yet -- query() raises on a missing relation) falls through to the live
    # query. Counts for a group that IS held can lag the live table by one rebuild interval.
    try:
        peps = query(
            """
            SELECT stripped_seq, n_precursors, n_charges, n_runs, best_q_value, has_im
              FROM delimp_protein_peptides
             WHERE md5(protein_group) = md5(%s) AND protein_group = %s
             ORDER BY n_precursors DESC
             LIMIT %s
            """,
            (pg, pg, min(int(limit), 8000)),
            tables=["delimp_protein_peptides"],
            timeout_ms=5000,
        )
    except Exception:  # noqa: BLE001 - no table yet, or a stall: use the live query
        peps = []
    ok = bool(peps)
    if not ok:
        try:
            peps = query(
                """
                SELECT stripped_seq,
                       COUNT(*)                 AS n_precursors,
                       COUNT(DISTINCT charge)   AS n_charges,
                       COUNT(DISTINCT raw_path) AS n_runs,
                       MIN(q_value)             AS best_q_value,
                       bool_or(im IS NOT NULL)  AS has_im
                FROM delimp_precursors
                WHERE protein_group = %s
                GROUP BY stripped_seq
                ORDER BY n_precursors DESC
                LIMIT %s
                """,
                (pg, min(int(limit), 8000)),
                tables=["delimp_precursors"],
                # 25s, not 10-15s: the exact query is ~0.05s for a normal protein but 12.2s for the
                # worst contaminant (Cont_P02769, 340 peptides / 538,794 precursors). The result is
                # cached, so this is paid once per TTL, and a correct slow answer beats a fast wrong one.
                timeout_ms=25000,
            )
            ok = True
        except Exception:  # noqa: BLE001 - degrade to "coverage unavailable" rather than 503
            peps, ok = [], False
    # Distinguish FAILED from GENUINELY EMPTY, which the previous version could not.
    #
    # Under the old co-observation heuristic, empty always meant "the scan timed out", because any
    # corpus protein has *co-observed* precursors — so empty was treated as failure and deliberately
    # not cached. The exact filter changes that: a protein group with no precursors assigned to it is
    # now a correct, cacheable answer, and treating it as failure would re-run the query on every
    # page load forever. So gate on whether the query SUCCEEDED, not on whether it returned rows.
    corpus_unavailable = False
    if not ok and search_id:
        # THE CORPUS SCAN TIMED OUT; THE SEARCH-SCOPED ONE DOES NOT. Measured 2026-11-16 on P62805
        # (histone H4, 248,655 corpus precursors): the corpus-wide GROUP BY needs ~26 s of heap
        # reads against the 25 s cap above, while the same predicate plus search_id takes 0.3 s.
        # The old code returned None here and the route rendered "0 peptides, 0%" for the #1 most
        # abundant protein of the very search being viewed -- a failure presented as a measurement.
        # Fall back to this search's own peptides (every one is "here"), and flag the result so the
        # UI says the corpus comparison is missing and the wrapper does not cache it.
        try:
            here_only = query(
                """SELECT stripped_seq,
                          COUNT(*)                 AS here_n_precursors,
                          COUNT(DISTINCT raw_path) AS here_n_runs,
                          COUNT(DISTINCT charge)   AS here_n_charges,
                          MIN(q_value)             AS here_best_q_value
                     FROM delimp_precursors
                    WHERE protein_group=%s AND search_id=%s
                    GROUP BY stripped_seq
                    ORDER BY here_n_precursors DESC""",
                (pg, search_id), tables=["delimp_precursors"], timeout_ms=15000)
            peps = [dict(r, here=True) for r in here_only]
            ok = True
            corpus_unavailable = True
        except Exception:  # noqa: BLE001
            pass
    if not ok:
        return None            # falsy -> not cached by get_or_set -> retried next request
    result = {"gene": gene, "peptides": peps}
    if corpus_unavailable:
        result["corpus_unavailable"] = True
    if search_id and peps and not corpus_unavailable:
        try:
            # One extra indexed lookup, not a re-derivation: idx_prec_protein_group covers this too.
            # GROUP BY (not SELECT DISTINCT) so the UI can show a real this-experiment vs corpus
            # comparison ("found in 187 of your runs; the corpus has seen it in 900") instead of a
            # bare found/not-found flag next to corpus-only numbers — a boolean next to four corpus
            # aggregates isn't a comparison. Same WHERE clause as before, so the membership test
            # ("stripped_seq = ANY") that decides "here" is unchanged; this only widens what's
            # SELECTed for the matched rows. The substring "stripped_seq = ANY" must stay in this
            # SQL text verbatim -- tests/test_coverage_scope.py's degrade test keys off it to
            # simulate a failure of only this lookup, not its siblings.
            here_rows = query(
                """SELECT stripped_seq,
                          COUNT(*)                 AS n_precursors,
                          COUNT(DISTINCT raw_path) AS n_runs,
                          COUNT(DISTINCT charge)   AS n_charges,
                          MIN(q_value)             AS best_q_value
                     FROM delimp_precursors
                    WHERE protein_group=%s AND search_id=%s AND stripped_seq = ANY(%s)
                    GROUP BY stripped_seq""",
                (pg, search_id, [p["stripped_seq"] for p in peps]),
                tables=["delimp_precursors"],
                timeout_ms=10000,
            )
            here_map = {r["stripped_seq"]: r for r in here_rows}
            for p in peps:
                hr = here_map.get(p["stripped_seq"])
                p["here"] = hr is not None
                if hr is not None:
                    # Only set on a hit -- a peptide NOT found here gets no here_* keys at all,
                    # same absence-not-zero discipline as "here" itself. "0 precursors" here would
                    # read as "checked, found nothing", which is not what an unmatched row means.
                    p["here_n_precursors"] = hr["n_precursors"]
                    p["here_n_runs"] = hr["n_runs"]
                    p["here_n_charges"] = hr["n_charges"]
                    p["here_best_q_value"] = hr["best_q_value"]
        except Exception:  # noqa: BLE001 - degrade: leave "here" (and here_*) ABSENT (never
            # here=False — that would lie that this search found nothing), flag the scope as
            # unavailable so the caller can say "comparison unavailable" instead of colouring every
            # peptide corpus-only, and the caller's cache decision (see protein_coverage_peptides)
            # skips caching this result.
            result["scope_unavailable"] = True

    # --- variable-modification sites -------------------------------------------------------
    # A SECOND aggregate at the same protein scope, not a change of the existing grain. The
    # stripped_seq aggregation above feeds the coverage bars, the here/corpus comparison and the
    # peptide table, all of which work today; changing its grain would move all three at once.
    #
    # MEASURED 0.13s for this shape on P92966 (7 modforms), served by idx_prec_protein_group --
    # the same index the peptide query above uses. The corpus-wide version of this query (no
    # protein_group predicate) is an unindexed scan of 238 GB that ran over 15 minutes without
    # finishing, which is why site search corpus-wide is a rollup table (Phase 2) and not this.
    #
    # n_mods > 0 was measured (2026-09-10) against `modified_seq_proforma LIKE '%UNIMOD:%'` across
    # 10 protein groups spanning several searches/engines (P92966: 136/136; nine more: all exact
    # matches, including one at 3,884/3,884) before trusting it as a filter -- `mods` and
    # `normalized_intensity` are both columns that looked authoritative and were nearly empty, so
    # this one was checked rather than assumed. They agreed everywhere sampled; kept as-is.
    #
    # GATED ON search_id (fix round 1, MAJOR #6). The only renderer that reads `sites`
    # (_drawPeptideMap, behind the search-scoped protein x sample matrix) never runs on the
    # unscoped standalone protein page -- that page's loadCoverage() ignores d.sites entirely.
    # Before this gate, every uncached load of that page (the most-visited protein view) paid for
    # this whole aggregate and threw the result away -- measured 2.12s wasted on P02769 (BSA).
    # Computing sites only when scoped also means every numerator below is already search-scoped,
    # which the occupancy fix just below depends on.
    sites: list[dict] = []
    if peps and search_id:
        try:
            # array_agg(DISTINCT raw_path), not COUNT(DISTINCT raw_path): two modforms of the SAME
            # site can share runs, and a per-modform MAX (the original shape) understated the
            # tooltip's "in N runs" as a plain count when it was really the largest single modform's
            # run set (fix round 1, MINOR #11). The true per-site run count is the UNION of every
            # modform's run set, which only a per-row set (not a per-row count) can support.
            # raw_path itself never leaves this function -- only len() of the merged set does.
            modrows = query(
                """SELECT modified_seq_proforma, stripped_seq,
                          COUNT(*)                     AS n_precursors,
                          array_agg(DISTINCT raw_path)  AS raw_paths
                     FROM delimp_precursors
                    WHERE protein_group = %s AND search_id = %s AND n_mods > 0
                    GROUP BY modified_seq_proforma, stripped_seq""",
                (pg, search_id), tables=["delimp_precursors"], timeout_ms=15000,
            )
        except Exception:  # noqa: BLE001 - degrade to "sites unavailable", never 503. This is now
            # (fix round 1, MAJOR #5) distinguished from "queried and found none": modrows=None here
            # sets sites_unavailable below, rather than falling through to an empty `sites` list that
            # is indistinguishable from a genuinely unmodified protein and would get cached as one.
            modrows = None

        if modrows is None:
            result["sites_unavailable"] = True
        elif modrows:
            # `peps` is the raw stripped_seq aggregate above -- it carries no protein coordinates.
            # Those only exist once a peptide has been mapped onto the CANONICAL sequence, which
            # today happens later, in the /coverage route, after this function returns (it fetches
            # the sequence and calls coverage.map_coverage()). Sites need that same mapping, so it
            # is done here too rather than assumed to already be on `peps`. fetch_uniprot_sequence()
            # is cached by accession, so the route's own fetch moments later is a cache hit, not a
            # second network round-trip. Skipped for custom-FASTA constructs (no public entry to
            # fetch) and left silently empty on any fetch failure -- same "degrade, don't 503" rule
            # as the query above. A modform whose stripped_seq doesn't map has no protein coordinate
            # and is skipped rather than guessed at.
            from . import coverage as cov

            seq = "" if is_custom_accession(pg, gene) else cov.fetch_uniprot_sequence(pg.split(";")[0].strip())
            if seq:
                mapped_peps = cov.map_coverage(seq, peps)["peptides"]  # new dicts; `peps` untouched,
                # but "here"/"here_n_precursors" (set on `peps` items above, when the here-lookup
                # succeeded) are copied forward by map_coverage()'s `{k: p[k] for k in p ...}` -- the
                # occupancy fix below depends on that carrying through.
                starts = {p["stripped_seq"]: p["start"] for p in mapped_peps}
                agg: dict[tuple[int, int], dict] = {}
                for r in modrows:
                    start = starts.get(r["stripped_seq"])
                    if not start:
                        continue
                    for uid, pos, residue in sites_in_protein(r["modified_seq_proforma"], start):
                        k = (uid, pos)
                        s = agg.setdefault(k, {"pos": pos, "residue": residue, "unimod_id": uid,
                                               "name": mod_name(uid), "n_precursors": 0, "_runs": set()})
                        s["n_precursors"] += int(r["n_precursors"] or 0)
                        s["_runs"].update(r["raw_paths"] or [])
                for s in agg.values():
                    s["n_runs"] = len(s.pop("_runs"))
                # Occupancy: modified precursors at this position over precursors covering it IN
                # THE SAME SCOPE as the numerator above (fix round 1, CRITICAL #1). Sites are only
                # ever computed with search_id set (the gate above), so every numerator here is
                # already this-search-scoped -- the denominator must be too, or it silently compares
                # two different populations. Measured before the fix: on P92966 (present in exactly
                # 2 searches), every scoped occupancy read at exactly half of true, because the old
                # denominator summed n_precursors corpus-wide (both searches) against a numerator
                # scoped to one. here_n_precursors is exactly the search-scoped precursor count for
                # a peptide (set on `peps` by the here-lookup above, before map_coverage() copied it
                # forward); a peptide absent from this search carries no here_n_precursors key at
                # all (absence-not-zero, same discipline as "here" itself) and is correctly excluded
                # from the scoped denominator rather than contributing a lying zero.
                cover: dict[int, int] = {}
                if not result.get("scope_unavailable"):
                    for p in mapped_peps:
                        st, en, n = p.get("start"), p.get("end"), p.get("here_n_precursors")
                        if not st or n is None:
                            continue
                        for i in range(st, en + 1):
                            cover[i] = cover.get(i, 0) + int(n)
                # When scope_unavailable is True, cover stays empty and every occupancy below comes
                # out None -- omitted rather than guessed, because there is no reliable scoped
                # denominator to guess with.
                for s in agg.values():
                    tot = cover.get(s["pos"]) or 0
                    s["occupancy"] = round(s["n_precursors"] / tot, 4) if tot else None
                sites = sorted(agg.values(), key=lambda s: (s["pos"], s["unimod_id"]))
                result["sequence"] = seq  # incidental: lets a caller verify a site against the
                # sequence it was computed from, without a second fetch. Not depended on elsewhere.

    result["sites"] = sites
    return result


def peptide_charge_distribution(stripped_seq: str) -> dict[str, Any]:
    """Per-charge abundance for ONE peptide: how OFTEN each charge state is detected and how much
    SIGNAL it carries.

    "Is the +2 seen more than the +3?" has two legitimate answers that can disagree — a charge can be
    detected in more runs yet carry less total intensity — so both shares are returned rather than
    implying one number settles it. Intensity is summed only over rows that actually have it, and
    `n_obs_with_intensity` is reported so a sparse intensity column can't masquerade as low abundance.
    """
    seq = (stripped_seq or "").strip().upper()
    if not seq.isalpha():
        return {"charges": [], "n_obs": 0}
    rows = query(
        """SELECT charge,
                  COUNT(*)                                               AS n_obs,
                  COUNT(intensity)                                       AS n_obs_with_intensity,
                  COUNT(DISTINCT raw_path)                               AS n_runs,
                  COUNT(DISTINCT search_id)                              AS n_searches,
                  AVG(precursor_mz)                                      AS avg_mz,
                  AVG(im) FILTER (WHERE im > 0.3)                        AS avg_im,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY rt)        AS median_rt,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY intensity) AS median_intensity,
                  SUM(intensity)                                         AS sum_intensity,
                  MIN(q_value)                                           AS best_q_value
           FROM delimp_precursors
           WHERE stripped_seq = %s AND charge BETWEEN 1 AND 8
           GROUP BY charge ORDER BY charge""",
        (seq,), tables=["delimp_precursors"], timeout_ms=8000)
    rows = rows or []
    tot_obs = sum(int(r["n_obs"] or 0) for r in rows)
    tot_int = sum(float(r["sum_intensity"] or 0) for r in rows)
    out = []
    for r in rows:
        n = int(r["n_obs"] or 0)
        si = float(r["sum_intensity"] or 0)
        out.append({
            "charge": int(r["charge"]),
            "n_obs": n,
            "n_obs_with_intensity": int(r["n_obs_with_intensity"] or 0),
            "n_runs": int(r["n_runs"] or 0),
            "n_searches": int(r["n_searches"] or 0),
            "avg_mz": float(r["avg_mz"]) if r["avg_mz"] is not None else None,
            "avg_im": float(r["avg_im"]) if r["avg_im"] is not None else None,
            "median_rt": float(r["median_rt"]) if r["median_rt"] is not None else None,
            "median_intensity": float(r["median_intensity"]) if r["median_intensity"] is not None else None,
            "sum_intensity": si or None,
            "best_q_value": r["best_q_value"],
            "obs_share": (n / tot_obs) if tot_obs else None,
            "intensity_share": (si / tot_int) if tot_int else None,
        })
    dominant = max(out, key=lambda c: c["n_obs"])["charge"] if out else None
    dominant_by_signal = (max([c for c in out if c["sum_intensity"]],
                              key=lambda c: c["sum_intensity"])["charge"]
                          if any(c["sum_intensity"] for c in out) else None)
    return {"charges": out, "n_obs": tot_obs, "dominant_charge": dominant,
            "dominant_charge_by_signal": dominant_by_signal}


def peptide_detail(stripped_seq: str) -> dict[str, Any]:
    seq = (stripped_seq or "").strip().upper()
    summary = query(
        """
        SELECT p.stripped_seq,
               COUNT(*) AS n_precursors,
               COUNT(DISTINCT p.modified_seq_proforma) AS n_modforms,
               COUNT(DISTINCT p.charge) AS n_charges,
               COUNT(DISTINCT p.raw_path) AS n_runs,
               COUNT(DISTINCT p.search_id) AS n_searches,
               MIN(p.q_value) AS best_q_value,
               AVG(p.rt) AS avg_rt,
               AVG(p.im) AS avg_im,
               bool_or(p.im IS NOT NULL) AS has_im,
               -- DERIVED rather than read from n_engines_confirming: a stored copy of a derived
               -- value decays, because a later search from a new engine invalidates every row
               -- already here. Joined into THIS scan, not fetched by a correlated subquery -- the
               -- subquery form scanned the peptide's rows a second time and cost 9.2s against
               -- 0.0s here. delimp_searches has 2,028 rows, so the join itself is free.
               count(DISTINCT s.search_engine) AS max_engines
        FROM delimp_precursors p
        JOIN delimp_searches s ON s.id = p.search_id
        WHERE p.stripped_seq = %s
        GROUP BY p.stripped_seq
        """,
        (seq,),
        tables=["delimp_precursors", "delimp_searches"],
        fetch="one",
    )
    # One row per (modified form, charge) with aggregate coordinates.
    #
    # avg_log2_int is DERIVED, not read from delimp_precursors.intensity_log2: that column has no
    # writer anywhere and is 100% NULL corpus-wide, so this table's "Avg log₂ int" rendered an
    # em-dash on every peptide until 2026-09-16. `intensity` IS written (99.99% non-null), so the
    # log is computed here. Guarded because log is undefined at <= 0 and a stray 0 intensity would
    # abort the whole query.
    #
    # These two sentences MUST stay in Python, NOT in the SQL string: the literal % in "100%" and
    # "99.99%" collides with psycopg2's %s parameter parsing (this query binds stripped_seq and
    # LIMIT), raising ValueError: unsupported format character before the statement ever reaches
    # Postgres -- the same fault that 500'd species search site-wide. See the identical note above
    # species_search(), and scripts/predeploy_check.py rule 3c, which now blocks the deploy on it.
    forms = query(
        """
        SELECT p.modified_seq_proforma, p.charge,
               COUNT(*) AS n_obs,
               AVG(p.precursor_mz) AS avg_mz,
               AVG(p.rt) AS avg_rt,
               AVG(p.im) AS avg_im,
               MIN(p.q_value) AS best_q_value,
               -- Derived, NOT read from intensity_log2 (no writer, all NULL) -- see the note in
               -- Python above this query, which cannot live here because it quotes percentages.
               AVG(CASE WHEN p.intensity > 0 THEN ln(p.intensity) / ln(2) END) AS avg_log2_int,
               MAX(p.n_engines_confirming) AS max_engines,
               -- engine names, so merge_forms() can report the union when several raw notations
               -- of one chemical form are merged. delimp_searches is 2k rows; the summary query
               -- above already joins it over these same rows.
               array_agg(DISTINCT s.search_engine) AS engines
        FROM delimp_precursors p
        JOIN delimp_searches s ON s.id = p.search_id
        WHERE p.stripped_seq = %s
        GROUP BY p.modified_seq_proforma, p.charge
        ORDER BY n_obs DESC
        LIMIT %s
        """,
        (seq, MAX_PAGE),
        tables=["delimp_precursors", "delimp_searches"],
    )
    # Engines record the same chemistry in different notations (UNIMOD:35 / "Oxidation (M)" /
    # +15.99), so the SQL GROUP BY above leaves one chemical form split over several rows. Merge
    # them by canonical form x charge in Python: the input is already bounded to MAX_PAGE rows, so
    # this is O(200). If the SQL hit its LIMIT the tail was never fetched and merged counts for
    # rare forms can be understated -- `forms_truncated` tells the UI.
    forms_truncated = len(forms) >= MAX_PAGE
    forms = merge_forms(forms)
    if summary:
        summary["n_modforms_raw"] = summary.get("n_modforms")
        if not forms_truncated:
            summary["n_modforms"] = len({f["modified_seq_proforma"] for f in forms})
    # Individual observations across runs (bounded).
    observations = query(
        """
        SELECT pr.search_id, s.search_name, s.search_engine,
               pr.raw_path, pr.modified_seq_proforma, pr.charge,
               pr.precursor_mz, pr.rt, pr.im, pr.q_value,
               pr.intensity, pr.n_engines_confirming
        FROM delimp_precursors pr
        JOIN delimp_searches s ON s.id = pr.search_id
        WHERE pr.stripped_seq = %s
        ORDER BY pr.intensity DESC NULLS LAST
        LIMIT %s
        """,
        (seq, MAX_PAGE),
        tables=["delimp_precursors", "delimp_searches"],
    )
    # Cross-engine consensus, if recorded.
    consensus = query(
        """
        SELECT modified_seq_proforma, charge, engines, n_engines, best_q_value, raw_path
        FROM delimp_consensus_ids
        WHERE stripped_seq = %s
        ORDER BY n_engines DESC
        LIMIT %s
        """,
        (seq, MAX_PAGE),
        tables=["delimp_consensus_ids"],
    )
    return {
        "summary": summary,
        "forms": forms,
        "forms_truncated": forms_truncated,
        "observations": observations,
        "consensus": consensus,
    }


def peptide_search_library(stripped_seq: str, charge: int | None = None) -> dict[str, Any] | None:
    """The search's OWN predicted/library fragment intensities (from the ingested
    report-lib) for the predicted-spectrum panel — labeled with the engine + version that
    produced them. Returns None until XIC/library is ingested."""
    import json as _json
    seq = (stripped_seq or "").strip().upper()
    try:
        rows = query(
            "SELECT charge, engine, engine_version, ms1_apex, fragments FROM delimp_precursor_xic "
            "WHERE stripped_seq = %s AND trace_rt_basis IS DISTINCT FROM 'absolute'",
            (seq,), tables=["delimp_precursor_xic"], timeout_ms=6000,
        )
    except Exception:  # noqa: BLE001 - not ingested yet / unindexed scan timed out
        return None
    if not rows:
        return None

    def _j(v):
        return _json.loads(v) if isinstance(v, str) else v

    cand = [r for r in rows if charge and r["charge"] == charge] or rows
    row = max(cand, key=lambda r: r.get("ms1_apex") or 0)
    peaks = [{"ion": (f.get("type", "") + str(f.get("series", ""))), "label": f.get("label"),
              "mz": f.get("mz"), "rel_intensity": f.get("rel_intensity")}
             for f in (_j(row["fragments"]) or []) if f.get("mz") and f.get("rel_intensity")]
    peaks.sort(key=lambda p: -(p["rel_intensity"] or 0))
    # Ship a ready-to-render label so the front end cannot re-hardcode an engine name. The raw
    # `engine` values are lowercase slugs ('spectronaut', 'diann'); the corpus is >90% Spectronaut,
    # so anything that assumes DIA-NN is wrong most of the time.
    eng = (row.get("engine") or "").strip().lower()
    eng_label = {"diann": "DIA-NN", "spectronaut": "Spectronaut"}.get(eng, row.get("engine") or None)
    return {"engine": eng_label, "engine_raw": row.get("engine"),
            "version": row.get("engine_version"),
            "charge": row["charge"], "peaks": peaks}


def peptide_interference(stripped_seq: str, mz_tol: float = 0.01,
                         rt_window: float = 0.5, max_partners: int = 40) -> dict[str, Any]:
    """Shared-transition / interference signal: for this peptide's quant fragments, find
    OTHER peptides in the corpus whose fragments share the same m/z (±tol). Ones that also
    co-elute (|ΔRT(apex)| ≤ window) are potential interference; RT-resolved ones share the
    transition but are separated in time. A novel DIA specificity/QC datapoint."""
    import json as _json

    seq = (stripped_seq or "").strip().upper()
    try:
        meas = query(
            # trace_rt_basis IS DISTINCT FROM 'absolute': the per-run rows added 2026-08-11 carry
            # ABSOLUTE retention times, while every consensus row's trace rt is RELATIVE to its apex
            # ([-0.5,+0.5]). Rendering both on one axis would be meaningless, and 6,038 peptides now
            # have both. The site shows the consensus lane, as it always has; the per-run rows exist
            # for engine-side trace validation. IS DISTINCT FROM (not <>) so a NULL basis from a
            # future ingest is treated as the legacy relative convention rather than dropped.
            "SELECT precursor_id, charge, rt_apex, fragments FROM delimp_precursor_xic "
            "WHERE stripped_seq = %s AND trace_rt_basis IS DISTINCT FROM 'absolute'",
            (seq,), tables=["delimp_precursor_xic"], timeout_ms=6000,
        )
    except Exception:  # noqa: BLE001 - no XIC ingested yet / unindexed scan timed out
        return {"available": False}
    if not meas:
        return {"available": False}

    def _j(v):
        return _json.loads(v) if isinstance(v, str) else v

    # this peptide's quant transitions (label, mz, apex RT, charge)
    targets = []
    for m in meas:
        rt0 = m["rt_apex"]
        for f in _j(m["fragments"]) or []:
            if (f.get("exclude_from_quant", 0) == 0) and f.get("mz"):
                targets.append((f["label"], float(f["mz"]), rt0, m["charge"]))
    if not targets:
        return {"available": True, "stripped_seq": seq, "transitions": [], "partners": []}

    def _producer():
        transitions, partners = [], {}
        n_scanned = n_failed = n_cut = 0
        for label, mz, rt0, ch in targets[:12]:
            # delimp_xic_fragment is delimp_precursor_xic.fragments flattened to one row per
            # fragment with a btree on mz (ingest/build_xic_fragment_index.py). The old form —
            # jsonb_array_elements over 264k rows with no usable index — timed out on all 12 of 12
            # transitions for DLTDYLMK; this returns the same rows in ~0.1 s.
            try:
                # One row per PEPTIDE, the one closest in retention time, so the count below is a
                # count of peptides. The plain LIMIT 3000 returned fragment rows in no order: a
                # common m/z filled it with many rows of a few peptides, and the page showed that
                # arbitrary subset as "N peptides share". 3001 asked for, so a cut list is known.
                rows = query(
                    """SELECT DISTINCT ON (stripped_seq) stripped_seq, charge, rt_apex
                       FROM delimp_xic_fragment
                       WHERE stripped_seq <> %s AND mz BETWEEN %s AND %s
                       ORDER BY stripped_seq, abs(rt_apex - %s) NULLS LAST
                       LIMIT 3001""",
                    (seq, mz - mz_tol, mz + mz_tol, rt0 if rt0 is not None else 0.0),
                    tables=["delimp_xic_fragment"], timeout_ms=5000,
                )
                n_scanned += 1
                fell_back = False
            except Exception:  # noqa: BLE001 — index table absent (not built yet) or scan too slow
                fell_back = True
                try:  # fall back to the original scan so the panel still works on a fresh deploy
                    rows = query(
                        """SELECT x.stripped_seq, x.charge, x.rt_apex
                           FROM delimp_precursor_xic x, jsonb_array_elements(x.fragments) f
                           WHERE x.stripped_seq <> %s AND (f->>'mz')::float BETWEEN %s AND %s
                           LIMIT 3000""",
                        (seq, mz - mz_tol, mz + mz_tol), tables=["delimp_precursor_xic"],
                        timeout_ms=5000,
                    )
                    n_scanned += 1
                except Exception:  # noqa: BLE001 — genuinely could not measure this transition
                    n_failed += 1
                    continue
            cut = len(rows) > 3000 or (len(rows) == 3000 and fell_back)   # cap hit: a floor
            n_cut += 1 if cut else 0
            seen, co = set(), 0
            for r in rows[:3000]:
                p = r["stripped_seq"]
                if p in seen:
                    continue
                seen.add(p)
                dRT = (abs((r["rt_apex"] or 0) - (rt0 or 0))
                       if (rt0 is not None and r["rt_apex"] is not None) else None)
                coel = dRT is not None and dRT <= rt_window
                if coel:
                    co += 1
                pe = partners.setdefault(p, {"peptide": p, "shared": 0, "co_eluting": 0, "min_dRT": None})
                pe["shared"] += 1
                if coel:
                    pe["co_eluting"] += 1
                if dRT is not None:
                    pe["min_dRT"] = dRT if pe["min_dRT"] is None else min(pe["min_dRT"], dRT)
            transitions.append({"label": label, "mz": round(mz, 4), "charge": ch,
                                "n_sharing": len(seen), "n_co_eluting": co, "at_least": cut})
        for pe in partners.values():
            if pe["min_dRT"] is not None:
                pe["min_dRT"] = round(pe["min_dRT"], 3)
        plist = sorted(partners.values(), key=lambda x: (-x["co_eluting"], -x["shared"]))[:max_partners]
        # Report coverage, not just results. `delimp_precursor_xic` has only a PK index on
        # precursor_id, so each transition explodes the fragments jsonb across all 264k rows and
        # routinely exceeds the 5 s bound — for DLTDYLMK, all 12 of 12 scans timed out. Without these
        # counts an all-timeout result is indistinguishable from a genuine "nothing shares these
        # transitions", and the UI confidently rendered "transitions look specific" having measured
        # nothing at all. `complete` is the flag the UI must gate that claim on.
        return {"available": True, "stripped_seq": seq, "rt_window": rt_window, "mz_tol": mz_tol,
                "transitions": transitions, "partners": plist,
                "n_transitions": len(targets[:12]), "n_scanned": n_scanned, "n_failed": n_failed,
                "n_transitions_total": len(targets), "n_capped": n_cut,
                "complete": n_failed == 0 and n_scanned > 0}

    return SLOW_CACHE.get_or_set(f"interf_{seq}", _producer)


def gene_detail(gene: str) -> dict[str, Any]:
    """Everything the corpus knows about a GENE: all its protein groups (each links to
    the protein page), how widely it's seen, which organisms/sample types, and which
    search pipelines found it (flagging proteogenomics / custom-FASTA searches)."""
    g = (gene or "").strip()
    proteins = query(
        """
        SELECT protein_group,
               COUNT(DISTINCT search_id) AS n_searches,
               COUNT(DISTINCT raw_path)  AS n_runs,
               SUM(n_precursors)         AS sum_precursors,
               SUM(n_unique_peptides)    AS sum_unique_peptides,
               bool_or(is_contaminant)   AS any_contaminant
        FROM delimp_proteins
        WHERE gene = %s
        GROUP BY protein_group
        ORDER BY sum_precursors DESC NULLS LAST
        LIMIT %s
        """,
        (g, MAX_PAGE), tables=["delimp_proteins"],
    )
    # TRUE distinct peptide count per protein group.
    #
    # `sum_unique_peptides` is SUM(n_unique_peptides) over (protein x search x run) rows — a sum of
    # PER-RUN counts, not a distinct count, and the UI was rendering it as "Unique peptides". For
    # P61278 (SST, 116 aa) that read 224 against a true 4 — a 56x overstatement, and exactly equal to
    # its precursor count, which is the tell. Measured: F6TIY2 58 vs 2, P26917 5 vs 1.
    #
    # One indexed query covers every protein on the page (idx_prec_protein_group, 2026-07-30), so the
    # honest number is now as cheap as the misleading one.
    if proteins:
        try:
            pgs = [r["protein_group"] for r in proteins if r.get("protein_group")]
            # Precomputed first: one indexed PK lookup per group instead of aggregating the
            # precursor heap. Covers whatever the offline builder has stored.
            pre = query(
                """SELECT protein_group, n_peptides
                   FROM delimp_protein_peptide_count WHERE protein_group = ANY(%s)""",
                (pgs,), tables=["delimp_protein_peptide_count"], timeout_ms=5000) or []
            dmap = {r["protein_group"]: int(r["n_peptides"] or 0) for r in pre}

            # Anything the builder has not reached yet (a fresh ingest, or a batch it skipped)
            # still gets a live answer, so the page is never wrong -- only sometimes slower.
            pgs = [p for p in pgs if p not in dmap]
            dist = [] if not pgs else query(
                """SELECT protein_group, COUNT(DISTINCT stripped_seq) AS n_peptides
                   FROM delimp_precursors WHERE protein_group = ANY(%s)
                   GROUP BY protein_group""",
                (pgs,), tables=["delimp_precursors"],
                # The cost here is a SORT SPILLING TO DISK, not I/O: the index gives rows already
                # ordered by protein_group, so only stripped_seq is sorted per group, but the 4MB
                # server default forces an external merge. Measured on ALB (45 groups, 1.74M
                # precursor rows): 4MB 31.6s, 64MB 10.6s, 256MB 3.3s — identical plan and rows.
                # At 20s/4MB this timed out and every row degraded to None, so the page rendered
                # "—" for all 45 groups with no error surfaced. Bounded by maxconn (6).
                work_mem="256MB", timeout_ms=15000) or []
            dmap.update({r["protein_group"]: int(r["n_peptides"] or 0) for r in dist})
            for r in proteins:
                r["n_peptides"] = dmap.get(r.get("protein_group"))
        except Exception:  # noqa: BLE001 — leave n_peptides absent; the UI degrades to "—"
            for r in proteins:
                r.setdefault("n_peptides", None)
    totals = query(
        """SELECT COUNT(DISTINCT protein_group) AS n_groups,
                  COUNT(DISTINCT search_id) AS n_searches,
                  COUNT(DISTINCT raw_path)  AS n_runs
           FROM delimp_proteins WHERE gene = %s""",
        (g,), tables=["delimp_proteins"], fetch="one",
    )
    organisms = query(
        """
        SELECT COALESCE(sm.organism_name, 'Unknown') AS organism, COUNT(DISTINCT p.raw_path) AS n_runs
        FROM delimp_proteins p
        JOIN delimp_sample_metadata sm ON sm.raw_path = p.raw_path
        WHERE p.gene = %s
        GROUP BY sm.organism_name ORDER BY n_runs DESC LIMIT 12
        """,
        (g,), tables=["delimp_proteins", "delimp_sample_metadata"],
    )
    # which search pipelines detected this gene — proteogenomics/custom-FASTA flagged
    pipelines = query(
        """
        SELECT s.pipeline_id, s.search_engine, s.fasta_path,
               COUNT(DISTINCT s.id) AS n_searches
        FROM delimp_proteins p
        JOIN delimp_searches s ON s.id = p.search_id
        WHERE p.gene = %s
        GROUP BY s.pipeline_id, s.search_engine, s.fasta_path
        ORDER BY n_searches DESC LIMIT 20
        """,
        (g,), tables=["delimp_proteins", "delimp_searches"],
    )
    for p in pipelines:
        fp = (p.get("fasta_path") or "").lower()
        pid = (p.get("pipeline_id") or "").lower()
        p["proteogenomics"] = any(k in fp or k in pid for k in
                                  ("proteogenom", "rnaseq", "rna-seq", "transcript", "custom", "novel", "denovo", "de-novo"))
    return {"gene": g, "proteins": proteins, "totals": totals,
            "organisms": organisms, "pipelines": pipelines}


def peptide_xic(stripped_seq: str, top_n: int = 6) -> dict[str, Any]:
    """Dual-pane XIC for a peptide — PER PRECURSOR (each charge state is its own
    precursor with its own chromatogram). Returns one entry per precursor (MS1 +
    top-N quant fragments with usage %), plus the corpus charge-state distribution
    ('do we see the +2 or +3 more?'). Traces are the apex-aligned average of real
    DIA-NN --xic runs. {available: False} until XIC is ingested."""
    import json as _json

    seq = (stripped_seq or "").strip().upper()
    # `trace_rt_basis IS DISTINCT FROM 'absolute'` IS LOAD-BEARING -- DO NOT RELAX IT.
    # It is not a leftover from the per-run lane's RT convention. The per-run writer,
    # ingest/ingest_perrun_xic.py line 106, sets `rel_intensity = apex / max(apex)` -- derived
    # from the trace ITSELF, not from any library. The mirror plot below treats rel_intensity as
    # an INDEPENDENT predicted value and plots it against the same traces' apexes. Feed it an
    # 'absolute' row and the "predicted" half becomes a rescaled copy of the acquired half:
    # a plot of a thing against itself, which renders as near-perfect agreement and means nothing.
    # Same class as the self-referential engine-reported XIC scoring that was deliberately not
    # promoted. Note the column comment in ingest/fix_xic_schema.py ("rel_intensity is computed
    # from the averaged trace") describes the per-run writer, NOT this lane -- here the value is
    # the library Relative.Intensity (xic_ingest.py:187) or Spectronaut frg_rel
    # (sne_xic_ingest.py:127). One column, two incompatible meanings; this filter is the seam.
    try:
        meas = query(
            """SELECT precursor_id, charge, precursor_mz, raw_path, rt_apex, ms1_apex, ms1,
                      fragments, engine, engine_version
               FROM delimp_precursor_xic
               WHERE stripped_seq = %s AND trace_rt_basis IS DISTINCT FROM 'absolute'
               ORDER BY charge""",
            (seq,), tables=["delimp_precursor_xic"], timeout_ms=6000,
        )
    except Exception:  # noqa: BLE001 - table not created until first XIC ingest / unindexed scan timed out
        return {"available": False}
    if not meas:
        return {"available": False}
    try:
        qrows = query(
            """SELECT search_id, precursor_id, quant_labels
               FROM delimp_xic_quant WHERE stripped_seq = %s""",
            (seq,), tables=["delimp_xic_quant"],
        )
    except Exception:  # noqa: BLE001
        qrows = []

    def _j(v):
        return _json.loads(v) if isinstance(v, str) else v

    # per-precursor quant usage: precursor_id -> {label: set(search_id)}
    usage_by_pid: dict[str, dict[str, set]] = {}
    searches_by_pid: dict[str, set] = {}
    for r in qrows:
        pid = r["precursor_id"]
        searches_by_pid.setdefault(pid, set()).add(r["search_id"])
        d = usage_by_pid.setdefault(pid, {})
        for lab in _j(r["quant_labels"]) or []:
            d.setdefault(lab, set()).add(r["search_id"])

    # corpus charge-state distribution (how often each charge is observed) — honest,
    # from all precursor observations, not just XIC-bearing ones.
    charge_dist = []
    try:
        cd = query(
            "SELECT charge, COUNT(*) AS n FROM delimp_precursors WHERE stripped_seq = %s GROUP BY charge",
            (seq,), tables=["delimp_precursors"],
        )
        tot = sum(c["n"] for c in cd) or 1
        charge_dist = sorted(({"charge": c["charge"], "n_obs": c["n"],
                               "pct": round(100 * c["n"] / tot)} for c in cd),
                             key=lambda x: -x["n_obs"])
    except Exception:  # noqa: BLE001
        pass

    precursors = []
    for m in meas:
        pid = m["precursor_id"]
        frags = _j(m["fragments"]) or []
        rep_frags = {f["label"]: f for f in frags}
        rel = {lab: (f.get("rel_intensity") or 0) for lab, f in rep_frags.items()}
        # A row ingested without a report-lib carries rel_intensity None on EVERY fragment
        # (xic_ingest.py's _records_xiconly path, which hard-sets it). With rel all-zero the
        # intensity tiebreak below is DEAD and the top-N collapses to alphabetical-by-label, so
        # the panel shows a near-arbitrary six instead of the six strongest. Fall back to the
        # measured trace apex -- exactly what _records_xiconly itself ranks by at write time.
        has_lib_rel = any(f.get("rel_intensity") is not None for f in rep_frags.values())
        rank = rel if has_lib_rel else {lab: (f.get("apex") or 0) for lab, f in rep_frags.items()}
        u = usage_by_pid.get(pid, {})
        ns = max(len(searches_by_pid.get(pid, set())), 1)
        usage_list = sorted(
            ({"label": lab, "n_searches": len(sids), "pct": round(100 * len(sids) / ns),
              "rel_intensity": round(rel.get(lab, 0), 4)} for lab, sids in u.items()),
            key=lambda x: (-x["n_searches"], -rank.get(x["label"], 0), x["label"]),
        )
        if not usage_list:  # no quant overlay -> rank by library intensity, else by trace apex
            usage_list = sorted(
                ({"label": lab, "n_searches": 0, "pct": 0,
                  "rel_intensity": round(rel.get(lab, 0), 4)} for lab in rep_frags),
                key=lambda x: -rank.get(x["label"], 0))
        top = [x["label"] for x in usage_list[:top_n]]
        bottom = [{"label": lab, "ion": rep_frags[lab].get("type", "") + str(rep_frags[lab].get("series", "")),
                   "mz": rep_frags[lab].get("mz"), "charge": rep_frags[lab].get("charge"),
                   "rel_intensity": rep_frags[lab].get("rel_intensity"),
                   "trace": rep_frags[lab].get("trace") or []}
                  for lab in top if lab in rep_frags]
        has_real = any(b["trace"] for b in bottom)
        # The library the predicted intensities came from. The UI used to hard-code "DIA-NN library"
        # for every peptide; the corpus is >90% Spectronaut (for DLTDYLMK: 3 spectronaut XIC rows to
        # 1 diann), so that label was simply wrong most of the time.
        eng = (m.get("engine") or "").strip().lower()
        eng_label = {"diann": "DIA-NN", "spectronaut": "Spectronaut"}.get(eng, m.get("engine") or None)
        precursors.append({
            "precursor_id": pid, "charge": m["charge"], "rt_apex": m["rt_apex"],
            "representative_run": m["raw_path"], "n_searches": len(searches_by_pid.get(pid, set())),
            "ms1": _j(m["ms1"]) or [], "fragments": bottom, "fragment_usage": usage_list,
            "engine": eng_label, "engine_version": m.get("engine_version"),
            "has_real_trace": has_real,
            # Does this row actually carry library fragment intensities? The mirror plot's
            # "predicted" half has NO source without them and must not be drawn -- gating it on
            # has_real_trace (the ACQUIRED half) drew an all-zero series labelled as a library.
            "has_library_intensities": has_lib_rel,
            # _records_xiconly yields precursor_mz None and computes every fragment m/z from the
            # sequence (theoretical b/y, Cys carbamidomethyl assumed) -- so that combination is
            # its signature. Surface it: a reader taking m/z off this axis must know they are
            # calculated, not measured.
            "fragment_mz_theoretical": (not has_lib_rel) and m.get("precursor_mz") is None})
    precursors.sort(key=lambda p: -(p.get("rt_apex") is not None), )  # stable; keep charge order from SQL
    return {"available": True, "stripped_seq": seq,
            "rt_axis": "RT − apex (min)",  # traces are apex-aligned averages
            "charge_distribution": charge_dist, "precursors": precursors}


def list_searches(limit: int = 50, offset: int = 0) -> dict[str, Any]:
    lim, off = _page(limit, offset)
    rows = query(
        """
        SELECT id, search_name, search_engine, search_engine_version,
               pipeline_id, pipeline_version, status, sharing_status,
               n_raw_files, n_precursors_total, n_proteins_total,
               fasta_n_proteins, completed_at, submitted_at, ingested_at,
               delimp_version, doi, pride_accession
        FROM delimp_searches
        ORDER BY COALESCE(ingested_at, submitted_at) DESC
        LIMIT %s OFFSET %s
        """,
        (lim, off),
        tables=["delimp_searches"],
    )
    total = query(
        "SELECT COUNT(*) FROM delimp_searches",
        tables=["delimp_searches"],
        fetch="val",
    )
    return {"rows": rows, "total": total or 0, "limit": lim, "offset": off}


def search_detail(search_id: str) -> dict[str, Any]:
    sid = (search_id or "").strip()
    summary = query(
        """
        SELECT id, search_name, search_engine, search_engine_version,
               pipeline_id, pipeline_version, status, sharing_status,
               n_raw_files, n_precursors_total, n_proteins_total,
               n_protein_groups_total,
               fasta_path, fasta_n_proteins, contaminant_lib,
               completed_at, submitted_at, ingested_at, delimp_version,
               doi, pride_accession, citation
        FROM delimp_searches
        WHERE id = %s
        """,
        (sid,),
        tables=["delimp_searches"],
        fetch="one",
    )
    # Per-run protein count: stored srf.n_proteins, else computed live (distinct protein groups in the
    # run). That COUNT(DISTINCT) over delimp_precursors is unbounded — for a big DIA search it can blow
    # past the timeout and 503 the whole page. Bound it (short timeout); on timeout DROP the computed
    # column and fall back to srf.n_proteins alone, so the page always renders. (bug-sql #3)
    _COLS = ("srf.raw_path, srf.n_precursors, rf.raw_basename, rf.platform, rf.acquisition_method, "
             "rf.instrument_model, rf.gradient_minutes, "
             "COALESCE(sm.organism_name, sm.predicted_organism_name) AS organism_name, "
             "sm.sample_type, sm.organism_taxon_id")
    _BASE = ("FROM search_raw_files srf JOIN raw_files rf ON rf.raw_path = srf.raw_path "
             "LEFT JOIN delimp_sample_metadata sm ON sm.raw_path = srf.raw_path")
    try:
        runs = query(
            f"""SELECT {_COLS}, COALESCE(srf.n_proteins, pc.n_prot_computed) AS n_proteins
                {_BASE}
                LEFT JOIN (SELECT raw_path, COUNT(DISTINCT protein_group) AS n_prot_computed
                           FROM delimp_precursors WHERE search_id = %s GROUP BY raw_path) pc
                  ON pc.raw_path = srf.raw_path
                WHERE srf.search_id = %s ORDER BY srf.n_precursors DESC NULLS LAST LIMIT %s""",
            (sid, sid, MAX_PAGE),
            tables=["search_raw_files", "raw_files", "delimp_sample_metadata", "delimp_precursors"],
            timeout_ms=8000)
    except Exception:  # noqa: BLE001 — big search: skip the live per-run count, use the stored value
        runs = query(
            f"""SELECT {_COLS}, srf.n_proteins AS n_proteins
                {_BASE}
                WHERE srf.search_id = %s ORDER BY srf.n_precursors DESC NULLS LAST LIMIT %s""",
            (sid, MAX_PAGE),
            tables=["search_raw_files", "raw_files", "delimp_sample_metadata"])
    return {"summary": summary, "runs": runs}


# ---------------------------------------------------------------------------------------------
# TISSUE — inferred, never curated.
# ---------------------------------------------------------------------------------------------
# delimp_sample_metadata's ontology block (tissue_name, disease_name, cell_line_name, ...) is 0%
# populated corpus-wide, so FRAN cannot answer "show me the liver datasets" from curation. These
# come from marker-protein enrichment against the Yue et al. 2026 human proteome atlas
# (Nature 656:227, doi 10.1038/s41586-026-10660-y), scored per acquisition with an emit-or-abstain
# rule. Predicted values only — they are reported as inferred everywhere they surface.
def species_tissues(organism: str, limit: int = 40) -> dict:
    """Tissue calls for one organism. Empty for anything but human: the reference atlas is human."""
    if (organism or "").strip().lower() not in ("homo sapiens", "human"):
        return {"available": False, "reason": "the reference atlas is human-only"}

    def _producer():
        rows = query(
            """SELECT tp.predicted_tissue AS tissue, COUNT(*) AS n_runs,
                      ROUND(AVG(tp.enrichment)::numeric, 1) AS mean_enrichment,
                      MAX(tp.n_markers_panel) AS n_panel,
                      ROUND(AVG(tp.n_markers_hit)) AS mean_markers_hit
               FROM delimp_tissue_prediction tp
               WHERE tp.predicted_tissue IS NOT NULL
               GROUP BY 1 ORDER BY 2 DESC LIMIT %s""",
            (int(limit),), tables=["delimp_tissue_prediction"], timeout_ms=8000) or []
        tot = query("SELECT COUNT(*) AS n FROM delimp_tissue_prediction",
                    tables=["delimp_tissue_prediction"], fetch="one", timeout_ms=8000) or {}
        em = query("""SELECT COUNT(*) AS n FROM delimp_tissue_prediction
                      WHERE status = 'emitted'""",
                   tables=["delimp_tissue_prediction"], fetch="one", timeout_ms=8000) or {}
        return {"available": True, "rows": rows,
                "n_scored": int(tot.get("n") or 0), "n_labelled": int(em.get("n") or 0),
                "source": {
                    "title": "Spatial distribution of the proteome in the human body and in cancers",
                    "authors": "Yue, Jiang, Li, Luo et al.",
                    "journal": "Nature 656:227 (2026)",
                    "doi": "10.1038/s41586-026-10660-y",
                    "url": "https://www.nature.com/articles/s41586-026-10660-y",
                    "note": "1,717 tissue-enriched proteins across 64 tissues, DIA-MS"}}
    return CACHE.get_or_set(f"species_tissues_{organism}_{limit}", _producer)


def tissue_runs(tissue: str, limit: int = 60) -> dict:
    """The acquisitions called for one tissue, with the search that produced each — this is the
    'show me the liver datasets' answer the curated columns cannot give."""
    def _producer():
        rows = query(
            """SELECT tp.raw_basename, tp.enrichment, tp.n_markers_hit, tp.n_markers_panel,
                      tp.margin, tp.runner_up_tissue,
                      MIN(s.search_name) AS search_name, MIN(s.id::text) AS search_id
               FROM delimp_tissue_prediction tp
               LEFT JOIN raw_files rf ON rf.raw_basename = tp.raw_basename
               LEFT JOIN search_raw_files srf ON srf.raw_path = rf.raw_path
               LEFT JOIN delimp_searches s ON s.id = srf.search_id
               WHERE tp.predicted_tissue = %s
               GROUP BY 1,2,3,4,5,6
               ORDER BY tp.enrichment DESC NULLS LAST LIMIT %s""",
            (tissue, int(limit)), tables=["delimp_tissue_prediction", "raw_files",
                                          "search_raw_files", "delimp_searches"],
            timeout_ms=12000) or []
        return {"tissue": tissue, "rows": rows, "n": len(rows)}
    return CACHE.get_or_set(f"tissue_runs_{tissue}_{limit}", _producer)


def corpus_facts() -> dict:
    """The numbers the landing page quotes about itself.

    These were hardcoded into app.js when the intro panel was written, which meant they were correct
    for exactly one day: the corpus grows with every ingest, and a stale number on the front page is
    the kind of error nobody notices because nothing breaks. They are read live here instead, cached
    like every other dashboard figure."""
    def _p():
        lane = query(
            """SELECT COUNT(*) AS n_datasets,
                      COALESCE(SUM(n_precursors), 0) AS n_precursors,
                      COALESCE(SUM(n_fragments), 0)  AS n_fragments
               FROM delimp_spectrum_lane""",
            tables=["delimp_spectrum_lane"], fetch="one", timeout_ms=8000) or {}
        engines = query(
            """SELECT COALESCE(search_engine, 'unrecorded') AS engine, COUNT(*) AS n
               FROM delimp_searches GROUP BY 1 ORDER BY 2 DESC""",
            tables=["delimp_searches"], timeout_ms=8000) or []
        span = query(
            """SELECT MIN(acquisition_date)::date AS first_run,
                      MAX(acquisition_date)::date AS last_run
               FROM raw_files WHERE acquisition_date IS NOT NULL""",
            tables=["raw_files"], fetch="one", timeout_ms=8000) or {}
        return {
            "lane": {"n_datasets": int(lane.get("n_datasets") or 0),
                     "n_precursors": int(lane.get("n_precursors") or 0),
                     "n_fragments": int(lane.get("n_fragments") or 0)},
            "engines": [{"engine": r["engine"], "n": int(r["n"] or 0)} for r in engines],
            "span": {"first": str(span.get("first_run") or ""), "last": str(span.get("last_run") or "")},
        }
    return CACHE.get_or_set("corpus_facts", _p)


# ── CROSS-ENGINE COMPARISON ──────────────────────────────────────────────────────────────────────
# When two search engines run over the SAME raw files, the differences between them are one of the
# most informative things the corpus holds -- and one of the easiest to misread. Four traps, all
# measured on real corpus data (FragPipe vs Spectronaut, dog plasma, 9 timsTOF runs) rather than
# assumed:
#
#   1. INTENSITY SCALE. r2 = 0.84 between the engines, but the median log10 ratio is +1.66 -- a 45x
#      offset. Engines do not share a quantitation scale. Correlation is meaningful; the absolute
#      values are not, and plotting them together without saying so invites a 45-fold "biological"
#      conclusion that is pure unit mismatch.
#   2. PROTEIN GROUP STRINGS ARE NOT COMPARABLE. Spectronaut ';'-joins every member of a group
#      (36.6% of its rows); FragPipe names a single representative (0%). Matching those strings
#      moved FragPipe's "unique" proteins from 573 to 211 -- 63% of its apparent uniqueness was a
#      naming artifact. Compare ACCESSIONS.
#   3. CHARGE STATE. 17.8% of peptide-runs found by both engines disagree on the charge set, and
#      368 shared no charge at all -- a (sequence, charge) key scores those as misses even though
#      the peptide was found twice.
#   4. I/L. Isoleucine and leucine are identical in mass; engines genuinely spell them differently
#      (TLLDLDNTR vs TLLDIDNTR -- the same molecule, credited to dog keratin by one engine and to
#      the human contaminant by another). Small here (3 peptides) but free to correct.
#
# The queries below are deliberately scoped to ONE raw file at a time. delimp_precursors is 416M
# rows; an unscoped cross-engine join is not a web request, it is a batch job.


def multi_engine_runs(limit: int = 200) -> list[dict[str, Any]]:
    """Acquisitions searched by two or more ENGINES -- the input list for the comparison page.

    Keyed off search_raw_files (17 MB) and delimp_searches (1.6 MB), never delimp_precursors, so it
    stays a cheap lookup no matter how large the corpus gets.
    """
    def _p() -> list[dict[str, Any]]:
        rows = query(
            """SELECT rf.raw_basename,
                      COUNT(DISTINCT s.search_engine)                       AS n_engines,
                      COUNT(DISTINCT s.id)                                  AS n_searches,
                      ARRAY_AGG(DISTINCT s.search_engine)                   AS engines,
                      MAX(m.organism_name)                                  AS organism,
                      MAX(rf.platform)                                      AS platform,
                      MAX(rf.instrument_model)                              AS instrument,
                      MAX(f.n_precursors)                                   AS max_precursors
                 FROM search_raw_files f
                 JOIN raw_files rf ON rf.raw_path = f.raw_path
                 JOIN delimp_searches s ON s.id = f.search_id
                 LEFT JOIN delimp_sample_metadata m ON m.raw_path = f.raw_path
                GROUP BY rf.raw_basename
               HAVING COUNT(DISTINCT s.search_engine) > 1
                ORDER BY COUNT(DISTINCT s.search_engine) DESC, MAX(f.n_precursors) DESC
                LIMIT %s""",
            (min(int(limit), 500),),
            tables=["search_raw_files", "raw_files", "delimp_searches", "delimp_sample_metadata"])
        return [dict(r) for r in rows]
    return SLOW_CACHE.get_or_set(f"multi_engine_runs:{limit}", _p)


def multi_engine_totals() -> dict[str, Any]:
    """Exact totals for the comparison page's stat cards. The page used to compute them from the
    LIMITed run list, so "Multi-engine runs" could never read above the limit. A LIMIT may bound a
    list; it must never bound a count."""
    def _p() -> dict[str, Any]:
        r = query(
            """WITH per_run AS (
                 SELECT rf.raw_basename,
                        MAX(COALESCE(m.organism_taxon_id::text, 'name:' || m.organism_name)) AS org,
                        ARRAY_AGG(DISTINCT s.search_engine) AS engines
                   FROM search_raw_files f
                   JOIN raw_files rf ON rf.raw_path = f.raw_path
                   JOIN delimp_searches s ON s.id = f.search_id
                   LEFT JOIN delimp_sample_metadata m ON m.raw_path = f.raw_path
                  GROUP BY rf.raw_basename
                 HAVING COUNT(DISTINCT s.search_engine) > 1)
               SELECT COUNT(*) AS n_runs,
                      MAX(array_length(engines, 1)) AS max_engines,
                      COUNT(DISTINCT org) AS n_organisms,
                      (SELECT COUNT(DISTINCT e) FROM per_run, UNNEST(engines) AS e) AS n_engines
                 FROM per_run""",
            tables=["search_raw_files", "raw_files", "delimp_searches", "delimp_sample_metadata"],
            fetch="one")
        return dict(r) if r else {}
    return SLOW_CACHE.get_or_set("multi_engine_totals", _p)


def resolve_run_key(key: str) -> str:
    """Accept either a real raw_basename or its public pseudonym (run-a3f2c1) and return the real one.

    The public layer sanitises raw_basename before it reaches a browser (app/privacy.py), so the
    identifier a public user clicks is the pseudonym -- and a drill-down keyed on the real name would
    404 for exactly the audience the page is for. raw_files.raw_name_anonymized stores the same
    hash corpus_ingest computed at write time, so the round trip is a lookup, not a reversal: the
    real filename still never leaves the server.
    """
    if not key:
        return key
    if not str(key).startswith("run-"):
        return key
    row = query("SELECT raw_basename FROM raw_files WHERE raw_name_anonymized = %s LIMIT 1",
                (key,), tables=["raw_files"], fetch="one")
    # query() yields dict rows, not tuples.
    return (row["raw_basename"] if row else key)


def engine_run_searches(raw_basename: str) -> list[dict[str, Any]]:
    """Every search that covers one acquisition, with the context needed to compare them fairly.

    n_raw_files matters and is easy to miss: a search over 220 runs brings a far larger spectral
    library to the same acquisition than a search over 9. That is a real advantage but it is not an
    ENGINE difference, so the page shows it rather than letting it masquerade as one.
    """
    rows = query(
        """SELECT s.id::text AS search_id, s.search_name, s.search_engine,
                  s.search_engine_version, s.pipeline_version, s.n_raw_files,
                  s.n_precursors_total, s.n_protein_groups_total, f.n_precursors AS n_in_this_run,
                  s.ingested_at
             FROM search_raw_files f
             JOIN raw_files rf ON rf.raw_path = f.raw_path
             JOIN delimp_searches s ON s.id = f.search_id
            WHERE rf.raw_basename = %s
            ORDER BY s.search_engine, s.ingested_at""",
        (raw_basename,),
        tables=["search_raw_files", "raw_files", "delimp_searches"])
    return [dict(r) for r in rows]


# THE COMPARISON CUT. Applied to every engine alike before anything on the comparison page is
# counted. It exists because the engines do not hand over the same thing: Spectronaut's report is
# already cut experiment-wide, DIA-NN's main report is cut per run only, and FragDIA's
# precursor.parquet holds every row at run-level precursor q <= 1% while the counts FragDIA itself
# reports also require experiment-wide precursor and protein q <= 1% and run protein q <= 5%.
# Counting stored rows as they come overstated FragDIA's protein groups by 51% on one 8-run set
# (3,567 stored, 2,359 reported). A missing value passes: an engine that does not report a level
# is not punished for it. FragDIA's two peptide-level cuts are not stored, so its set here stays
# about 1% larger than its own report (27,005 against 26,746 precursors on that set).
_CMP_GLOBAL_PRECURSOR_Q = 0.01
_CMP_GLOBAL_PROTEIN_Q = 0.01
_CMP_RUN_PROTEIN_Q = 0.05
COMPARISON_CUT = {"global_precursor_q": _CMP_GLOBAL_PRECURSOR_Q,
                  "global_protein_q": _CMP_GLOBAL_PROTEIN_Q,
                  "run_protein_q": _CMP_RUN_PROTEIN_Q,
                  "missing_value": "passes"}


def _over(v, cut) -> bool:
    """True only for a real number above the cut. None and NaN pass. The columns are float32, so a
    stored 0.05 reads back as 0.0500000007: the tolerance keeps a value AT the cut from failing."""
    return v is not None and v == v and v > cut * (1 + 1e-6)


def _engine_protein_rows(search_id: str, raw_basename: str, limit: int = 100000):
    return query(
        """SELECT pr.protein_group, pr.gene, pr.n_unique_peptides,
                  pr.pg_q_value, pr.global_pg_q_value
             FROM delimp_proteins pr
             JOIN raw_files rf ON rf.raw_path = pr.raw_path
            WHERE pr.search_id = %s::uuid AND rf.raw_basename = %s
            LIMIT %s""",
        (search_id, raw_basename, limit),
        tables=["delimp_proteins", "raw_files"], timeout_ms=60000) or []


_PREC_COLS = ("stripped_seq", "charge", "precursor_mz", "rt", "im", "q_value", "intensity",
              "protein_group", "modified_seq_proforma", "global_q_value", "pg_q_value")


class _PrecRow:
    """One precursor row, read like a dict (r["rt"], r.get("rt")) but stored in slots.

    A run searched by three engines is about 500,000 of these. As RealDictRows that was 1.4 GB for
    one page load on a 1.75 GB server, and one visit to a deep run restarted the site
    (2026-12-30). Slots, shared protein-group strings and a shared sequence string for unmodified
    peptides bring the same rows to a fraction of that."""
    __slots__ = _PREC_COLS

    def __init__(self, t, pg_pool):
        (self.stripped_seq, self.charge, self.precursor_mz, self.rt, self.im, self.q_value,
         self.intensity, pg, mod, self.global_q_value, self.pg_q_value) = t
        self.protein_group = pg_pool.setdefault(pg, pg)
        self.modified_seq_proforma = self.stripped_seq if mod == self.stripped_seq else mod

    def __getitem__(self, k):
        return getattr(self, k)

    def get(self, k, default=None):
        return getattr(self, k, default)


def _engine_precursor_rows(search_id: str, raw_basename: str, limit: int = 400000):
    tuples = query(
        """SELECT p.stripped_seq, p.charge, p.precursor_mz, p.rt, p.im, p.q_value,
                  p.intensity, p.protein_group, p.modified_seq_proforma,
                  p.global_q_value, p.pg_q_value
             FROM delimp_precursors p
             JOIN raw_files rf ON rf.raw_path = p.raw_path
            WHERE p.search_id = %s::uuid AND rf.raw_basename = %s
            LIMIT %s""",
        (search_id, raw_basename, limit),
        tables=["delimp_precursors", "raw_files"], timeout_ms=60000, fetch="tuples") or []
    pool: dict = {}
    out = []
    tuples.reverse()                    # then pop from the end: original row order is kept
    while tuples:                       # pop as we go, so tuples and rows never both exist in full
        out.append(_PrecRow(tuples.pop(), pool))
    return out


def _apply_comparison_cut(prec_rows, prot_rows):
    """(precursor rows kept, protein rows kept, counts of what the cut removed).

    Pure, so it is tested without a database. The protein-level experiment-wide q-value lives on
    delimp_proteins, not on the precursor row, so a precursor is dropped through its protein group.
    Doing that as a SQL join over a whole search took more than ten minutes; per run in memory it
    is a set lookup.
    """
    failed = {r["protein_group"] for r in prot_rows
              if r.get("protein_group") is not None and (_over(r.get("global_pg_q_value"), _CMP_GLOBAL_PROTEIN_Q)
              or _over(r.get("pg_q_value"), _CMP_RUN_PROTEIN_Q))}
    kept, n_gq, n_prot = [], 0, 0
    for r in prec_rows:
        if _over(r.get("global_q_value"), _CMP_GLOBAL_PRECURSOR_Q):
            n_gq += 1
        elif _over(r.get("pg_q_value"), _CMP_RUN_PROTEIN_Q) or r.get("protein_group") in failed:
            n_prot += 1
        else:
            kept.append(r)
    prot_kept = [r for r in prot_rows if r["protein_group"] not in failed]
    return kept, prot_kept, {"n_precursor_rows_stored": len(prec_rows),
                             "n_excluded_global_precursor_q": n_gq,
                             "n_excluded_protein_q": n_prot,
                             "n_protein_rows_stored": len(prot_rows),
                             "n_protein_rows_excluded": len(prot_rows) - len(prot_kept)}


# The comparison page makes several requests for one run (the pair, all engines, then each page of
# a drill-down list) and every one needs the same rows. Keeping the current run's rows for a few
# minutes turns five full reads into one. Only ONE run is kept, so the cost is bounded.
import threading as _threading
import time as _time
_RUN_ROWS: dict = {}
_RUN_ROWS_LOCK = _threading.Lock()
_RUN_ROWS_TTL = 600.0
# One comparison at a time. Each holds every engine's rows for a run in memory; two deep runs
# side by side is what the server cannot afford. Requests for the same result wait, then read it
# from the cache instead of computing it again.
_CMP_LOCK = _threading.Lock()
_CMP_WAIT_S = 90.0


def _evict_run_rows(stamp: float) -> None:
    """Free the kept rows when their time is up, even if no later request arrives."""
    with _RUN_ROWS_LOCK:
        if _RUN_ROWS.get("t") == stamp:
            _RUN_ROWS.clear()


# SAVED RESULTS. A finished comparison is small (counts and short lists) but costs a read of every
# engine's rows for the run: about 40 s when the database is quiet, minutes when an ingest is
# running. It only changes when a search covering the run is loaded or reloaded, or when this
# file changes. So it is saved to disk under a name made from exactly those things, and the next
# visitor gets it at once, also after a restart. Off unless a folder is configured or the
# persisted /home/data share exists (Azure), so tests and local runs write nothing.
import hashlib as _hashlib
import json as _json
_CMP_STORE_MAX_FILES = 4000
# A saved result is dropped after this long whatever happens. The file name follows loads and
# reloads, but not a repair that rewrites q-values in place without touching the load time.
_CMP_STORE_MAX_AGE_S = float(os.environ.get("FRAN_CMP_STORE_MAX_AGE_H", "168")) * 3600.0


def _cmp_store_dir():
    d = os.environ.get("FRAN_CMP_STORE_DIR")
    if d is None and os.path.isdir("/home/data"):
        d = "/home/data/engine_cmp_store"
    return d or None


@lru_cache(maxsize=1)
def _cmp_code_stamp() -> str:
    try:
        with open(__file__, "rb") as fh:
            return _hashlib.sha1(fh.read()).hexdigest()[:12]
    except OSError:
        return "nocode"


def _cmp_run_state(run: str):
    """(real run name, the run's searches, state list) or None. The state is what a result depends
    on: which searches cover the run, when each was loaded and how many rows it has here."""
    if not run:
        return None
    try:
        real = resolve_run_key(run)
        searches = engine_run_searches(real)
    except Exception:
        return None
    if len(searches) < 2:
        return None
    state = sorted((str(s["search_id"]), str(s.get("ingested_at")), str(s.get("n_in_this_run")))
                   for s in searches)
    return real, searches, state


def _cmp_state_hash(state) -> str:
    return _hashlib.sha1(_json.dumps(state).encode()).hexdigest()


def _cmp_store_path(key: str, run: str, rs=None):
    """File for this result, or None when saving is off or the run's searches cannot be read."""
    d = _cmp_store_dir()
    if not d or not run:
        return None
    rs = rs or _cmp_run_state(run)
    if not rs:
        return None
    stamp = _hashlib.sha1(_json.dumps([key, rs[2], _cmp_code_stamp()]).encode()).hexdigest()
    return os.path.join(d, stamp + ".json")


# COMPUTED AHEAD. ingest/precompute_engine_comparisons.py fills delimp_engine_comparison for the
# runs the comparison page lists, so the FIRST visit to one of them is a single small read
# instead of every engine's rows. A row is used only while its state matches the run's searches
# now and its result_version matches this code. BUMP THE VERSION whenever the all-engines or pair
# result changes shape or meaning; older rows are then ignored until the job runs again.
_CMP_RESULT_VERSION = 1
_CMP_PRE_OFF_UNTIL = [0.0]


def _cmp_pair_names(searches, engine_a: str, engine_b: str):
    """The pair a request resolves to, by the same rule engine_comparison applies."""
    names = sorted({s["search_engine"] for s in searches})
    a = engine_a if engine_a in names else names[0]
    b = engine_b if engine_b in names else next((n for n in names if n != a), "")
    return a, b


def _cmp_pre_read(rs, pre, run: str):
    """The computed-ahead result for this request, or None. Never raises: before the table exists,
    or when the database is slow, the caller simply computes as before."""
    if not rs or not pre or _time.time() < _CMP_PRE_OFF_UNTIL[0]:
        return None
    real, searches, state = rs
    kind, a, b = pre
    if kind == "pair":
        a, b = _cmp_pair_names(searches, a, b)
    try:
        row = query(
            """SELECT result FROM delimp_engine_comparison
                WHERE raw_basename = %s AND kind = %s AND engine_a = %s AND engine_b = %s
                  AND state_hash = %s AND result_version = %s""",
            (real, kind, a, b, _cmp_state_hash(state), _CMP_RESULT_VERSION),
            tables=["delimp_engine_comparison"], fetch="one", timeout_ms=5000)
    except Exception as e:
        # No table yet: stop asking for ten minutes. A timeout or a busy pool is no reason to
        # switch this off for every run; that is exactly when a stored result is worth most.
        if "does not exist" in str(e) or type(e).__name__ == "UndefinedTable":
            _CMP_PRE_OFF_UNTIL[0] = _time.time() + 600.0
        return None
    val = row.get("result") if row else None
    if isinstance(val, str):
        try:
            val = _json.loads(val)
        except ValueError:
            return None
    if not isinstance(val, dict) or not val or val.get("error"):
        return None
    if "raw_basename" in val:
        val["raw_basename"] = run        # the name the caller used (public key or real name)
    return val


def _cmp_store_read(path):
    if not path:
        return None
    try:
        if _time.time() - os.path.getmtime(path) > _CMP_STORE_MAX_AGE_S:
            return None
        with open(path, "r", encoding="utf-8") as fh:
            val = _json.load(fh)
        return val if isinstance(val, dict) and val else None
    except (OSError, ValueError):
        return None


def _cmp_store_write(path, value) -> None:
    """Best effort: a full disk or an unwritable folder must never fail the request."""
    if not path or not isinstance(value, dict) or not value:
        return
    if value.get("error") or value.get("busy") or value.get("_partial"):
        return
    tmp = f"{path}.{os.getpid()}.{_threading.get_ident()}.tmp"
    try:
        from fastapi.encoders import jsonable_encoder
        d = os.path.dirname(path)
        os.makedirs(d, exist_ok=True)
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                _json.dump(jsonable_encoder(value), fh)
            os.replace(tmp, path)
        except Exception:
            try:
                os.remove(tmp)                         # no half-written file left behind
            except OSError:
                pass
            return
        names = [n for n in os.listdir(d) if n.endswith(".json")]
        if len(names) > _CMP_STORE_MAX_FILES:          # oldest out; results for reloaded
            full = sorted((os.path.join(d, n) for n in names), key=os.path.getmtime)  # searches end here
            for old in full[:len(full) - _CMP_STORE_MAX_FILES]:
                try:
                    os.remove(old)
                except OSError:
                    pass
    except Exception:
        pass


def _cmp_cached(key: str, producer, run: str = "", pre=None):
    hit = SLOW_CACHE.cached(key)
    if hit is not None:
        return hit
    rs = _cmp_run_state(run) if (pre or _cmp_store_dir()) else None
    ahead = _cmp_pre_read(rs, pre, run)
    if ahead is not None:
        SLOW_CACHE.put(key, ahead)
        return ahead
    path = _cmp_store_path(key, run, rs)
    saved = _cmp_store_read(path)
    if saved is not None:
        SLOW_CACHE.put(key, saved)
        return saved
    # Bounded wait: a cold deep run can hold the lock for minutes, and every waiter is a parked
    # server thread. Past the bound the caller is told to retry; nothing is cached.
    if not _CMP_LOCK.acquire(timeout=_CMP_WAIT_S):
        return {"error": "The server is busy computing another engine comparison. "
                         "Try again in a minute.", "busy": True}
    try:
        again = SLOW_CACHE.cached(key)
        if again is not None:
            return again
        val = SLOW_CACHE.get_or_set(key, producer)
        _cmp_store_write(path, val)
        return val
    finally:
        _CMP_LOCK.release()


def _engine_run_rows(search_id: str, raw_basename: str):
    """One search's rows for ONE acquisition after the comparison cut: (precursors, proteins,
    counts). Every comparison endpoint goes through here so they cannot disagree on membership."""
    key = (str(search_id), raw_basename)
    now = _time.time()
    with _RUN_ROWS_LOCK:
        if _RUN_ROWS.get("run") != raw_basename or now - _RUN_ROWS.get("t", 0) > _RUN_ROWS_TTL:
            _RUN_ROWS.clear()           # rows of ONE run at a time: memory stays bounded
            _RUN_ROWS.update(run=raw_basename, t=now, data={})
            tm = _threading.Timer(_RUN_ROWS_TTL, _evict_run_rows, args=(now,))
            tm.daemon = True
            tm.start()
        hit = _RUN_ROWS["data"].get(key)
    if hit is not None:
        return hit
    val = _apply_comparison_cut(_engine_precursor_rows(search_id, raw_basename),
                                _engine_protein_rows(search_id, raw_basename))
    with _RUN_ROWS_LOCK:
        if _RUN_ROWS.get("run") == raw_basename:
            _RUN_ROWS["data"][key] = val
    return val


def _engine_precursors(search_id: str, raw_basename: str):
    """One search's precursors for ONE acquisition, after the comparison cut."""
    return _engine_run_rows(search_id, raw_basename)[0]


def _engine_proteins(search_id: str, raw_basename: str):
    """One search's PROTEIN rows for one acquisition, after the comparison cut. delimp_proteins
    carries the gene, which delimp_precursors does not, and gene is the only protein-level unit
    that survives the engines' different grouping conventions."""
    return _engine_run_rows(search_id, raw_basename)[1]


def _il(seq: str) -> str:
    """I/L-collapsed sequence. Isoleucine and leucine are isobaric -- no mass spectrometer can tell
    them apart -- so two engines can legitimately spell the same molecule differently."""
    return (seq or "").replace("I", "L")


def _accessions(pg: str) -> set[str]:
    """Protein group string -> its accession set. See trap 2 above: engines package groups
    differently, so accessions are the only comparable unit."""
    return {a.strip() for a in str(pg or "").split(";") if a.strip()}


def engine_comparison_all(raw_basename: str) -> dict[str, Any]:
    """EVERY engine that searched one acquisition, in one view — not a pair.

    The pairwise view answers "A vs B", which is the wrong question when three engines ran the same
    file: the interesting quantities are how many identifications ALL of them agree on, how many
    each one claims alone, and — the part a pair can never show — how often two engines agree
    against the third. That last one is the useful signal, because two independent algorithms
    agreeing is much stronger evidence than one engine's confidence score.

    So the core output is an UpSet-style breakdown: a count for every non-empty COMBINATION of
    engines, keyed on the exact set that found each precursor. With 3 engines that is 7 buckets,
    which is the whole picture rather than three separate pairwise slices of it.

    Everything is computed on the SAME raw file, so sample, instrument and gradient are held
    constant and software is the only variable.
    """
    def _p() -> dict[str, Any]:
        import math
        from itertools import combinations
        real_rb = resolve_run_key(raw_basename)
        searches = engine_run_searches(real_rb)
        if len(searches) < 2:
            return {"raw_basename": raw_basename, "error": "fewer than two searches cover this run"}
        by_engine: dict[str, dict] = {}
        for s in searches:                       # newest search wins per engine
            by_engine[s["search_engine"]] = s
        # 2**n combinations are enumerated below, so refuse a pathological n rather than melt.
        names = sorted(by_engine)[:6]

        rows: dict[str, list] = {}
        cut_prot: dict[str, list] = {}
        cut_n: dict[str, dict] = {}
        for e in names:
            rows[e], cut_prot[e], cut_n[e] = _engine_run_rows(by_engine[e]["search_id"], real_rb)
        names = [e for e in names if rows.get(e)]
        if len(names) < 2:
            return {"raw_basename": raw_basename, "error": "no precursors for at least two engines"}

        prec = {e: {(r["stripped_seq"], r["charge"]) for r in rows[e]} for e in names}
        pep = {e: {r["stripped_seq"] for r in rows[e]} for e in names}
        pep_il = {e: {_il(x) for x in pep[e]} for e in names}
        prot = {e: set().union(*[_accessions(r["protein_group"]) for r in rows[e]]) if rows[e]
                else set() for e in names}

        # Protein-level comparison needs THREE units, because the engines do not report proteins the
        # same way and an accession-set comparison silently punishes that difference rather than
        # showing it. Measured on one dog run:
        #
        #   diann        1,012 groups, 293 multi-accession, 1,522 accessions,   931 genes
        #   fragpipe       842 groups,   0 multi-accession,   842 accessions,   773 genes
        #   spectronaut  1,365 groups, 475 multi-accession, 2,222 accessions, 1,255 genes
        #
        # FragPipe never emits a group with more than one accession -- its bundled DIA-NN runs with
        # --no-prot-inf, so it performs no protein inference at that step. Comparing accession SETS
        # therefore counts Spectronaut's extra group members as disagreement when they are a
        # reporting convention: 19% agreement by accession against 38% by gene. Genes are the
        # fairest cross-engine unit; the group SHAPE is reported alongside so the convention itself
        # is visible instead of being mistaken for a result.
        prot_rows = {e: cut_prot[e] for e in names}
        genes, shape = {}, {}
        for e in names:
            g = set()
            n_multi = n_acc = 0
            for r in prot_rows[e]:
                if r.get("gene"):
                    g.update(x.strip() for x in str(r["gene"]).replace(",", ";").split(";") if x.strip())
                accs = _accessions(r.get("protein_group"))
                n_acc += len(accs)
                if len(accs) > 1:
                    n_multi += 1
            genes[e] = g
            ng = len(prot_rows[e])
            shape[e] = {"engine": e, "n_groups": ng, "n_multi_accession": n_multi,
                        "pct_multi": round(100.0 * n_multi / ng, 1) if ng else None,
                        "n_accessions": n_acc,
                        "accessions_per_group": round(n_acc / ng, 2) if ng else None,
                        "n_genes": len(g)}

        def upset(sets: dict[str, set]) -> list[dict[str, Any]]:
            """One bucket per exact membership set. A key is counted in exactly one bucket, so the
            buckets sum to the union — which is what makes them readable as a breakdown."""
            universe = set().union(*sets.values())
            owner: dict[frozenset, int] = {}
            for k in universe:
                who = frozenset(e for e in sets if k in sets[e])
                owner[who] = owner.get(who, 0) + 1
            out = []
            for who, n in owner.items():
                out.append({"engines": sorted(who), "n_engines": len(who), "n": n})
            out.sort(key=lambda x: (-x["n_engines"], -x["n"]))
            return out

        def by_k(sets: dict[str, set]) -> dict[str, int]:
            universe = set().union(*sets.values())
            h: dict[str, int] = {}
            for k in universe:
                c = str(sum(1 for e in sets if k in sets[e]))
                h[c] = h.get(c, 0) + 1
            return dict(sorted(h.items(), key=lambda x: -int(x[0])))

        def jac(sets: dict[str, set]) -> list[dict[str, Any]]:
            out = []
            for a, b in combinations(names, 2):
                u = len(sets[a] | sets[b])
                out.append({"a": a, "b": b, "shared": len(sets[a] & sets[b]),
                            "jaccard": round(len(sets[a] & sets[b]) / u, 4) if u else None})
            return out

        # Quantitation is intrinsically a PAIR question -- a correlation and a scale offset need two
        # axes -- so the N-way answer is not one number but the full matrix. Computing every pair
        # here is what removes the "pick two" step: the page can show all of them at once.
        rowd = {e: {(r["stripped_seq"], r["charge"]): r for r in rows[e]} for e in names}

        def _pair_quant(a: str, b: str) -> dict[str, Any]:
            shared = set(rowd[a]) & set(rowd[b])
            xs, ys = [], []
            for k in shared:
                ia, ib = rowd[a][k].get("intensity"), rowd[b][k].get("intensity")
                if ia and ib and ia > 0 and ib > 0:
                    xs.append(math.log10(ia)); ys.append(math.log10(ib))
            r = None
            if len(xs) > 10:
                n = len(xs); mx = sum(xs)/n; my = sum(ys)/n
                cov = sum((x-mx)*(y-my) for x, y in zip(xs, ys))
                vx = math.sqrt(sum((x-mx)**2 for x in xs)); vy = math.sqrt(sum((y-my)**2 for y in ys))
                r = cov/(vx*vy) if vx and vy else None
            ratios = sorted(x - y for x, y in zip(xs, ys))
            med = ratios[len(ratios)//2] if ratios else None

            def phys(field, tol):
                ds = sorted(rowd[a][k][field] - rowd[b][k][field] for k in shared
                            if rowd[a][k].get(field) is not None and rowd[b][k].get(field) is not None)
                if len(ds) < 10:
                    return None
                return {"n": len(ds), "median_delta": ds[len(ds)//2],
                        "within_tol_pct": 100.0*sum(1 for x in ds if abs(x) < tol)/len(ds)}

            return {"a": a, "b": b, "n_shared": len(shared), "n_quantified": len(xs),
                    "r2": (r*r if r is not None else None),
                    "fold_offset": (10**med if med is not None else None),
                    "rt": phys("rt", 1.0), "im": phys("im", 0.05)}

        # THE N-WAY FORM OF "is the extra depth real?". The pairwise panel asks whether engine A's
        # unique identifications are weaker than the ones it shares with B. The better question,
        # and the one that needs no pair at all: does identification QUALITY track how many engines
        # agree? Group every precursor by consensus level and report what each level looks like.
        #
        # If the k=1 population sits at the same intensity and q-value as k=N, the extra depth is
        # simply found. If it clusters near the noise floor, engines are reaching deeper -- a
        # legitimate choice, but not the same claim.
        #
        # Intensity is taken RELATIVE TO EACH ENGINE'S OWN MEDIAN before pooling. The engines do
        # not share a scale (median protein intensity 2,131 in Spectronaut against 291,239 in
        # DIA-NN, 2026-12-29), so pooling raw values made a group look weak or strong according to
        # which engine contributed its rows, not how strong the signals were.
        eng_med: dict[str, float] = {}
        for e in names:
            v = sorted(math.log10(r["intensity"]) for r in rowd[e].values()
                       if r.get("intensity") and r["intensity"] > 0)
            if v:
                eng_med[e] = v[len(v)//2]
        consensus = []
        seen_keys: dict[tuple, int] = {}
        for e in names:
            for k in prec[e]:
                seen_keys[k] = seen_keys.get(k, 0) + 1
        for k_level in range(len(names), 0, -1):
            ints, qs = [], []
            for e in names:
                for key, r in rowd[e].items():
                    if seen_keys.get(key) != k_level:
                        continue
                    if r.get("intensity") and r["intensity"] > 0 and e in eng_med:
                        ints.append(math.log10(r["intensity"]) - eng_med[e])
                    if r.get("q_value") is not None:
                        qs.append(r["q_value"])
            n_keys = sum(1 for v in seen_keys.values() if v == k_level)
            ints.sort(); qs.sort()
            consensus.append({
                "n_engines": k_level, "n_precursors": n_keys,
                "median_log10_intensity": (ints[len(ints)//2] if ints else None),
                "median_q": (qs[len(qs)//2] if qs else None),
                "intensity_relative_to_engine_median": True,
                "n_quantified": len(ints)})

        core_prec = set.intersection(*prec.values())
        core_pep = set.intersection(*pep.values())
        core_pep_il = set.intersection(*pep_il.values())

        engines_out = []
        for e in names:
            others_p = set().union(*[prec[o] for o in names if o != e])
            others_q = set().union(*[pep[o] for o in names if o != e])
            s = by_engine[e]
            engines_out.append({
                "engine": e,
                "search_name": s.get("search_name"),
                "search_engine_version": s.get("search_engine_version"),
                "n_precursors": len(prec[e]), "n_peptides": len(pep[e]),
                "n_protein_accessions": len(prot[e]),
                "n_unique_precursors": len(prec[e] - others_p),
                "n_unique_peptides": len(pep[e] - others_q),
            })

        return {
            "raw_basename": raw_basename,
            "n_engines": len(names),
            "engines": engines_out,
            "precursor": {"union": len(set().union(*prec.values())), "core": len(core_prec),
                          "by_k": by_k(prec), "upset": upset(prec)},
            "peptide": {"union": len(set().union(*pep.values())), "core": len(core_pep),
                        "core_il": len(core_pep_il),
                        "rescued_by_il": len(core_pep_il) - len(core_pep),
                        "by_k": by_k(pep), "upset": upset(pep)},
            "protein": {"union": len(set().union(*prot.values())),
                        "core": len(set.intersection(*prot.values())) if prot else 0,
                        "by_k": by_k(prot), "upset": upset(prot)},
            "gene": ({"union": len(set().union(*genes.values())),
                      "core": len(set.intersection(*genes.values())),
                      "by_k": by_k(genes), "upset": upset(genes)}
                     if all(genes.values()) else None),
            "group_shape": [shape[e] for e in names],
            "comparison_cut": dict(COMPARISON_CUT,
                                   by_engine=[dict(cut_n[e], engine=e) for e in names]),
            "pairwise": {"precursor": jac(prec), "peptide": jac(pep)},
            "quant_matrix": [_pair_quant(a, b) for a, b in combinations(names, 2)],
            "consensus_quality": consensus,
        }

    return _cmp_cached(f"engine_comparison_all:{raw_basename}", _p, raw_basename, ("all", "", ""))


def engine_comparison(raw_basename: str, engine_a: str = "", engine_b: str = "") -> dict[str, Any]:
    """Full two-engine comparison for ONE acquisition: agreement at every level, quantitative
    correlation, physical-measurement agreement, and a profile of what each engine uniquely claims.

    Everything is computed on the SAME raw file, so sample, instrument and gradient are held
    constant and the only variable left is the software.
    """
    def _p() -> dict[str, Any]:
        import math
        searches = engine_run_searches(resolve_run_key(raw_basename))
        if len(searches) < 2:
            return {"raw_basename": raw_basename, "error": "fewer than two searches cover this run"}
        by_engine: dict[str, dict] = {}
        for s in searches:                       # newest search wins per engine
            by_engine[s["search_engine"]] = s
        names = sorted(by_engine)
        a_name = engine_a if engine_a in by_engine else names[0]
        b_name = engine_b if engine_b in by_engine else next(n for n in names if n != a_name)
        A, B = by_engine[a_name], by_engine[b_name]

        real_rb = resolve_run_key(raw_basename)
        ra = _engine_precursors(A["search_id"], real_rb)
        rb = _engine_precursors(B["search_id"], real_rb)
        if not ra or not rb:
            return {"raw_basename": raw_basename, "error": "no precursors for one of the searches"}

        da = {(r["stripped_seq"], r["charge"]): r for r in ra}
        db_ = {(r["stripped_seq"], r["charge"]): r for r in rb}
        ka, kb = set(da), set(db_)
        both = ka & kb

        pa, pb = {k[0] for k in ka}, {k[0] for k in kb}
        pa_il, pb_il = {_il(x) for x in pa}, {_il(x) for x in pb}

        # charge disagreement among peptides BOTH engines found
        cha: dict[str, set] = {}
        chb: dict[str, set] = {}
        for sq, ch in ka:
            cha.setdefault(sq, set()).add(ch)
        for sq, ch in kb:
            chb.setdefault(sq, set()).add(ch)
        common = set(cha) & set(chb)
        diff_charge = sum(1 for k in common if cha[k] != chb[k])
        no_shared_charge = sum(1 for k in common if not (cha[k] & chb[k]))

        # quantitation: correlation AND scale offset, reported separately on purpose
        xs, ys = [], []
        for k in both:
            ia, ib = da[k]["intensity"], db_[k]["intensity"]
            if ia and ib and ia > 0 and ib > 0:
                xs.append(math.log10(ia)); ys.append(math.log10(ib))
        r = None
        if len(xs) > 10:
            n = len(xs); mx = sum(xs)/n; my = sum(ys)/n
            cov = sum((x-mx)*(y-my) for x, y in zip(xs, ys))
            vx = math.sqrt(sum((x-mx)**2 for x in xs)); vy = math.sqrt(sum((y-my)**2 for y in ys))
            r = cov/(vx*vy) if vx and vy else None
        ratios = sorted(x-y for x, y in zip(xs, ys))
        med_ratio = ratios[len(ratios)//2] if ratios else None

        def _phys(field, tol):
            ds = sorted(da[k][field] - db_[k][field] for k in both
                        if da[k][field] is not None and db_[k][field] is not None)
            if len(ds) < 10:
                return None
            return {"n": len(ds), "median_delta": ds[len(ds)//2],
                    "within_tol_pct": 100.0*sum(1 for x in ds if abs(x) < tol)/len(ds), "tol": tol}

        def _profile(keys, src):
            ints = [src[k]["intensity"] for k in keys if src[k]["intensity"]]
            qs = [src[k]["q_value"] for k in keys if src[k]["q_value"] is not None]
            if not keys:
                return None
            ints.sort(); qs.sort()
            return {"n": len(keys),
                    "median_log10_intensity": (math.log10(ints[len(ints)//2]) if ints else None),
                    "median_q": (qs[len(qs)//2] if qs else None),
                    "median_length": sorted(len(k[0]) for k in keys)[len(keys)//2],
                    "pct_charge_2": 100.0*sum(1 for k in keys if k[1] == 2)/len(keys)}

        # proteins: naive string match vs accession match, so the artifact is visible not hidden
        def _prot(rows, by_acc):
            m: dict[str, set] = {}
            for r_ in rows:
                pg = r_["protein_group"]
                if not pg:
                    continue
                for key in (_accessions(pg) if by_acc else {pg}):
                    m.setdefault(key, set()).add(r_["stripped_seq"])
            return m
        prot = {}
        for label, by_acc in (("by_group_string", False), ("by_accession", True)):
            ma, mb = _prot(ra, by_acc), _prot(rb, by_acc)
            for minpep in (1, 2):
                sa = {k for k, v in ma.items() if len(v) >= minpep}
                sb = {k for k, v in mb.items() if len(v) >= minpep}
                prot[f"{label}_min{minpep}"] = {
                    "both": len(sa & sb), "only_a": len(sa - sb), "only_b": len(sb - sa),
                    "jaccard": (len(sa & sb)/len(sa | sb)) if (sa | sb) else 0.0}

        return {
            "raw_basename": raw_basename,
            "comparison_cut": dict(COMPARISON_CUT),
            "engine_a": {**A, "engine": a_name}, "engine_b": {**B, "engine": b_name},
            "precursor": {"both": len(both), "only_a": len(ka - kb), "only_b": len(kb - ka),
                          "jaccard": len(both)/len(ka | kb) if (ka | kb) else 0.0},
            "peptide": {"both": len(pa & pb), "only_a": len(pa - pb), "only_b": len(pb - pa),
                        "jaccard": len(pa & pb)/len(pa | pb) if (pa | pb) else 0.0,
                        "both_il": len(pa_il & pb_il),
                        "rescued_by_il": len(pa_il & pb_il) - len(pa & pb)},
            "charge": {"peptides_found_by_both": len(common), "charge_sets_differ": diff_charge,
                       "no_shared_charge": no_shared_charge},
            "quant": {"n": len(xs), "pearson_r": r, "r2": (r*r if r is not None else None),
                      "median_log10_ratio": med_ratio,
                      "fold_offset": (10**med_ratio if med_ratio is not None else None)},
            "rt": _phys("rt", 1.0), "im": _phys("im", 0.05),
            # Each engine's unique set is compared with the shared set ON THAT ENGINE'S OWN SCALE.
            # "shared" alone (engine A's values) beside "only_b" (engine B's values) compared two
            # scales and read the unit difference as weakness.
            "profile": {"shared": _profile(both, da), "only_a": _profile(ka - kb, da),
                        "shared_b": _profile(both, db_), "only_b": _profile(kb - ka, db_)},
            "protein": prot,
        }
    return _cmp_cached(f"engine_comparison:{raw_basename}:{engine_a}:{engine_b}", _p, raw_basename,
                       ("pair", engine_a, engine_b))


def engine_run_xic(raw_basename: str, per_class: int = 8) -> dict[str, Any]:
    """Example chromatograms for one acquisition, split by how many engines found the peptide.

    WHAT THIS CAN AND CANNOT SHOW, because the distinction decides how the panel must be labelled:
    every engine's XIC export covers only the precursors THAT ENGINE REPORTED. DIA-NN's --xic writes
    its identification list; Spectronaut's .xic.db does the same. So for a peptide only one engine
    found, only that engine has a trace -- and its absence elsewhere means "not reported here",
    NEVER "no signal there". A shared peptide can be overlaid honestly; a unique one cannot, and the
    UI must say so rather than let the layout imply an engine looked and saw nothing.
    """
    def _p() -> dict[str, Any]:
        real_rb = resolve_run_key(raw_basename)
        rows = query(
            """
            WITH found AS (
              SELECT p.stripped_seq, p.charge, count(DISTINCT s.search_engine) AS n_eng,
                     string_agg(DISTINCT s.search_engine, ',' ORDER BY s.search_engine) AS engines
                FROM delimp_precursors p
                JOIN delimp_searches s ON s.id = p.search_id
                JOIN raw_files rf ON rf.raw_path = p.raw_path
               WHERE rf.raw_basename = %s
               GROUP BY 1, 2)
            SELECT x.stripped_seq, x.modified_seq, x.charge, x.engine, x.precursor_mz,
                   x.rt_apex, x.ms1_apex, x.n_fragments_total, x.ms1, x.fragments,
                   x.trace_rt_basis,
                   COALESCE(f.n_eng, 0) AS n_eng, f.engines
              FROM delimp_precursor_xic x
              LEFT JOIN found f ON f.stripped_seq = x.stripped_seq AND f.charge = x.charge
             -- NOTE: no trace_rt_basis guard here, unlike peptide_xic(). `run` is populated only
             -- on per-run rows, and ALL 18,634 'absolute' rows have it -- so this endpoint reads
             -- the per-run lane, whose fragments[].rel_intensity is apex/max(apex) derived from
             -- the trace itself (ingest/ingest_perrun_xic.py:106), NOT a library value. _trim()
             -- below passes the fragment dicts through whole, so that self-referential number is
             -- shipped to clients. Nothing renders it today; do NOT start plotting it against
             -- these same traces without reading the comment in peptide_xic() first.
             WHERE x.run = %s AND x.ms1 IS NOT NULL
             ORDER BY x.ms1_apex DESC NULLS LAST
             LIMIT 400
            """,
            (real_rb, real_rb),
            tables=["delimp_precursor_xic", "delimp_precursors", "delimp_searches", "raw_files"],
            timeout_ms=20000) or []
        if not rows:
            return {"raw_basename": raw_basename, "shared": [], "unique": [], "n_available": 0}

        # The number of engines on this run comes from the searches, not from the sampled rows.
        # Taken from the sample (400 rows by MS1 apex), a run with 3 engines whose strongest
        # traces were all found by 2 was headed "found by all 2 engines".
        try:
            n_searched = len({x["search_engine"] for x in engine_run_searches(raw_basename)})
        except Exception:  # noqa: BLE001
            n_searched = 0
        n_eng_on_run = max(n_searched, max((r["n_eng"] or 0) for r in rows))

        def _trim(r):
            """Downsample nothing, but keep only what a sparkline needs: a trace is ~50 points and
            a precursor has ~6 fragments, so the payload is already small. Fragments are ordered
            strongest-first so a panel showing three shows the three that matter."""
            frs = r["fragments"] or []
            if isinstance(frs, list):
                frs = sorted(frs, key=lambda f: -(f.get("apex") or 0))[:6]
            return {"stripped_seq": r["stripped_seq"], "modified_seq": r["modified_seq"],
                    "charge": r["charge"], "engine": r["engine"], "precursor_mz": r["precursor_mz"],
                    "rt_apex": r["rt_apex"], "ms1_apex": r["ms1_apex"],
                    "n_fragments_total": r["n_fragments_total"],
                    "n_engines": r["n_eng"], "engines": (r["engines"] or "").split(",") if r["engines"] else [],
                    # Published so a consumer can tell WHICH meaning fragments[].rel_intensity has,
                    # because this one column carries two incompatible ones:
                    #   'absolute'          -> apex / max(apex), derived from THESE SAME traces
                    #                          (ingest/ingest_perrun_xic.py:106). Self-referential:
                    #                          mirror-plotting it against these traces compares a
                    #                          thing with itself and always looks like a match.
                    #   anything else/NULL  -> the library Relative.Intensity (xic_ingest.py:187)
                    #                          or Spectronaut frg_rel (sne_xic_ingest.py:127),
                    #                          an INDEPENDENT value that may honestly be compared.
                    # Chosen over stripping rel_intensity outright: this endpoint is consumed by
                    # clients we cannot enumerate (MCP, exports, federation), so removing a field
                    # breaks unknown callers while labelling it breaks none. Stripping can follow
                    # once the consumer set is known.
                    "trace_rt_basis": r["trace_rt_basis"],
                    "ms1": r["ms1"] or [], "fragments": frs}

        shared, uniq = [], []
        for r in rows:
            b = shared if (r["n_eng"] or 0) >= n_eng_on_run and n_eng_on_run > 1 else (
                uniq if (r["n_eng"] or 0) == 1 else None)
            if b is not None and len(b) < per_class:
                b.append(_trim(r))
            if len(shared) >= per_class and len(uniq) >= per_class:
                break
        return {"raw_basename": raw_basename, "n_engines_on_run": n_eng_on_run,
                "n_available": len(rows), "shared": shared, "unique": uniq,
                "engines_with_traces": sorted({r["engine"] for r in rows if r["engine"]})}

    return SLOW_CACHE.get_or_set(f"engine_run_xic:{raw_basename}:{per_class}", _p)


def engine_combo_peptides(raw_basename: str, engines: str = "", limit: int = 50,
                          offset: int = 0) -> dict[str, Any]:
    """The precursors found by EXACTLY this set of engines and no others.

    This is what makes the UpSet bars answerable rather than decorative: a bar says 4,265
    precursors were found by diann+spectronaut but not fragpipe, and clicking it should show which
    ones. The pairwise peptide lists cannot express that -- "only_a" is defined against a chosen
    partner, so a three-engine bucket has no pairwise form at all.

    EXACTLY is load-bearing. A precursor found by all three is NOT in the diann+spectronaut bucket,
    which is what keeps the buckets summing to the union and the counts matching the bars.
    """
    def _p() -> dict[str, Any]:
        want = {e.strip().lower() for e in engines.split(",") if e.strip()}
        if not want:
            return {"rows": [], "total": 0, "engines": []}
        real_rb = resolve_run_key(raw_basename)
        searches = engine_run_searches(real_rb)
        by_engine: dict[str, dict] = {}
        for s in searches:
            by_engine[s["search_engine"]] = s
        names = sorted(by_engine)
        if not want.issubset(set(names)):
            return {"rows": [], "total": 0, "engines": sorted(want),
                    "error": "those engines did not all search this run"}

        rows = {e: _engine_precursors(by_engine[e]["search_id"], real_rb) or [] for e in names}
        keyed = {e: {(r["stripped_seq"], r["charge"]): r for r in rows[e]} for e in names}
        hit = []
        for k in set().union(*[set(keyed[e]) for e in names]):
            who = {e for e in names if k in keyed[e]}
            if who == want:
                # report from the strongest engine that saw it, so intensity is not an arbitrary pick
                best = max(who, key=lambda e: (keyed[e][k].get("intensity") or 0))
                r = keyed[best][k]
                hit.append({"stripped_seq": r["stripped_seq"], "charge": r["charge"],
                            "precursor_mz": r.get("precursor_mz"), "rt": r.get("rt"),
                            "im": r.get("im"), "q_value": r.get("q_value"),
                            "intensity": r.get("intensity"),
                            "protein_group": r.get("protein_group"), "from_engine": best})
        hit.sort(key=lambda x: -(x["intensity"] or 0))
        off = max(0, int(offset)); lim = min(int(limit), 200)
        return {"rows": hit[off:off + lim], "total": len(hit), "offset": off, "limit": lim,
                "engines": sorted(want), "n_engines_on_run": len(names)}

    return _cmp_cached(
        f"engine_combo:{raw_basename}:{engines}:{limit}:{offset}", _p, raw_basename)


def engine_disagreement_peptides(raw_basename: str, engine_a: str = "", engine_b: str = "",
                                 mode: str = "only_a", limit: int = 200,
                                 offset: int = 0) -> dict[str, Any]:
    """The peptides themselves, not just the counts.

    mode:
      only_a / only_b  -- claimed by one engine and not the other. The interesting question is not
                          that they differ but WHETHER THE UNIQUE ONES ARE WEAKER: on the dog set
                          the shared precursors sit at median log10 intensity 4.15 while
                          Spectronaut-only sit at 1.90, i.e. the extra depth is at the noise floor.
                          Each row carries its own intensity and q so that is checkable per peptide.
      charge           -- found by both engines but at DIFFERENT charge states. These read as
                          misses under a (sequence, charge) key while actually being agreement.
      il               -- same molecule, different I/L spelling. Rare but it can move a peptide
                          between a real protein and a contaminant.
      shared           -- found by both, for reference.
    """
    def _p() -> dict[str, Any]:
        searches = engine_run_searches(resolve_run_key(raw_basename))
        by_engine = {s["search_engine"]: s for s in searches}
        names = sorted(by_engine)
        if len(names) < 2:
            return {"rows": [], "total": 0}
        a_name = engine_a if engine_a in by_engine else names[0]
        b_name = engine_b if engine_b in by_engine else next(n for n in names if n != a_name)
        real_rb = resolve_run_key(raw_basename)
        ra = _engine_precursors(by_engine[a_name]["search_id"], real_rb)
        rb = _engine_precursors(by_engine[b_name]["search_id"], real_rb)
        da = {(r["stripped_seq"], r["charge"]): r for r in ra}
        db_ = {(r["stripped_seq"], r["charge"]): r for r in rb}
        ka, kb = set(da), set(db_)
        rows: list[dict[str, Any]] = []

        if mode in ("only_a", "only_b", "shared"):
            keys = {"only_a": ka - kb, "only_b": kb - ka, "shared": ka & kb}[mode]
            src = db_ if mode == "only_b" else da
            other = db_ if mode == "shared" else None
            for k in keys:
                r_ = src[k]
                row = {"stripped_seq": k[0], "charge": k[1],
                       "modified_seq": r_.get("modified_seq_proforma"),
                       "precursor_mz": r_.get("precursor_mz"), "rt": r_.get("rt"),
                       "im": r_.get("im"), "q_value": r_.get("q_value"),
                       "intensity": r_.get("intensity"), "protein_group": r_.get("protein_group")}
                if other is not None and k in other:
                    row["intensity_b"] = other[k]["intensity"]
                    row["rt_b"] = other[k]["rt"]
                    row["q_value_b"] = other[k]["q_value"]
                rows.append(row)
            rows.sort(key=lambda r_: (r_["intensity"] or 0), reverse=True)

        elif mode == "charge":
            cha: dict[str, set] = {}
            chb: dict[str, set] = {}
            for sq, ch in ka:
                cha.setdefault(sq, set()).add(ch)
            for sq, ch in kb:
                chb.setdefault(sq, set()).add(ch)
            for sq in set(cha) & set(chb):
                if cha[sq] != chb[sq]:
                    best = max((da[(sq, c)] for c in cha[sq]), key=lambda r_: r_["intensity"] or 0)
                    rows.append({"stripped_seq": sq,
                                 "charges_a": sorted(cha[sq]), "charges_b": sorted(chb[sq]),
                                 "shared_charge": bool(cha[sq] & chb[sq]),
                                 "protein_group": best.get("protein_group"),
                                 "rt": best.get("rt"), "intensity": best.get("intensity")})
            # the ones with NO shared charge first: those are the ones a naive key miscounts
            rows.sort(key=lambda r_: (r_["shared_charge"], -(r_["intensity"] or 0)))

        elif mode == "il":
            ia = {_il(sq): sq for sq, _ in ka}
            ib = {_il(sq): sq for sq, _ in kb}
            for coll in set(ia) & set(ib):
                if ia[coll] != ib[coll]:
                    rows.append({"collapsed": coll, "spelling_a": ia[coll], "spelling_b": ib[coll]})

        total = len(rows)
        # Page in the ranked list rather than re-ranking per page: the ordering is computed over the
        # whole population (that is what makes "are the unique ones weaker?" answerable), so a page
        # is a window onto one stable ranking, not a fresh query.
        off = max(0, int(offset))
        return {"rows": rows[off:off + min(int(limit), MAX_PAGE)], "total": total,
                "offset": off, "limit": min(int(limit), MAX_PAGE),
                "engine_a": a_name, "engine_b": b_name, "mode": mode}
    return _cmp_cached(
        f"engine_disagree:{raw_basename}:{engine_a}:{engine_b}:{mode}:{limit}:{offset}", _p, raw_basename)


def engine_species_summary(limit: int = 60) -> list[dict[str, Any]]:
    """Multi-engine coverage grouped by ORGANISM -- the entry point for 'which species do we have
    cross-engine evidence for?'. Cheap: search_raw_files + sample_metadata only."""
    def _p() -> list[dict[str, Any]]:
        rows = query(
            """WITH per_run AS (
                 SELECT rf.raw_basename,
                        MAX(m.organism_name) AS organism,
                        COUNT(DISTINCT s.search_engine) AS n_engines,
                        ARRAY_AGG(DISTINCT s.search_engine) AS engines
                   FROM search_raw_files f
                   JOIN raw_files rf ON rf.raw_path = f.raw_path
                   JOIN delimp_searches s ON s.id = f.search_id
                   LEFT JOIN delimp_sample_metadata m ON m.raw_path = f.raw_path
                  GROUP BY rf.raw_basename)
               -- One row per RUN. This used to cross-join UNNEST(engines) before COUNT(*), which
               -- counted a run once per engine: 22,457 "runs" for 10,714 (2026-12-29).
               SELECT organism, COUNT(*) AS n_runs, MAX(n_engines) AS max_engines,
                      (SELECT ARRAY_AGG(DISTINCT e) FROM per_run p2, UNNEST(p2.engines) AS e
                        WHERE p2.organism = per_run.organism AND p2.n_engines > 1) AS engines
                 FROM per_run
                WHERE n_engines > 1 AND organism IS NOT NULL
                GROUP BY organism
                ORDER BY COUNT(*) DESC
                LIMIT %s""",
            (min(int(limit), 200),),
            tables=["search_raw_files", "raw_files", "delimp_searches", "delimp_sample_metadata"])
        return [dict(r) for r in rows]
    return SLOW_CACHE.get_or_set(f"engine_species_summary:{limit}", _p)


_MATRIX_MODES = {
    # ORDER BY fragment -> applied after the presence floor. Every one reads `intensity`, never
    # `normalized_intensity`: the latter is populated for 75 of 2,086 searches (4%), so a matrix
    # keyed on it renders for 4% of searches and is blank for the rest.
    "cv":               "cv DESC NULLS LAST",
    "abundance":        "mean_int DESC NULLS LAST",
    "rarity":           "reach ASC NULLS LAST, n_samples DESC",
    "corpus_abundance": "mean_pct_rank DESC NULLS LAST",
}
_MATRIX_FLOOR = 0.2          # of the search's sample count
_MATRIX_MIN_PCT_SEARCHES = 20  # before mean_pct_rank is trusted
# THE CLOSED FILTER VOCABULARY. Nothing outside this tuple ever reaches SQL or the cache key —
# see the normalization in search_protein_matrix() for why both of those matter.
_MATRIX_FILTERS = ("ptm", "phospho", "glygly", "noncontam",
                   "multipeptide", "complete", "patchy", "unique")


_MATRIX_PTM_COL = {"ptm": "has_ptm", "phospho": "has_phospho", "glygly": "has_glygly"}


# token -> the condition it contributes, over the `ranked` CTE's precomputed columns. Keeping the
# predicate for a token in ONE place is what keeps `filter_counts` honest: the tally in `tallies`
# and the filter in WHERE are written from the same understanding, and the test asserts each
# count equals the n_rankable that same filter produces alone.
_MATRIX_FILTER_COND = {
    # A PTM condition is SUSPENDED when the rollup has no rows for this search — see the
    # ptm_rollup_ready contract in search_protein_matrix(). t.ptm_ready is an uncorrelated EXISTS
    # (a one-shot InitPlan), so "filter unless we never computed the answer" costs nothing and
    # needs no extra round-trip to decide.
    "ptm":          "(NOT t.ptm_ready OR a.f_ptm)",
    "phospho":      "(NOT t.ptm_ready OR a.f_phospho)",
    "glygly":       "(NOT t.ptm_ready OR a.f_glygly)",
    "noncontam":    "NOT a.is_contaminant",
    # "at least 2 unique peptides in at least one run" — max_peptides is a max, not a sum.
    "multipeptide": "a.max_peptides >= 2",
    "complete":     "a.n_samples = %(ntot)s",
    "patchy":       "a.n_samples < %(ntot)s",
    # A gene with no corpus-reach row is not KNOWN to be unique, and the LEFT JOIN's NULL reach
    # correctly drops it rather than claiming it.
    "unique":       "a.reach = 1",
}


def _matrix_ptm_ready(search_id: str) -> bool:
    """Does delimp_search_protein_ptm hold ANY row for this search?

    A primary-key-prefix EXISTS; measured 212 ms un-backfilled / 393 ms backfilled, which is
    round-trip latency to PG Farm rather than server work. The main ranking statement answers the
    same question for free as an InitPlan, so this standalone form exists for the two paths that
    have no ranking statement to ride: an empty filtered result, and re-checking a cached
    not-ready verdict.
    """
    return bool(query("""SELECT EXISTS (SELECT 1 FROM delimp_search_protein_ptm
                                         WHERE search_id = %(sid)s) AS e""",
                      {"sid": search_id}, tables=["delimp_search_protein_ptm"], fetch="val"))


def _matrix_filter_sql(filters: list[str]) -> str:
    """Build the matrix WHERE clause from an ALREADY-NORMALIZED filter list.

    `filters` must be the output of search_protein_matrix()'s normalization — a subset of
    _MATRIX_FILTERS. Nothing here is parameterized because nothing here is caller text: the token
    only ever SELECTS a fixed condition from _MATRIX_FILTER_COND, and is never itself interpolated.
    The values that vary ride %(sid)s / %(ntot)s like everywhere else. Passing a raw request string
    in here would be a SQL injection, which is why the raw string does not exist past the wrapper.
    """
    conds = [_MATRIX_FILTER_COND[t] for t in filters if t in _MATRIX_FILTER_COND]
    return ("WHERE " + " AND ".join(conds)) if conds else ""


def search_protein_matrix(search_id: str, mode: str = "cv", limit: int = 50,
                          filters: str = "") -> dict[str, Any]:
    """PRIVATE-SAFE: the protein x sample matrix behind a search page's heatmap. CACHED (SLOW).

    delimp_proteins is already one row per (search, sample, protein), so this is a read, not a
    derivation. Four ranking modes: two scoped to this search (cv, abundance) and two corpus-wide
    (rarity, corpus_abundance) served from delimp_protein_corpus_reach because they take 121 s and
    97 s live.

    PRESENCE FLOOR of 20% of samples applies to every mode. Without it mean intensity puts Or6c75 —
    an olfactory receptor in 1 of 222 samples at 85.4e9 — above albumin in 219.

    Reads `intensity`. NOT `normalized_intensity`, which exists for only 4% of searches.

    WHY CACHED, and why this is not optional. The endpoint is PUBLIC and anonymous, and
    renderSearchDetail() fires it unconditionally on every search-page view (plus once more per
    mode button). Measured uncached: 2.8-4.0 s on the flagship, 7.3/8.7/8.9 s across the five
    largest searches, 5.1 s and 625 KB at limit=200. The ranking statement runs with
    work_mem="256MB", which db.py's own docstring says to use SPARINGLY because the bound is
    maxconn (6) x that value; with _QUERY_ATTEMPTS=3 a retrying request can hold one of six pooled
    connections for ~36 s, so a handful of concurrent viewers of a large search saturate the pool
    and 503 the whole site. Every comparable aggregate in this file already goes through
    CACHE/SLOW_CACHE (32 call sites) — this was the only new public one that did not.

    SLOW_CACHE (30 min), not CACHE (20 s): a completed search's delimp_proteins rows do not change,
    and 20 s is far too short to survive the burst of page views this exists to absorb.

    Manual cached()/put() rather than get_or_set(), for the same reason as
    protein_coverage_peptides: get_or_set can only decide from truthiness, and the DEGRADED result
    here — no sample cleared the presence floor, or the search does not exist — is a truthy dict.
    Caching that would stick an empty heatmap for the full 30 minutes on a search that is merely
    mid-ingest. A hard failure (any of the four statements raising) propagates and never reaches
    the put() at all, so it is not cached either.

    FILTERS are applied INSIDE the SQL, before the LIMIT — never to the rows it returns. Only 62
    of this fixture search's 6,284 protein groups carry a phospho site, so filtering the top 50
    afterwards would leave two or three rows while still looking like it worked (the gene set
    does change). `filters` is a comma-separated subset of _MATRIX_FILTERS; unknown tokens are
    dropped, which is why the route needs no validation of its own.

    A PTM FILTER ON A SEARCH WITH NO ROLLUP ROWS returns the UNFILTERED rows plus
    ptm_rollup_ready=False, never an empty grid. delimp_search_protein_ptm covers 2 of the corpus's
    2,086 searches until a human runs the backfill, and every newly ingested search is uncovered
    until the weekly refresh reaches it; on those, a PTM condition matches nothing, and an empty
    grid is INDISTINGUISHABLE from "this search genuinely has no phosphoproteins". A reader would
    reasonably conclude nobody's proteins are modified when in fact nobody has looked. So the SQL
    suspends the PTM conditions when the rollup is empty for the search, the response says so, and
    `filters` names only what actually ran. The same rule governs filter_counts: the ptm/phospho/
    glygly keys are DROPPED rather than reported as 0, because "Phospho (0)" is the identical lie
    in a smaller font.

    A NOT-READY RESULT IS CACHED, BUT ITS VERDICT IS RE-CHECKED. This departs from
    protein_coverage_peptides, which refuses to cache scope_unavailable/sites_unavailable at all,
    and the difference is the point: those flag a TRANSIENT failure, where a cached "unavailable"
    could outlive recovery by 30 minutes with nothing able to notice. "Not yet backfilled" is
    stable, stops being true exactly once, and that moment is detectable for ~0.2 s. So the rows
    are cached (refusing to would re-run a 2.15-3.52 s query on a public anonymous endpoint for
    the 2,084-search majority, against a 6-connection pool — an availability problem, not a
    tidiness one) and the readiness is re-probed on the way out of the cache, on PTM-filtered
    requests only. A plain page view never pays for it.

    KEY: mode is normalized to a _MATRIX_MODES member BEFORE it enters the key, and so are the
    filters. Keying on the raw strings would let an anonymous caller mint unbounded cache entries
    from free text (db.TTLCache has no eviction — see the F10 ticket); after normalization the key
    space is bounded by searches x 4 modes x the route's 1..200 limit clamp x 2^8 filter states.
    Sorting and deduping is what makes "ptm,phospho" and "phospho,ptm,ptm" one entry rather than
    three. The filter state MUST be in the key: without it two filter states serve each other's
    results for 30 minutes.
    """
    if mode not in _MATRIX_MODES:
        mode = "cv"
    limit = int(limit)
    _f = sorted({t.strip() for t in (filters or "").lower().split(",")} & set(_MATRIX_FILTERS))
    key = f"matrix_{search_id}_{mode}_{limit}_{'+'.join(_f)}"
    hit = SLOW_CACHE.cached(key)
    if hit is not None:
        # RE-CHECK A NOT-READY VERDICT INSTEAD OF SERVING IT. The result is cached — not caching it
        # would make the 99.9% case (2,084 of 2,086 searches carry no rollup rows) re-run a
        # 2.15-3.52 s query on a PUBLIC, anonymous endpoint against a 6-connection pool, which is
        # an availability risk, not a tidiness one. What must not be cached is the *verdict*: the
        # backfill will populate this search and the stale "not computed yet" would outlive it by
        # up to 30 minutes, handing an operator the footgun of "restart the app or it keeps saying
        # missing". So re-probe (~0.2 s) and rebuild only once the answer has actually changed.
        #
        # ONLY WHEN THIS REQUEST ASKED FOR A PTM FILTER. That is the sole case where the stale
        # verdict changes what the reader sees, and it is a deliberate click. A plain page view
        # never pays the probe, which is what keeps the measured 0.00002 s cache hit intact. The
        # residue: an unfiltered entry cached while not-ready has the ptm/phospho/glygly keys
        # missing from filter_counts, and keeps them missing until the TTL expires. That is a
        # missing count beside a checkbox nobody has clicked, and it self-heals in <= 30 min.
        if (hit.get("ptm_rollup_ready") is False
                and set(_MATRIX_PTM_COL) & set(_f)
                and _matrix_ptm_ready(search_id)):
            hit = None
        if hit is not None:
            return hit
    result = _search_protein_matrix(search_id, mode, limit, _f)
    # ZERO-ROW RESULTS ARE CACHED TOO, and the condition is deliberately not `if
    # result["proteins"]`. Filters made "no gene matches" reachable on any search — the UI renders
    # `In every sample (0)` as a clickable box — and an empty answer is as stable as a full one for
    # a given (search, mode, limit, filters). Refusing to cache it meant re-running the two-level
    # aggregate at work_mem=256MB on EVERY request: measured 1.95 s repeated on the flagship with
    # `complete,unique` and 5.05 s repeated on the phospho fixture with `complete,glygly`, on an
    # endpoint that is public, anonymous, auto-fires on every search-page view, has no rate limit
    # (app/ratelimit.py guards the spectrum route, not this one) and shares a 6-connection pool.
    #
    # This SUPERSEDES part of the "why cached" note above: that clause refused to cache an empty
    # matrix so a mid-ingest search would self-heal rather than stick for 30 minutes. The
    # n_samples_total test below keeps that protection for the case it was written for — the search
    # does not exist, or has no samples — which is the cheap early return that never reaches this
    # query at all. What is now cached is an empty result that COST 2-5 s to compute.
    #
    # IT IS NOT A PERFECT PARTITION, and the earlier wording here ("exactly where it actually
    # applies") overstated it. `samples` is built without an intensity predicate while the ranking
    # aggregate requires intensity > 0, so 32 of 2,086 searches have samples yet no rankable gene
    # at all: they pass this test and are now cached empty where before they self-healed. Measured,
    # not estimated. The effect is benign because those 32 are structurally empty rather than
    # mid-ingest — nothing arrives later to heal into — but the gap is real and is stated here
    # rather than papered over.
    if result.get("n_samples_total"):
        SLOW_CACHE.put(key, result)
    return result


def _search_protein_matrix(search_id: str, mode: str, limit: int,
                           filters: list[str]) -> dict[str, Any]:
    """The uncached body. `mode` and `filters` are already normalized by the caller above —
    `filters` arrives as a sorted list drawn only from _MATRIX_FILTERS, which is the ONLY reason
    the conditions below may be assembled into the SQL text at all. The raw request string must
    never reach this function."""
    order = _MATRIX_MODES[mode]

    # WHICH QUANTITY. `intensity` is the SUM of a protein's precursor intensities in a run
    # (corpus_ingest.py), i.e. it scales with how many precursors the run identified. On
    # search-5ea3d3 three runs of the same sample hold 63,896 / 34,981 / 7,944 precursors, and the
    # summed intensity falls 61e9 / 13e9 / 1.5e9 -- a 40x loading/depth gradient that z-scoring per
    # gene then paints as three flat columns (sample 1 > 2 > 3 for EVERY row). DIA-NN's PG.MaxLFQ
    # (delimp_proteins.pg_maxlfq, populated since 2026-09-23) is the protein-level quantity made
    # for between-run comparison: same search sums 7.3e9 / 6.3e9 / 4.4e9. So use it whenever the
    # search carries it for at least half the rows that have an intensity, else fall back to
    # `intensity` (Spectronaut / pre-2026-09 DIA-NN). `normalized_intensity` stays unused: it is
    # NULL for most rows and, measured here, is not flatter (32e9 / 18.7e9 / 5.2e9). The column name
    # below comes from this fixed pair, never from the request.
    _cov = query(
        """SELECT count(*) FILTER (WHERE pg_maxlfq > 0) AS n_lfq,
                  count(*) FILTER (WHERE intensity > 0) AS n_int
             FROM delimp_proteins WHERE search_id = %(sid)s""",
        {"sid": search_id}, tables=["delimp_proteins"], fetch="one", timeout_ms=8000) or {}
    qcol = "pg_maxlfq" if (_cov.get("n_lfq") or 0) >= 0.5 * (_cov.get("n_int") or 0) and (_cov.get("n_lfq") or 0) > 0 else "intensity"

    # n_samples_total used to come from its own `count(DISTINCT raw_path)` (2.69s on the
    # largest search). Fix round 2: this SELECT DISTINCT below yields the identical number
    # (222) for the identical predicate at 0.23s — a twelve-fold difference for the same
    # information — and it runs anyway to build the samples list, so derive the count from it
    # instead of paying for a second full scan+sort. Moved above the floor/params build
    # because the presence floor's arithmetic depends on n_samples_total.
    samples = query(
        """SELECT DISTINCT p.raw_path, rf.acquisition_date
             FROM delimp_proteins p
             LEFT JOIN raw_files rf ON rf.raw_path = p.raw_path
            WHERE p.search_id=%(sid)s""",
        {"sid": search_id}, tables=["delimp_proteins", "raw_files"])
    # Acquisition order where known, name order otherwise: batch drift then reads as vertical bands.
    samples.sort(key=lambda s: (s["acquisition_date"] is None, s["acquisition_date"], s["raw_path"]))
    # Fix round 1 (3rd revision): every sample gets an opaque positional id ("s0", "s1", ...) in
    # this sorted order. `cells` below is keyed by that id, NOT by filename — privacy.redact()
    # only rewrites string VALUES under known keys (raw_path, raw_basename, ...), it never
    # renames dict KEYS, so a filename-keyed cells dict ships real acquisition filenames to the
    # public tier no matter what the samples[] field is called.
    #
    # THE OPAQUE ID IS THE WHOLE ROW. raw_path, raw_basename and acquisition_date used to ride
    # along here and NOTHING read them: the grid has no header row (sample columns are unlabeled),
    # the renderer touches only s.id and samples.length, and acquisition_date is used solely for
    # the server-side sort three lines above. On a PUBLIC endpoint an unread field is pure leak
    # surface — and they were the only reason this response needed privacy.redact() to work at
    # all. Dropping them makes the public matrix STRUCTURALLY incapable of leaking a filename
    # rather than dependent on the sanitizer continuing to know the right key names. (They were
    # also visibly unread: the same sample came back as raw_path "run-19aba2.d" and raw_basename
    # "run-002736" — two different hashes of two different strings — and nobody noticed.)
    # If a future change needs a per-sample label, add it back through _FILE_KEYS-covered keys
    # AND re-check tests/test_internal_route_gate.py's real-path component scan.
    sample_ids = {s["raw_path"]: f"s{i}" for i, s in enumerate(samples)}
    sample_rows = [{"id": sample_ids[s["raw_path"]]} for s in samples]
    n_samples_total = len(sample_rows)
    # HOW MANY COLUMNS ARE ACTUALLY IN ACQUISITION ORDER. The spec's whole rationale for the column
    # ordering — "acquisition order makes batch drift visible as vertical bands" — holds only where
    # raw_files.acquisition_date exists, and the plan explicitly asked the implementer to report how
    # many of the fixture's samples carry one "rather than claiming the ordering works". Measured
    # 2026-09-10: 0 of 222 on the flagship search, against 20,026 of 23,387 (86%)
    # corpus-wide. So on that search the sort silently collapses to filename order and a vertical
    # band means nothing about batch drift. Ship the count so the UI can say which order the reader
    # is actually looking at instead of asserting one the data cannot support.
    n_samples_dated = sum(1 for s in samples if s["acquisition_date"] is not None)
    if not n_samples_total:
        return {"proteins": [], "samples": [], "mode": mode, "limit": limit,
                "filters": filters, "n_rankable": 0, "n_samples_total": 0, "n_samples_dated": 0,
                "floor_pct": int(_MATRIX_FLOOR * 100), "reach_computed_at": None}

    params = {"sid": search_id, "limit": int(limit),
              "floor": _MATRIX_FLOOR * n_samples_total,
              "minpct": _MATRIX_MIN_PCT_SEARCHES,
              "ntot": n_samples_total}

    where_sql = _matrix_filter_sql(filters)
    # MEASURED cost of this two-level aggregate on the largest search (480k rows, 6,340 genes):
    # 3.1-5.7s across the four ranking modes (range across repeated runs on a shared cluster, not
    # a single sample), in line with the ~4s the old single-level aggregate took. EXPLAIN shows
    # HashAggregate over HashAggregate with no sort at either level (the old COUNT(DISTINCT
    # raw_path) was what forced sorting; there is no DISTINCT here). work_mem="256MB" bounds the
    # two hash tables so neither level spills.
    # Two remedies considered and rejected for counting samples AT THE ROW GRAIN, i.e. directly
    # over delimp_proteins rows, skipping per_sample: count(*) there is cheap but wrong -- it
    # over-counts samples wherever one gene maps to multiple protein groups, silently corrupting
    # the presence floor that is the only thing keeping Or6c75-class 1-sample outliers out of the
    # ranking. (count(*) IS exact at the per_sample grain the query below actually uses -- see
    # "count(*) in agg" two paragraphs down.) A precomputed per-search table (a second Tasks 1+2)
    # is out of scope for a panel that already loads lazily, after the Runs table, so a slow
    # matrix never blocks the page.
    #
    # Fix round 2, CRITICAL: delimp_proteins is one row per (search, sample, protein_group), so a
    # gene with more than one protein_group (isoforms, ambiguous groupings, or a real-symbol /
    # contaminant collision) contributes MULTIPLE rows per sample. Aggregating stddev_pop/avg
    # directly over those rows -- as this query used to -- mixed between-SAMPLE variation with
    # between-PROTEIN-GROUP variation of the same gene WITHIN a single sample. Proved on a
    # 1-sample search (29a34214-8861-5831-8b7a-6af3e4fc405b), where between-sample variation must
    # be exactly zero: Hnrnpll still came back cv=0.998, because its "variation" was two protein
    # groups (Q921F4=385, V9GXB6=342,620) in that one sample, not two samples. This affects only
    # genes carrying more than one protein_group in a given search -- measured 3 of 6,340 genes on
    # the 222-sample flagship fixture (largest CV change 3.2839->3.2819, 0.06%, top-50 ranking
    # unchanged) and 102 of 5,567 on a 21-sample search (2 top-50 evictions: Agap3 1.908->1.155,
    # Kcnma1 1.845->1.174) -- not every CV the panel has ever shown, but every search where such a
    # gene exists, not only the 1-sample extreme that first surfaced it.
    #
    # per_sample first collapses to exactly the grain the CELLS query already uses (gene,
    # raw_path) -> avg(intensity) -- see the `cells` query below, unchanged. The ranking must
    # agree with the numbers the grid actually shows, so both sides use avg() at that grain; agg
    # then computes cv/mean_int over those per-sample values. count(*) in agg is now a true count
    # of (gene, sample) pairs, i.e. still the same answer count(DISTINCT p.raw_path) gave before
    # -- only the numerator of `cv` was ever wrong.
    #
    # WHAT THIS DOES NOT FIX: when a gene's SET of protein_groups differs across samples (not just
    # within one sample), per_sample's avg() yields a different quantity in each sample by
    # construction, and that difference is between-group variation wearing a between-sample
    # costume -- CV is still not pure between-sample variation for those genes. Measured on the
    # flagship fixture: C3 is Cont_Q2UVX4 in 49 of 187 samples and P01027 in 181; its post-fix CV
    # is 3.2819, while P01027 alone (its real mouse group) has CV 2.8876 -- the remaining ~0.4 is
    # still the bovine contaminant being averaged in for a minority of samples. Picking one
    # protein_group per gene would remove this residual but would also change what the grid's
    # cells show, which is a design decision out of scope here, not a bug fix.
    rows = query(
        f"""
        WITH per_sample AS (
          SELECT gene, raw_path,
                 avg({qcol})                AS v,
                 max(protein_group)         AS protein_group,
                 bool_or(is_contaminant)    AS is_contaminant,
                 -- max(), NEVER sum(). n_unique_peptides is PER RUN, and summing it across runs
                 -- has overstated a peptide count 56-fold in this codebase before. This is the
                 -- peptide count "in at least one run", and that is how it must be described
                 -- anywhere it surfaces. Free: the same scan already runs.
                 max(n_unique_peptides)     AS max_pep
            FROM delimp_proteins
           WHERE search_id = %(sid)s AND {qcol} > 0 AND NULLIF(gene,'') IS NOT NULL
           GROUP BY gene, raw_path),
        agg AS (
          SELECT gene,
                 max(protein_group)                       AS protein_group,
                 count(*)                                 AS n_samples,
                 avg(v)                                    AS mean_int,
                 stddev_pop(v) / NULLIF(avg(v), 0)         AS cv,
                 bool_or(is_contaminant)                   AS is_contaminant,
                 max(max_pep)                              AS max_peptides
            FROM per_sample
           GROUP BY gene
          HAVING count(*) >= %(floor)s),
        ranked AS (
          SELECT a.*, r.n_searches AS reach,
                 CASE WHEN r.n_pct_searches >= %(minpct)s THEN r.mean_pct_rank END AS mean_pct_rank,
                 -- THE PTM FLAGS, RESOLVED ONCE PER GENE. EXISTS, never a join:
                 -- delimp_search_protein_ptm is one row per (search, protein_group) and a gene
                 -- maps to several groups, so a join would multiply the aggregate's rows. The
                 -- cost is that this tests only `a.protein_group` — max() over the gene's groups
                 -- — so a gene whose modification sits on a non-representative group is missed.
                 -- MEASURED over the population this query actually sees (floor-clearing,
                 -- intensity > 0): 7 of 6,206 genes carry more than one protein_group on the
                 -- phospho fixture and 23 of 6,180 on the ubiquitin one, i.e. 0.11 and 0.37 in
                 -- 100. Actual misses are smaller still: 0 of 60 phospho genes, and 1 of 5,280
                 -- glygly genes. An earlier revision of this comment said "1.8 in 100", which is
                 -- the figure for ALL genes with no presence floor — a population this query
                 -- never touches. An overstated caveat misleads exactly like an overstated claim.
                 -- Accepted for a discovery filter: the miss renders as the gene being absent,
                 -- never as a wrong number next to a present one. NB no bare per-cent sign
                 -- anywhere in this SQL, comments included — psycopg2 reads one as a parameter
                 -- placeholder and refuses the whole statement.
                 -- Computed unconditionally so `tallies` below can count them; measured +0.06 s
                 -- on both the 8-sample fixture and the 222-sample flagship, i.e. inside the
                 -- run-to-run noise of the aggregate it rides on.
                 EXISTS (SELECT 1 FROM delimp_search_protein_ptm m WHERE m.search_id = %(sid)s
                           AND m.protein_group = a.protein_group AND m.has_ptm)     AS f_ptm,
                 EXISTS (SELECT 1 FROM delimp_search_protein_ptm m WHERE m.search_id = %(sid)s
                           AND m.protein_group = a.protein_group AND m.has_phospho) AS f_phospho,
                 EXISTS (SELECT 1 FROM delimp_search_protein_ptm m WHERE m.search_id = %(sid)s
                           AND m.protein_group = a.protein_group AND m.has_glygly)  AS f_glygly
            FROM agg a
            LEFT JOIN delimp_protein_corpus_reach r ON r.gene = upper(a.gene)),
        tallies AS (
          -- HOW MANY GENES EACH FILTER WOULD LEAVE, so the UI can put a count beside every
          -- checkbox and nobody ticks a box that silently blanks the grid (`unique` leaves 0 on
          -- one fixture and 2 on the other). Each count is the filter ALONE against the
          -- floor-clearing population — NOT "what you would get if you ticked this now, on top of
          -- what is already ticked". One extra pass over an already-materialized CTE.
          SELECT count(*) FILTER (WHERE f_ptm)                AS c_ptm,
                 count(*) FILTER (WHERE f_phospho)            AS c_phospho,
                 count(*) FILTER (WHERE f_glygly)             AS c_glygly,
                 count(*) FILTER (WHERE NOT is_contaminant)   AS c_noncontam,
                 count(*) FILTER (WHERE max_peptides >= 2)    AS c_multipeptide,
                 count(*) FILTER (WHERE n_samples = %(ntot)s) AS c_complete,
                 count(*) FILTER (WHERE n_samples < %(ntot)s) AS c_patchy,
                 count(*) FILTER (WHERE reach = 1)            AS c_unique,
                 -- Does this search have ANY rollup row? Uncorrelated, so PG evaluates it once as
                 -- an InitPlan — readiness for free, with no extra round-trip. It is what
                 -- suspends the PTM conditions above and what nulls the PTM counts below.
                 EXISTS (SELECT 1 FROM delimp_search_protein_ptm m
                          WHERE m.search_id = %(sid)s)        AS ptm_ready
            FROM ranked)
        SELECT a.*, t.*,
               -- THE RANKABLE POPULATION (see the return dict): rows in `agg`, i.e. genes clearing
               -- the presence floor, counted BEFORE the LIMIT. A window function is evaluated after
               -- the aggregate and before LIMIT, so this is exact and costs nothing extra — `agg`
               -- is already materialized. It replaces a separate count(DISTINCT protein_group)
               -- round-trip that measured 0.57-1.83 s and answered a different question.
               -- UNDER A FILTER THIS COUNTS THE FILTERED POPULATION, which is what the header
               -- must say: a window function is evaluated after WHERE and before LIMIT, so the
               -- filter narrows it automatically. Leaving the filter out of the WHERE and
               -- applying it to the rows afterwards would leave this describing the unfiltered
               -- corpus while the grid showed a handful of rows — the header would lie.
               count(*) OVER ()                          AS n_rankable
          FROM ranked a CROSS JOIN tallies t
         {where_sql}
         ORDER BY {order}
         LIMIT %(limit)s
        """,
        params,
        tables=["delimp_proteins", "delimp_protein_corpus_reach", "delimp_search_protein_ptm"],
        work_mem="256MB")

    genes = [r["gene"] for r in rows]
    cells = query(
        f"""SELECT gene, raw_path, avg({qcol}) AS v
             FROM delimp_proteins
            WHERE search_id=%(sid)s AND gene = ANY(%(genes)s) AND {qcol} > 0
            GROUP BY gene, raw_path""",
        {"sid": search_id, "genes": genes}, tables=["delimp_proteins"]) if genes else []

    by_gene: dict[str, dict[str, float]] = {}
    for c in cells:
        sid = sample_ids.get(c["raw_path"])
        if sid is not None:      # cells is scoped to the same search_id as samples, so this
            by_gene.setdefault(c["gene"], {})[sid] = float(c["v"])  # should always resolve

    reaches = sorted(r["reach"] for r in rows if r["reach"] is not None)
    def _pct(v):
        # Percentile against the DISPLAYED rows, not the corpus: globally 40% of genes are seen once,
        # which would flatten the scale to a single bin.
        if v is None or len(reaches) < 2:
            return None
        return reaches.index(v) / (len(reaches) - 1)

    proteins = [{"gene": r["gene"], "protein_group": r["protein_group"],
                 "n_samples": r["n_samples"], "is_contaminant": bool(r["is_contaminant"]),
                 # MAX over PER-RUN counts, hence the name. Summing delimp_proteins.n_unique_peptides
                 # across runs overstated a peptide count 56-fold in this project, so the key says
                 # what the number is: the most any single run saw. Anything rendering it must read
                 # "in at least one run" — it is NOT the search's peptide count for this protein.
                 "max_peptides_any_run": r["max_peptides"],
                 "cv": float(r["cv"]) if r["cv"] is not None else None,
                 "mean_int": float(r["mean_int"]) if r["mean_int"] is not None else None,
                 "reach": r["reach"],
                 "mean_pct_rank": float(r["mean_pct_rank"]) if r["mean_pct_rank"] is not None else None,
                 "reach_pct_rank": _pct(r["reach"]),
                 "cells": by_gene.get(r["gene"], {})} for r in rows]

    as_of = query("SELECT max(computed_at) AS d FROM delimp_protein_corpus_reach",
                  tables=["delimp_protein_corpus_reach"], fetch="val")
    # n_rankable, NOT the old n_proteins_total. The panel's rows are GENES that cleared the 20%
    # presence floor; n_proteins_total counted DISTINCT protein_group over the whole search and
    # ignored the floor, so "Showing 50 of 6,388 proteins" mixed two populations and named neither:
    # measured on the flagship, 6,388 protein_groups vs 6,340 genes vs 4,005 genes actually
    # rankable. 4,005 is the number the reader's "of N" should be against — it is the spec's own
    # figure — and it is the only one consistent with the "in at least 20% of samples" clause in
    # the same sentence.
    ptm_asked = bool(set(_MATRIX_PTM_COL) & set(filters))
    ptm_ready = bool(rows[0]["ptm_ready"]) if rows else None
    if ptm_ready is None and ptm_asked:
        # Only reachable when the filtered result is EMPTY, so `tallies` came back with no row to
        # read. That is the one case where the distinction matters most — "glygly found nothing"
        # must not be confused with "glygly was never computed" — and an empty result is rare
        # enough that one extra round-trip for it is free in practice.
        ptm_ready = _matrix_ptm_ready(search_id)

    # `filters` reports what was APPLIED, not what was asked for: when the rollup is not ready the
    # SQL suspends the PTM conditions (see _MATRIX_FILTER_COND), so naming them here would claim a
    # filter that did not run. The NON-PTM tokens are still perfectly answerable and still applied.
    applied = filters if ptm_ready is not False else [f for f in filters if f not in _MATRIX_PTM_COL]

    result = {"proteins": proteins, "samples": sample_rows, "mode": mode, "limit": int(limit),
              "filters": applied,
              "n_rankable": rows[0]["n_rankable"] if rows else 0,
              "n_samples_total": n_samples_total, "n_samples_dated": n_samples_dated,
              "quantity": "maxlfq" if qcol == "pg_maxlfq" else "intensity",
              "floor_pct": int(_MATRIX_FLOOR * 100), "reach_computed_at": as_of}

    if rows:
        # HOW MANY GENES EACH FILTER LEAVES ON ITS OWN — for a count beside each checkbox.
        counts = {t: int(rows[0][f"c_{t}"]) for t in _MATRIX_FILTERS}
        if not ptm_ready:
            # 0 here would be the same lie as an empty grid, only harder to spot: "Phospho (0)"
            # reads as "this search has no phosphoproteins" when nobody has computed it. Drop the
            # keys instead — absence, not a zero that poses as a measurement.
            for t in _MATRIX_PTM_COL:
                counts.pop(t, None)
        result["filter_counts"] = counts

    if ptm_ready is not None:
        # REPORTED TRUE OR FALSE, both — deliberately not the scope_unavailable "present only when
        # broken" shape. An absent key is falsy, so a present-only-when-broken flag would make the
        # natural `if (!d.ptm_rollup_ready)` read "not computed" on healthy responses too.
        #
        # PRESENT WHENEVER IT IS KNOWN, not only when a PTM filter was requested: filter_counts
        # drops its ptm/phospho/glygly keys when the rollup is missing, so an unfiltered response
        # ALSO depends on this answer and would otherwise leave three counts unexplained. It is
        # known for free on any request that returned rows; it stays absent only when there are no
        # rows and nobody asked a PTM question, i.e. when nothing probed it.
        #
        # False means NOT COMPUTED FOR THIS SEARCH YET. The UI must never render it as "no
        # modified proteins".
        result["ptm_rollup_ready"] = ptm_ready
    return result
