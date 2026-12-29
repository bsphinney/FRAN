"""Which parked sets take the per-run mass accuracy route, from their step-1b evidence."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ingest"))
import corpus_diann_drip as d          # noqa: E402
import requeue_parked as rq            # noqa: E402


def _set(tmp_path, monkeypatch, name, window):
    monkeypatch.setattr(d, "OUT_ROOT", str(tmp_path))
    p = tmp_path / name / "output" / "search"
    p.mkdir(parents=True)
    if window is not None:
        (p / "window.json").write_text(json.dumps(window))


def test_disagreeing_probes_are_marked(tmp_path, monkeypatch):
    _set(tmp_path, monkeypatch, "a", {"mass_acc_refused": [
        "the probed runs disagree on MS2: 10, 17, 20 ppm spans 59% of the median (17 ppm)"]})
    assert rq.evidence("a") == (True, "probes disagree on mass accuracy")


def test_one_usable_probe_is_marked(tmp_path, monkeypatch):
    _set(tmp_path, monkeypatch, "a", {"mass_acc_refused": [
        "only 1 run logged everything asked, and mass accuracy is pinned from the median of at least 2"]})
    assert rq.evidence("a")[0] is True


def test_other_causes_are_left_alone(tmp_path, monkeypatch):
    _set(tmp_path, monkeypatch, "band", {"mass_acc_refused": ["MS2 median 45 ppm is outside the band"]})
    _set(tmp_path, monkeypatch, "failed", {"failed": [{"file": "x"}], "mass_acc_refused": []})
    _set(tmp_path, monkeypatch, "fine", {"stopped_because": "measured", "window_radius": 8})
    _set(tmp_path, monkeypatch, "none", None)
    assert [rq.evidence(n)[0] for n in ("band", "failed", "fine", "none")] == [False] * 4


def test_radius_disagreement_is_marked(tmp_path, monkeypatch):
    _set(tmp_path, monkeypatch, "a", {"window_radius": None, "radii_agree": False,
                                      "probes": [{"radius": 4}, {"radius": 11}]})
    assert rq.evidence("a") == (True, "probes disagree on the scan-window radius")


def test_per_run_flags_are_diann_unrelated_runs_mode():
    assert d.PER_RUN_FLAGS == ("--individual-mass-acc", "--individual-windows")
