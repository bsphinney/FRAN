"""Rules from the 2026-12-29 audit of numbers the site shows. Source-level checks: no database.

Each rule is one that was broken and gave a wrong figure on the live site:
  * a run is one LC-MS file. raw_files is keyed by path and held 45,402 rows for 19,011 files, so
    COUNT(*) said 20,738 human runs where there were 8,629.
  * the engine page counted a run once per engine (22,457 for 10,714).
  * a LIMITed list must not supply a total.
  * engines report intensity on scales about 100-fold apart, so pooled intensity is not abundance.
"""
import os
import re

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
Q = open(os.path.join(ROOT, "app", "queries.py")).read()
JS = open(os.path.join(ROOT, "app", "static", "app.js")).read()
MV = open(os.path.join(ROOT, "ingest", "refresh_leaderboards.py")).read()


def _fn(src, name):
    a = src.index(f"def {name}(")
    m = re.search(r"\n(?:def |[A-Z_]+ = )", src[a + 5:])
    return src[a: a + 5 + (m.start() if m else len(src))]


def test_run_counts_use_file_names_not_path_rows():
    assert '_N_RUNS_SQL = "COUNT(DISTINCT rf.raw_basename)"' in Q
    for fn in ("species_distribution", "search_species", "species_showcase"):
        body = _fn(Q, fn)
        assert "{_N_RUNS_SQL} AS n_runs" in body and "COUNT(*) AS n_runs" not in body, fn


def test_species_page_counts_runs_and_searches_directly():
    body = _fn(Q, "species_detail")
    assert 'max((r["n_runs"]' not in body and 'max((r["n_searches"]' not in body
    assert "COUNT(DISTINCT srf.search_id) AS n_searches" in body
    assert "FILTER (WHERE contam) AS n_contaminants" in body


def test_engine_species_runs_not_multiplied_by_engines():
    body = _fn(Q, "engine_species_summary")
    assert "FROM per_run, UNNEST(engines)" not in body.split("SELECT organism, COUNT(*) AS n_runs")[1].split("FROM per_run\n")[0]
    assert "SUM(f.n_precursors)" not in _fn(Q, "multi_engine_runs")


def test_engine_stat_cards_come_from_exact_totals():
    assert "def multi_engine_totals(" in Q
    assert "fmt(R.length))}" not in JS and "T.n_runs" in JS


def test_organism_count_is_by_taxon():
    assert "_N_SPECIES_SQL," in _fn(Q, "overview_counts") and "_N_SPECIES_SQL," in _fn(Q, "proteins_showcase")
    assert "GROUP BY {_ORG_GROUP}) q" in Q.split("_N_SPECIES_SQL = (")[1][:400]


def test_no_cross_engine_abundance_claims():
    assert "more abundant than" not in JS.split("if(false && c.abundance_percentile")[0]
    assert "Most abundant protein" not in JS and "Least abundant (still detected)" not in JS
    assert "TABLESAMPLE SYSTEM (2)" not in _fn(Q, "protein_card_stats")
    assert "intensity_relative_to_engine_median" in Q and '"shared_b"' in Q


def test_page_does_not_print_the_always_one_engines_column():
    assert "'Best q','IM','Engines']" not in JS
    assert "-engine consensus" not in JS


def test_capped_lists_say_so():
    assert '"truncated": truncated' in _fn(Q, "search_species")
    body = _fn(Q, "protein_card_stats")
    assert "species_capped" in body and "species_unavailable" in body
    assert "d.hint||(d.degraded" in JS


def test_summary_tables_count_files_and_sample_the_scatter():
    assert MV.count("COUNT(DISTINCT rf.raw_basename) AS n_runs") == 4
    assert "COUNT(DISTINCT raw_path) AS n_runs" not in MV
    assert "ORDER BY md5(stripped_seq || charge::text) LIMIT 20000" in MV
    assert "COALESCE(organism_taxon_id::text, 'name:' || organism_name)) AS n_species" in MV


def _load(name, upto):
    """Exec one pure function out of queries.py (importing the module needs a database)."""
    a = Q.index(f"def {name}(")
    ns = {"Any": object}
    exec(Q[a:Q.index(upto, a)], ns)
    return ns[name]


def test_gene_rows_differing_only_by_case_are_one_gene():
    fold = _load("_fold_gene_case", "\n\n\ndef top_genes(")
    rows = [{"gene": "ALB", "n_groups": 3, "n_searches": 10, "n_runs": 100},
            {"gene": "KRT1", "n_groups": 1, "n_searches": 9, "n_runs": 90},
            {"gene": "Alb", "n_groups": 2, "n_searches": 4, "n_runs": 40},
            {"gene": "ALB;AFP", "n_groups": 1, "n_searches": 1, "n_runs": 5}]
    out = fold(rows)
    assert [r["gene"] for r in out] == ["ALB", "KRT1", "ALB;AFP"]
    assert out[0]["n_runs"] == 140 and out[0]["spellings"] == ["ALB", "Alb"]
    assert "spellings" not in out[1]
    assert rows[0]["n_runs"] == 100          # the input rows are not changed


def test_partial_results_are_not_cached():
    import importlib.util
    import sys
    import types
    for m in ("psycopg2", "psycopg2.pool", "psycopg2.extras"):
        sys.modules.setdefault(m, types.ModuleType(m))
    src = open(os.path.join(ROOT, "app", "db.py")).read()
    a = src.index("class TTLCache:")
    ns = {"threading": __import__("threading"), "time": __import__("time"), "Any": object}
    exec(src[a:src.index("\n\n\n", a)], ns)
    c, calls = ns["TTLCache"](60), []

    def prod():
        calls.append(1)
        return {"x": 1, "_partial": len(calls) == 1}
    assert c.get_or_set("k", prod)["_partial"] is True
    assert c.get_or_set("k", prod)["_partial"] is False and len(calls) == 2
    c.get_or_set("k", prod)
    assert len(calls) == 2                   # the complete result is kept


def test_interference_counts_peptides_not_fragment_rows():
    body = _fn(Q, "peptide_interference")
    assert "SELECT DISTINCT ON (stripped_seq) stripped_seq, charge, rt_apex" in body
    assert '"at_least": cut' in body and "t.at_least?'at least '" in JS
