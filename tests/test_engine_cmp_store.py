"""Saved engine-comparison results: computed once per state of a run's searches, reused after."""
import json
import os

import pytest

from app import queries as q
from app.db import SLOW_CACHE


def _searches(stamp="2026-12-30", n=2):
    return [{"search_id": f"s{i}", "ingested_at": stamp, "n_in_this_run": 10 + i,
             "search_engine": f"e{i}"} for i in range(n)]


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("FRAN_CMP_STORE_DIR", str(tmp_path))
    monkeypatch.setattr(q, "resolve_run_key", lambda k: k)
    state = {"searches": _searches()}
    monkeypatch.setattr(q, "engine_run_searches", lambda rb: state["searches"])
    SLOW_CACHE.clear()
    yield tmp_path, state
    SLOW_CACHE.clear()


def test_result_is_saved_and_reused_after_memory_is_lost(store):
    d, _ = store
    calls = []
    def prod():
        calls.append(1)
        return {"n": 5, "rows": [{"a": 1.5}]}
    assert q._cmp_cached("k:run1", prod, "run1") == {"n": 5, "rows": [{"a": 1.5}]}
    assert len(list(d.glob("*.json"))) == 1
    SLOW_CACHE.clear()                               # a restart, or the 30 minutes ran out
    assert q._cmp_cached("k:run1", prod, "run1") == {"n": 5, "rows": [{"a": 1.5}]}
    assert len(calls) == 1


def test_a_reloaded_search_is_computed_again(store):
    _, state = store
    calls = []
    def prod():
        calls.append(1)
        return {"n": len(calls)}
    q._cmp_cached("k:run1", prod, "run1")
    SLOW_CACHE.clear()
    state["searches"] = _searches(stamp="2026-12-31")
    assert q._cmp_cached("k:run1", prod, "run1") == {"n": 2}


def test_another_key_or_run_does_not_share_a_file(store):
    d, _ = store
    q._cmp_cached("k:run1", lambda: {"n": 1}, "run1")
    q._cmp_cached("k2:run1", lambda: {"n": 2}, "run1")
    assert len(list(d.glob("*.json"))) == 2
    SLOW_CACHE.clear()
    assert q._cmp_cached("k2:run1", lambda: {"n": 99}, "run1") == {"n": 2}


def test_errors_and_busy_answers_are_not_saved(store):
    d, _ = store
    q._cmp_cached("k:run1", lambda: {"error": "fewer than two searches cover this run"}, "run1")
    q._cmp_store_write(str(d / "x.json"), {"busy": True, "error": "busy"})
    q._cmp_store_write(str(d / "y.json"), {"_partial": True, "n": 1})
    assert list(d.glob("*.json")) == []


def test_off_without_a_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("FRAN_CMP_STORE_DIR", raising=False)
    monkeypatch.setattr(os.path, "isdir", lambda p: False)
    assert q._cmp_store_dir() is None
    assert q._cmp_store_path("k", "run1") is None


def test_a_damaged_file_or_unwritable_folder_never_fails_the_request(store, monkeypatch):
    d, _ = store
    path = q._cmp_store_path("k:run1", "run1")
    open(path, "w").write("{not json")
    assert q._cmp_cached("k:run1", lambda: {"n": 7}, "run1") == {"n": 7}
    assert json.load(open(path)) == {"n": 7}
    SLOW_CACHE.clear()
    monkeypatch.setenv("FRAN_CMP_STORE_DIR", "/nonexistent-root/nope")
    assert q._cmp_cached("k:run9", lambda: {"n": 8}, "run9") == {"n": 8}


def test_old_files_are_removed_past_the_limit(store, monkeypatch):
    d, _ = store
    monkeypatch.setattr(q, "_CMP_STORE_MAX_FILES", 3)
    for i in range(6):
        p = d / f"f{i}.json"
        q._cmp_store_write(str(p), {"n": i})
        os.utime(p, (1000 + i, 1000 + i))
    left = sorted(x.name for x in d.glob("*.json"))
    assert left == ["f3.json", "f4.json", "f5.json"]


def test_a_saved_result_expires(store, monkeypatch):
    calls = []
    def prod():
        calls.append(1)
        return {"n": len(calls)}
    q._cmp_cached("k:run1", prod, "run1")
    path = q._cmp_store_path("k:run1", "run1")
    old = os.path.getmtime(path) - q._CMP_STORE_MAX_AGE_S - 60
    os.utime(path, (old, old))
    SLOW_CACHE.clear()
    assert q._cmp_cached("k:run1", prod, "run1") == {"n": 2}


def test_a_failed_write_leaves_no_temporary_file(store, monkeypatch):
    d, _ = store
    monkeypatch.setattr(q._json, "dump", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    q._cmp_store_write(str(d / "z.json"), {"n": 1})
    assert list(d.iterdir()) == []
