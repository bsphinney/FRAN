"""Tissue resolver rules and the health-scan gaps that hid the empty tissue column. No database."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ingest"))
import fran_health_scan as H  # noqa: E402
import resolve_sample_tissue as R  # noqa: E402


def one(text):
    return sorted(R.tissues(text))


CASES = {
    "FL230424_CatPlas-Dia_60m_10.d": ["plasma"], "CaUrinLu_dec22": ["urine"],
    "Cat13LeftVentriclLu": ["heart"], "Cat13ReMedu-Lu": ["kidney"], "Cat13Cereb-Lu": ["brain"],
    "poly(I:C) sera": ["serum"], "plasmid prep": [], "bone marrow": ["bone marrow"],
    "Cat-blood-95": ["blood (fraction not stated)"], "cat-bloodcell-pilot": ["blood cells"],
    "K562_std": ["cell line"], "U2OS": ["cell line"], "liver and brain": ["brain", "liver"], "Bat Plate 3": [],
}


def test_words():
    for text, want in CASES.items():
        assert one(text) == want, (text, one(text), want)


def test_coreomics_first_but_disagreement_is_a_conflict():
    r = R.resolve({"coreomics": {"plasma": "plasma"}, "file name": {"plasma": "Plas"}})
    assert r[:3] == ("resolved", "plasma", "coreomics")
    r = R.resolve({"coreomics": {"serum": "serum"}, "file name": {"plasma": "Plasm"}})
    assert r[:2] == ("conflict", None) and "coreomics=serum" in r[4]


def test_mixed_submission_does_not_label_a_run():
    assert R.resolve({"coreomics": {"plasma": "a", "urine": "b"}})[0] == "mixed"
    assert R.resolve({"coreomics": {"plasma": "a", "urine": "b"}, "file name": {"urine": "b"}})[1] == "urine"


def test_plate_list_does_not_label_the_whole_plate():
    text = {"s": ["Plate 3: AAAA+BBBB+CCCC+Bat Milk", ""], "t": ["54 plasma samples from cats", ""]}
    assert R.submission_tissues({"s"}, text) == {}
    assert list(R.submission_tissues({"t"}, text)) == ["plasma"]
    assert R.submission_tissues({"s", "t"}, text) == {}


def test_weekly_failure_survives_later_green_runs():
    sunday = {"steps": {"predict_tissue": {"rc": "timeout"}, "raw_md5": {"rc": 0}}}
    monday = {"steps": {"raw_md5": {"rc": 0}}}
    assert H.failing_steps([sunday, monday]) == {"predict_tissue": "timeout"}
    assert H.failing_steps([sunday, {"steps": {"predict_tissue": {"rc": 0}}}]) == {}


def test_tissue_has_a_floor():
    assert "sample_metadata.tissue_name" in H.FLOORS


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f(); print("ok", n)
