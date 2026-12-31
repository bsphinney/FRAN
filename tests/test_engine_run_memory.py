"""The engine comparison page must not be able to take the site down.

2026-12-30: one visit to a run with ~150,000-190,000 precursors per engine loaded about 500,000
RealDictRows (1.4 GB) on a 1.75 GB server, and the app restarted. These tests pin the three parts
of the fix: slim rows that still read like dicts, one run's rows kept for reuse, and one
comparison at a time.
"""
import sys
import threading
import time

from app import queries as q


def _row(seq="PEPTIDEK", charge=2, mod=None, pg="P1;P2", gq=None, pgq=None, pool=None):
    return q._PrecRow((seq, charge, 500.5, 12.3, 0.9, 0.001, 1e6, pg, mod or seq, gq, pgq),
                      {} if pool is None else pool)


def test_slim_row_reads_like_the_dict_it_replaces():
    r = _row(mod="PEPT[UNIMOD:21]IDEK")
    assert r["stripped_seq"] == "PEPTIDEK" and r["charge"] == 2
    assert r.get("rt") == 12.3 and r.get("im") == 0.9
    assert r.get("modified_seq_proforma") == "PEPT[UNIMOD:21]IDEK"
    assert r.get("gene") is None and r.get("gene", "x") == "x"      # absent column, as dict.get
    assert r.get("global_q_value") is None                            # present but NULL


def test_slim_row_shares_strings_and_has_no_dict():
    pool = {}
    a, b = _row(pool=pool), _row(seq="OTHERK", pool=pool)
    assert a.protein_group is b.protein_group                # one string per protein group
    assert a.modified_seq_proforma is a.stripped_seq          # unmodified: no second copy
    assert not hasattr(a, "__dict__")
    assert sys.getsizeof(a) < 200


def test_comparison_cut_works_on_slim_rows():
    rows = [_row(seq="KEEPK"), _row(seq="GLOBALK", gq=0.02), _row(seq="PROTK", pg="BAD"),
            _row(seq="RUNPGK", pgq=0.2)]
    prot = [{"protein_group": "BAD", "global_pg_q_value": 0.5, "pg_q_value": 0.001},
            {"protein_group": "P1;P2", "global_pg_q_value": 0.001, "pg_q_value": 0.001}]
    kept, prot_kept, n = q._apply_comparison_cut(rows, prot)
    assert [r["stripped_seq"] for r in kept] == ["KEEPK"]
    assert n["n_excluded_global_precursor_q"] == 1 and n["n_excluded_protein_q"] == 2
    assert [p["protein_group"] for p in prot_kept] == ["P1;P2"]


def test_loader_keeps_row_order_and_asks_for_tuples(monkeypatch):
    seen = {}

    def fake_query(sql, params, **kw):
        seen.update(kw)
        return [(f"SEQ{i}K", 2, 1.0, 1.0, 1.0, 0.0, 1.0, "PG", f"SEQ{i}K", None, None)
                for i in range(5)]
    monkeypatch.setattr(q, "query", fake_query)
    rows = q._engine_precursor_rows("00000000-0000-0000-0000-000000000000", "run")
    assert seen["fetch"] == "tuples"
    assert [r["stripped_seq"] for r in rows] == [f"SEQ{i}K" for i in range(5)]


def test_rows_of_one_run_are_read_once_and_only_one_run_is_kept(monkeypatch):
    calls = []
    monkeypatch.setattr(q, "_engine_precursor_rows", lambda s, rb: calls.append((s, rb)) or [])
    monkeypatch.setattr(q, "_engine_protein_rows", lambda s, rb: [])
    q._RUN_ROWS.clear()
    q._engine_run_rows("s1", "runA"); q._engine_run_rows("s1", "runA"); q._engine_run_rows("s2", "runA")
    assert calls == [("s1", "runA"), ("s2", "runA")]
    q._engine_run_rows("s9", "runB")
    assert q._RUN_ROWS["run"] == "runB" and list(q._RUN_ROWS["data"]) == [("s9", "runB")]
    q._RUN_ROWS.clear()


def test_only_one_comparison_runs_at_a_time_and_waiters_reuse_the_result():
    key = f"test_cmp_lock:{time.time()}"
    running, peak, made = [0], [0], [0]

    def producer():
        running[0] += 1; peak[0] = max(peak[0], running[0]); made[0] += 1
        time.sleep(0.15)
        running[0] -= 1
        return {"ok": True}

    def other():
        running[0] += 1; peak[0] = max(peak[0], running[0])
        time.sleep(0.15)
        running[0] -= 1
        return {"ok": 2}

    ts = [threading.Thread(target=q._cmp_cached, args=(key, producer)) for _ in range(3)]
    ts.append(threading.Thread(target=q._cmp_cached, args=(key + ":other", other)))
    [t.start() for t in ts]; [t.join() for t in ts]
    assert peak[0] == 1          # never two at once
    assert made[0] == 1          # the two waiters on the same key read the cached result


def test_kept_rows_are_freed_when_their_time_is_up(monkeypatch):
    monkeypatch.setattr(q, "_engine_precursor_rows", lambda s, rb: [])
    monkeypatch.setattr(q, "_engine_protein_rows", lambda s, rb: [])
    monkeypatch.setattr(q, "_RUN_ROWS_TTL", 0.1)
    q._RUN_ROWS.clear()
    q._engine_run_rows("s1", "runA")
    assert q._RUN_ROWS.get("run") == "runA"
    time.sleep(0.4)
    assert q._RUN_ROWS == {}                      # freed with no later request


def test_a_waiter_gives_up_with_a_busy_answer_instead_of_parking_forever(monkeypatch):
    monkeypatch.setattr(q, "_CMP_WAIT_S", 0.05)
    key = f"test_cmp_busy:{time.time()}"
    assert q._CMP_LOCK.acquire(timeout=1)
    try:
        out = q._cmp_cached(key, lambda: {"ok": True})
    finally:
        q._CMP_LOCK.release()
    assert out.get("busy") and "error" in out
    assert q.SLOW_CACHE.cached(key) is None       # the busy answer is not kept
    assert q._cmp_cached(key, lambda: {"ok": True}) == {"ok": True}


def test_read_connections_notice_a_dead_server(monkeypatch):
    """A read on a dead connection must fail, not wait for ever (the site hung on 2026-12-31)."""
    from app import db
    monkeypatch.setenv("DELIMP_PG_PASSWORD", "eyJx.y.z")
    monkeypatch.delenv("DELIMP_PG_SECRET", raising=False)
    monkeypatch.delenv("DELIMP_PG_TOKEN_FILE", raising=False)
    kw = db._conn_kwargs()
    assert kw["keepalives"] == 1
    assert kw["keepalives_idle"] + kw["keepalives_interval"] * kw["keepalives_count"] <= 120
