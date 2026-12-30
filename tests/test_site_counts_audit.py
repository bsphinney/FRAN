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
    assert "COUNT(DISTINCT {_ORG_GROUP}) FROM delimp_sample_metadata" in _fn(Q, "overview_counts")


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
