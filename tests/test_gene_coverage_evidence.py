"""Gene coverage must not be a count of names seen once, and must never be a capped 100%.

On 2026-12-29 the species spotlight said "100% of human genes": 26,011 distinct gene-name strings
over 20,076 NCBI genes, capped. The species page, which resolves names through the gene reference,
said 98%, and that figure counted 342 of 419 olfactory receptor genes, which is accumulated false
matches. These tests cover the pure parts: the estimate refuses to print a figure when the name
count exceeds the reference, and the measured figure leads with the confident count.
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def _queries():
    try:
        from app import queries
        return queries
    except Exception:                     # bare checkout: load the pure part only
        src = open(os.path.join(os.path.dirname(__file__), "..", "app", "queries.py")).read()
        chunk = src[src.index("def _pct_proteome("):src.index("def _reference_taxa(")]
        m = types.ModuleType("q_cov")
        exec(chunk, m.__dict__)
        return m


Q = _queries()
REF = {9606: {"ncbi": 20076, "reviewed": 20431, "isoforms": 42562}}


def test_estimate_has_no_figure_when_names_exceed_reference():
    p = Q._pct_proteome(26011, 9606, REF)
    assert p["pct"] is None and p["over_reference"] is True
    assert p["measured"] is False and p["ref_genes"] == 20076


def test_estimate_below_reference_is_a_plain_ratio():
    p = Q._pct_proteome(10038, 9606, REF)
    assert p["pct"] == 50 and p["over_reference"] is False


def test_estimate_none_without_reference_or_genes():
    assert Q._pct_proteome(500, 12345, REF) is None
    assert Q._pct_proteome(0, 9606, REF) is None


def test_estimate_no_longer_offers_an_isoform_percentage():
    # gene names divided by isoform count was never isoform coverage
    assert "isoform_pct" not in Q._pct_proteome(10038, 9606, REF)


def test_measured_leads_with_confident_count():
    p = Q._coverage_dict(18824, 15634, 19297, 26011)
    assert p["pct"] == 81 and p["n_covered"] == 15634
    assert p["pct_any"] == 98 and p["n_any"] == 18824
    assert p["measured"] is True and p["ref_genes"] == 19297
    assert p["evidence"] == {"min_peptides": 2, "min_searches": 2, "single_gene_group": True}


def test_measured_never_exceeds_100_and_needs_a_reference():
    assert Q._coverage_dict(10, 10, 10)["pct"] == 100
    assert Q._coverage_dict(10, 5, 0) is None
