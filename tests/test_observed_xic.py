"""app/observed_xic: the XIC panel reads DIA-NN lanes and Spectronaut full lanes."""
import pytest

ox = pytest.importorskip("app.observed_xic")


class _Tbl:
    def __init__(self, rows): self.rows = rows
    def to_table(self): return self
    def to_pylist(self): return self.rows


class _DS:
    def __init__(self, rows): self.rows, self.filters = rows, []
    def scanner(self, columns=None, filter=None):
        self.filters.append(filter)
        return _Tbl(self.rows)


def _row(labels, levels, mod="_PEPTIDEK_", q=0.001):
    n = len(labels)
    return {"stripped_seq": "PEPTIDEK", "modified_seq": mod, "charge": 2, "rt": 10.0, "q_value": q,
            "is_decoy": False, "trace_label": labels, "trace_ms_level": levels,
            "trace_rt": [[9.9, 10.0, 10.1]] * n, "trace_intensity": [[1.0, float(5 + k), 1.0] for k in range(n)]}


def _serve(monkeypatch, basename, rows):
    ds = _DS(rows)
    monkeypatch.setattr(ox, "_lanes", lambda seq, limit=3: [basename])
    monkeypatch.setattr(ox, "_dataset", lambda b, c: ds)
    monkeypatch.setattr(ox, "_charge_distribution", lambda seq: [])
    return ds, ox.lane_xic("PEPTIDEK")


@pytest.mark.parametrize("label,want", [
    ("y7^1", ("y", 7, None, 1)), ("b4-H2O^2", ("b", 4, "H2O", 2)),          # DIA-NN
    ("y7+", ("y", 7, None, 1)), ("y10++", ("y", 10, None, 2)), ("b3+ -H2O", ("b", 3, "H2O", 1)),  # Spectronaut
    ("index", None), ("mono-isotopic", None), ("M+1", None), ("ms1", None), ("", None), (None, None)])
def test_fragment_labels_of_both_engines(label, want):
    assert ox._parse_ion(label) == want


def test_spectronaut_lane_serves_only_identified_rows(monkeypatch):
    ds, out = _serve(monkeypatch, "X__70a5ec7c.full.xic.lance",
                     [_row(["mono-isotopic", "y5+", "M+1", "y6++"], [1, 2, 1, 2])])
    assert "identified = true" in ds.filters[0] and "is_decoy = false" in ds.filters[0]
    p = out["precursors"][0]
    assert out["available"] and p["engine"] == "Spectronaut"
    assert sorted((f["ion"], f["charge"]) for f in p["fragments"]) == [("y5", 1), ("y6", 2)]


def test_spectronaut_ms1_is_the_monoisotopic_trace_not_an_isotope(monkeypatch):
    _, out = _serve(monkeypatch, "X.full.xic.lance", [_row(["M+1", "mono-isotopic", "y5+"], [1, 1, 2])])
    assert [t["i"] for t in out["precursors"][0]["ms1"]] == [1.0, 6.0, 1.0]      # trace index 1


def test_diann_lane_is_read_as_before(monkeypatch):
    ds, out = _serve(monkeypatch, "S.diann.xic.lance", [_row(["ms1", "index", "y7^1"], [1, 2, 2], mod="PEPTIDEK")])
    assert "identified" not in ds.filters[0]
    p = out["precursors"][0]
    assert p["engine"] == "DIA-NN" and [f["label"] for f in p["fragments"]] == ["y7^1"] and p["ms1"]


def test_spectronaut_carbamidomethyl_notation_still_gets_fragment_mz():
    assert ox._only_cam("_AAC[Carbamidomethyl (C)]K_", "AACK")
    assert not ox._only_cam("_[Acetyl (Protein N-term)]AACK_", "AACK")


def test_lane_map_takes_both_kinds_and_prefers_diann(monkeypatch):
    seen = {}
    def q(sql, *a, **k):
        seen["sql"] = sql
        return [{"sid": "a", "lance_path": "/x/A.full.xic.lance"}, {"sid": "b", "lance_path": "/x/B.full.xic.lance"},
                {"sid": "a", "lance_path": "/x/A.diann.xic.lance"}]
    monkeypatch.setattr(ox.db, "query", q)
    ox._LANE_CACHE.update(at=0.0, rows={})
    assert ox._lane_map() == {"a": "A.diann.xic.lance", "b": "B.full.xic.lance"}
    assert ".full.xic.lance" in seen["sql"] and ".diann.xic.lance" in seen["sql"]
    ox._LANE_CACHE.update(at=0.0, rows={})
