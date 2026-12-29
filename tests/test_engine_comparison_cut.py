"""The comparison page must count every engine at the same confidence cut.

FragDIA's precursor.parquet holds every row at run precursor q <= 1%, but FragDIA's own counts
also need experiment-wide precursor and protein q <= 1%. Counting stored rows as they come gave
FragDIA 51% more protein groups than it reports on one set, against engines whose stored rows
were already cut. The cut is a pure function so it is tested here without a database.
"""
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def _queries():
    try:
        from app import queries
        return queries
    except Exception:                     # no DB driver / env in a bare checkout: load the pure part
        src = open(os.path.join(os.path.dirname(__file__), "..", "app", "queries.py")).read()
        a = src.index("_CMP_GLOBAL_PRECURSOR_Q = 0.01")
        b = src.index("def _engine_run_rows(")
        chunk = src[a:b]
        chunk = chunk[:chunk.index("def _engine_protein_rows(")] + chunk[chunk.index("def _apply_comparison_cut("):]
        m = types.ModuleType("q_cut")
        exec(chunk, m.__dict__)
        return m


Q = _queries()


def P(seq, pg, gq=None, pgq=None):
    return {"stripped_seq": seq, "charge": 2, "protein_group": pg, "global_q_value": gq, "pg_q_value": pgq}


def R(pg, gpg=None, pgq=None):
    return {"protein_group": pg, "gene": pg.lower(), "n_unique_peptides": 1,
            "global_pg_q_value": gpg, "pg_q_value": pgq}


def test_rows_failing_experiment_wide_cuts_are_left_out():
    prec = [P("AAA", "P1", 0.001, 0.001), P("BBB", "P1", 0.02, 0.001),      # global precursor q fails
            P("CCC", "P2", 0.001, 0.001),                                  # protein fails experiment-wide
            P("DDD", "P3", 0.001, 0.2)]                                    # run protein q fails
    prot = [R("P1", 0.001, 0.001), R("P2", 0.03, 0.001), R("P3", 0.001, 0.2)]
    kept, pk, n = Q._apply_comparison_cut(prec, prot)
    assert [r["stripped_seq"] for r in kept] == ["AAA"]
    assert [r["protein_group"] for r in pk] == ["P1"]
    assert n["n_precursor_rows_stored"] == 4
    assert n["n_excluded_global_precursor_q"] == 1 and n["n_excluded_protein_q"] == 2
    assert n["n_protein_rows_excluded"] == 2


def test_a_level_an_engine_does_not_report_passes():
    # Spectronaut-shaped rows: nothing experiment-wide stored. NaN must behave like missing.
    prec = [P("AAA", "P1"), P("BBB", "P2", float("nan"), float("nan"))]
    prot = [R("P1"), R("P2", float("nan"))]
    kept, pk, n = Q._apply_comparison_cut(prec, prot)
    assert len(kept) == 2 and len(pk) == 2
    assert n["n_excluded_global_precursor_q"] == 0 and n["n_excluded_protein_q"] == 0


def test_values_exactly_at_the_cut_are_kept():
    kept, pk, _ = Q._apply_comparison_cut([P("AAA", "P1", 0.01, 0.05)], [R("P1", 0.01, 0.05)])
    assert len(kept) == 1 and len(pk) == 1


def test_a_precursor_with_no_protein_row_is_kept():
    kept, _, _ = Q._apply_comparison_cut([P("AAA", "P9", 0.001)], [])
    assert len(kept) == 1


def test_float32_value_at_the_cut_is_kept():
    import struct
    f32 = lambda v: struct.unpack("f", struct.pack("f", v))[0]
    assert f32(0.05) > 0.05                       # the trap: what the database hands back
    kept, pk, _ = Q._apply_comparison_cut([P("AAA", "P1", f32(0.01), f32(0.05))], [R("P1", f32(0.01), f32(0.05))])
    assert len(kept) == 1 and len(pk) == 1


def test_a_failing_protein_row_with_no_group_drops_nothing_else():
    kept, _, n = Q._apply_comparison_cut([P("AAA", None, 0.001)], [R("X", 0.5) | {"protein_group": None}])
    assert len(kept) == 1 and n["n_excluded_protein_q"] == 0
