"""Engine comparisons computed ahead: the app uses a stored result only while it is current."""
import decimal
import importlib.util
import json
import os

import pytest

from app import queries as q
from app.db import SLOW_CACHE

_spec = importlib.util.spec_from_file_location(
    "precompute_engine_comparisons",
    os.path.join(os.path.dirname(__file__), "..", "ingest", "precompute_engine_comparisons.py"))
pre = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pre)


def _searches():
    return [{"search_id": "s1", "ingested_at": "t1", "n_in_this_run": 10, "search_engine": "diann"},
            {"search_id": "s2", "ingested_at": "t1", "n_in_this_run": 12, "search_engine": "spectronaut"},
            {"search_id": "s3", "ingested_at": "t1", "n_in_this_run": 11, "search_engine": "fragdia"}]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("FRAN_CMP_STORE_DIR", raising=False)
    monkeypatch.setattr(q, "_cmp_store_dir", lambda: None)
    monkeypatch.setattr(q, "resolve_run_key", lambda k: "REAL" if k == "run-abc" else k)
    state = {"searches": _searches(), "asked": [], "row": None, "raise": False}
    monkeypatch.setattr(q, "engine_run_searches", lambda rb: state["searches"])

    def fake_query(sql, params=None, **kw):
        state["asked"].append((params, kw.get("tables")))
        if state["raise"]:
            raise RuntimeError("relation does not exist")
        return state["row"]
    monkeypatch.setattr(q, "query", fake_query)
    q._CMP_PRE_OFF_UNTIL[0] = 0.0
    SLOW_CACHE.clear()
    yield state
    q._CMP_PRE_OFF_UNTIL[0] = 0.0
    SLOW_CACHE.clear()


def _boom():
    raise AssertionError("computed although a current stored result exists")


def test_a_current_stored_result_is_served_without_computing(env):
    env["row"] = {"result": {"raw_basename": "REAL", "n": 3}}
    out = q._cmp_cached("engine_comparison_all:run-abc", _boom, "run-abc", ("all", "", ""))
    assert out == {"raw_basename": "run-abc", "n": 3}       # the caller's own key, not the real name
    params, tables = env["asked"][0]
    assert params[0] == "REAL" and params[1:4] == ("all", "", "")
    assert params[4] == q._cmp_state_hash(q._cmp_run_state("run-abc")[2])
    assert params[5] == q._CMP_RESULT_VERSION and tables == ["delimp_engine_comparison"]


def test_the_lookup_asks_for_the_current_state_so_a_reloaded_search_misses(env):
    q._cmp_cached("k1", lambda: {"n": 1}, "run-abc", ("all", "", ""))
    h1 = env["asked"][-1][0][4]
    env["searches"][0]["ingested_at"] = "t2"
    SLOW_CACHE.clear()
    q._cmp_cached("k1", lambda: {"n": 1}, "run-abc", ("all", "", ""))
    assert env["asked"][-1][0][4] != h1


def test_no_stored_result_computes(env):
    assert q._cmp_cached("k2", lambda: {"n": 9}, "run-abc", ("all", "", "")) == {"n": 9}


def test_a_default_pair_is_looked_up_under_the_pair_the_page_would_pick(env):
    q._cmp_cached("k3", lambda: {"n": 1}, "run-abc", ("pair", "", ""))
    assert env["asked"][-1][0][1:4] == ("pair", "diann", "fragdia")
    SLOW_CACHE.clear()
    q._cmp_cached("k4", lambda: {"n": 1}, "run-abc", ("pair", "spectronaut", "nonsense"))
    assert env["asked"][-1][0][1:4] == ("pair", "spectronaut", "diann")


def test_pair_names_follow_engine_comparison(env):
    # engine_comparison: a = requested or first by name; b = requested or first other by name
    assert q._cmp_pair_names(_searches(), "", "") == ("diann", "fragdia")
    assert q._cmp_pair_names(_searches(), "fragdia", "") == ("fragdia", "diann")
    assert q._cmp_pair_names(_searches(), "fragdia", "spectronaut") == ("fragdia", "spectronaut")


def test_a_missing_table_is_not_asked_again_for_a_while(env):
    env["raise"] = True
    assert q._cmp_cached("k5", lambda: {"n": 1}, "run-abc", ("all", "", "")) == {"n": 1}
    n = len(env["asked"])
    SLOW_CACHE.clear()
    assert q._cmp_cached("k5", lambda: {"n": 2}, "run-abc", ("all", "", "")) == {"n": 2}
    assert len(env["asked"]) == n


def test_a_stored_error_or_text_result_is_handled(env):
    env["row"] = {"result": {"error": "x"}}
    assert q._cmp_cached("k6", lambda: {"n": 4}, "run-abc", ("all", "", "")) == {"n": 4}
    SLOW_CACHE.clear()
    env["row"] = {"result": json.dumps({"n": 5})}
    assert q._cmp_cached("k6", _boom, "run-abc", ("all", "", "")) == {"n": 5}


def test_drill_down_lists_do_not_touch_the_table(env):
    q._cmp_cached("k7", lambda: {"rows": [1]}, "run-abc")
    assert env["asked"] == []


def test_plain_values_are_valid_for_jsonb():
    v = pre.plain({"a": float("nan"), "b": decimal.Decimal("3"), "c": decimal.Decimal("1.5"),
                   "d": (1, 2), "e": {1: float("inf")}, "f": True, "g": None, "h": {"x"}})
    assert v == {"a": None, "b": 3, "c": 1.5, "d": [1, 2], "e": {"1": None}, "f": True, "g": None, "h": ["x"]}
    json.dumps(v, allow_nan=False)


def test_one_all_view_and_every_ordered_pair_per_run():
    class Q:
        def engine_comparison_all(self, rb):
            return {"n": 1}
        def engine_comparison(self, rb, a, b):
            return {"error": "none"} if (a, b) == ("diann", "fragdia") else {"a": a, "b": b}
    out = pre.results_for_run(Q(), "REAL", _searches())
    assert out[0][:3] == ("all", "", "")
    pairs = {(a, b) for k, a, b, _ in out if k == "pair"}
    assert len(pairs) == 5 and ("diann", "fragdia") not in pairs and ("fragdia", "diann") in pairs


def test_the_table_definition_and_the_app_agree_on_columns():
    for col in ("raw_basename", "kind", "engine_a", "engine_b", "state_hash", "result_version", "result"):
        assert col in pre.DDL and col in pre.UPSERT


def test_a_timeout_does_not_switch_the_lookup_off(env, monkeypatch):
    def slow(sql, params=None, **kw):
        env["asked"].append((params, kw.get("tables")))
        raise TimeoutError("canceling statement due to statement timeout")
    monkeypatch.setattr(q, "query", slow)
    q._cmp_cached("k8", lambda: {"n": 1}, "run-abc", ("all", "", ""))
    SLOW_CACHE.clear()
    q._cmp_cached("k8", lambda: {"n": 1}, "run-abc", ("all", "", ""))
    assert len(env["asked"]) == 2


class _Cur:
    def __init__(self, log, current):
        self.log, self.current, self.last = log, current, None
    def execute(self, sql, params=None):
        self.last = sql
        self.log.append((" ".join(sql.split())[:40], params))
    def fetchone(self):
        return (1,) if self.current else None


class _Con:
    def __init__(self, log, current):
        self.log, self.c = log, _Cur(log, current)
    def cursor(self):
        return self.c
    def commit(self):
        self.log.append(("COMMIT", None))
    def rollback(self):
        self.log.append(("ROLLBACK", None))
    def close(self):
        pass


def _job(monkeypatch, env, current, argv):
    log = []
    monkeypatch.setattr(pre, "_write_conn", lambda: _Con(log, current))
    monkeypatch.setattr(q, "engine_comparison_all", lambda rb: q._cmp_cached("a:" + rb, lambda: {"n": 1}, rb, ("all", "", "")))
    monkeypatch.setattr(q, "engine_comparison", lambda rb, a, b: q._cmp_cached(f"p:{rb}:{a}:{b}", lambda: {"a": a}, rb, ("pair", a, b)))
    env["row"] = {"result": {"n": "STORED"}}
    rc = pre.main(argv)
    return rc, log


def test_the_job_computes_and_never_reads_back_a_stored_result(env, monkeypatch):
    rc, log = _job(monkeypatch, env, current=True, argv=["--apply", "--run", "REAL", "--force"])
    assert rc == 0 and env["asked"] == []                    # the stored-result lookup was never used
    writes = [p for s, p in log if s.startswith("INSERT")]
    assert len(writes) == 7 and all("STORED" not in w[6] for w in writes)


def test_a_run_is_written_in_one_transaction(env, monkeypatch):
    rc, log = _job(monkeypatch, env, current=False, argv=["--apply", "--run", "REAL"])
    steps = [s for s, _ in log]
    i = next(k for k, s in enumerate(steps) if s.startswith("DELETE"))
    assert all(s.startswith("INSERT") for s in steps[i + 1:i + 8]) and steps[i + 8] == "COMMIT"


def test_a_current_run_is_skipped_without_force(env, monkeypatch):
    rc, log = _job(monkeypatch, env, current=True, argv=["--apply", "--run", "REAL"])
    assert not any(s.startswith("INSERT") for s, _ in log)


def test_the_job_gives_reads_more_time_than_the_page_and_stops_after_repeated_failures(env, monkeypatch):
    seen = []
    def q_fake(sql, params=None, **kw):
        seen.append(kw.get("timeout_ms"))
        return None
    monkeypatch.setattr(q, "query", q_fake)
    log = []
    monkeypatch.setattr(pre, "_write_conn", lambda: _Con(log, False))
    def boom(rb):
        q.query("SELECT 1", (), tables=["delimp_precursors"], timeout_ms=60000)
        raise RuntimeError("statement timeout")
    monkeypatch.setattr(q, "engine_comparison_all", boom)
    rc = pre.main(["--apply", "--run", "A", "--run", "B", "--run", "C", "--run", "D",
                   "--read-timeout-s", "900", "--stop-after-failures", "2"])
    assert rc == 1 and seen == [900000, 900000]              # two tries, then it gave up


def test_watchdog_exits_when_a_run_makes_no_progress():
    import time as _t
    import ingest.precompute_engine_comparisons as pc
    codes = []
    beat = [_t.time() - 100]
    pc._watchdog(beat, limit_s=5, check_s=0.02, _exit=lambda c: (codes.append(c), beat.__setitem__(0, _t.time())))
    _t.sleep(0.3)
    assert codes and codes[0] == 4


def test_watchdog_stays_quiet_while_runs_progress():
    import time as _t
    import ingest.precompute_engine_comparisons as pc
    codes = []
    pc._watchdog([_t.time()], limit_s=60, check_s=0.02, _exit=codes.append)
    _t.sleep(0.2)
    assert codes == []
