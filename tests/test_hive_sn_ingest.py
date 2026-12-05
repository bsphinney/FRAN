"""hive_sn_ingest: the parts that decide what a Hive Spectronaut run directory holds."""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ingest"))
import hive_sn_ingest as H  # noqa: E402

HDR = ["R.FileName", "PG.ProteinGroups", "PG.Genes", "EG.ModifiedSequence", "EG.Qvalue", "EG.IsDecoy",
       "EG.ApexRT", "EG.IonMobility", "FG.Charge", "FG.PrecMz", "FG.XICDBID", "F.FrgIon"]


def _db(path, fgids):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IonTraces (FGID INTEGER)")
    con.executemany("INSERT INTO IonTraces VALUES (?)", [(i,) for i in fgids])
    con.commit(); con.close()


def _run(tmp_path, name="S1", rows=None, dbs=None, done=True, stamp="20261202_052221"):
    run = tmp_path / name
    res = run / "results" / f"{stamp}_{name}"
    xic = res / f"{name}_XIC-DBs"
    xic.mkdir(parents=True)
    (res / f"{stamp}_{name}.sne").write_bytes(b"sne")
    for r, ids in (dbs or {"runA": [1, 2, 3], "runB": [1, 2, 3]}).items():
        _db(str(xic / f"{r}.xic.db"), ids)
    (res / f"{name}_AnalysisLog.txt").write_text(
        "INFO:    [02/12/2026 05:21:57] -> Current running version: 21.3.261130\n"
        "INFO:    [02/12/2026 05:22:00] -> Running /x/dotnet /x/SpectronautCMD.dll --setXICExportDirectory /o "
        "direct -n S1 -o /o/results -r /raw/runA.d -r /raw/runB.d -fasta /db/human.fasta -setTemp /tmp\n"
        "INFO:    [02/12/2026 05:22:00] -> Importing FASTA file '/db/human.fasta'...\n"
        "INFO:    [03/12/2026 02:06:11] -> Done\n")
    fr = run / "fran_report" / f"20261203_021635_{name}"
    fr.mkdir(parents=True)
    rows = rows if rows is not None else [("runA", 1, "0.001"), ("runA", 2, "0.2"), ("runB", 3, "0.0001")]
    body = ["\t".join(HDR)] + ["\t".join([r, "P1", "G1", "_PEPK_", q, "False", "5.0", "0.9", "2", "400.1", str(i), "y3"])
                                for r, i, q in rows]
    rep = fr / f"{name}_Report_FRAN (Normal).tsv"
    rep.write_text("\n".join(body) + "\n")
    os.utime(rep, (os.path.getmtime(rep) + 60,) * 2)       # exported after the .sne was saved
    if done:
        (run / "DONE.txt").write_text("2026-12-03 02:26:28\n")
    return run


def test_discover_finds_every_piece(tmp_path):
    d = H.discover(str(_run(tmp_path)))
    assert d["done"] and d["sne"].endswith(".sne") and len(d["xic_dbs"]) == 2
    assert d["report"].endswith("Report_FRAN (Normal).tsv") and d["analysis_log"]


def test_aborted_attempt_folders_are_ignored(tmp_path):
    run = _run(tmp_path)
    (run / "results" / "20261201_193146_S1").mkdir()         # a licence abort: a folder, no .sne
    assert H.discover(str(run))["result_dir"].endswith("20261202_052221_S1")


def test_two_whole_result_folders_is_a_problem_not_a_guess(tmp_path):
    run = _run(tmp_path)
    second = run / "results" / "20261204_000000_S1"
    (second / "S1_XIC-DBs").mkdir(parents=True)
    (second / "x.sne").write_bytes(b"s"); _db(str(second / "S1_XIC-DBs" / "runA.xic.db"), [1])
    problems, _, _ = H.check(H.discover(str(run)))
    assert any("need exactly one" in p for p in problems)


def test_analysis_log_gives_version_command_raw_files_fasta_and_times(tmp_path):
    log = H.read_analysis_log(H.discover(str(_run(tmp_path)))["analysis_log"])
    assert log["version"] == "21.3.261130"
    assert log["raw_files"] == ["/raw/runA.d", "/raw/runB.d"] and log["fastas"] == ["/db/human.fasta"]
    assert log["started"] == "2026-12-02 05:21:57" and log["ended"] == "2026-12-03 02:06:11"


def test_a_whole_consistent_run_passes(tmp_path):
    problems, _, facts = H.check(H.discover(str(_run(tmp_path))))
    assert problems == []
    assert facts["link"]["runs"]["runA"] == {"db": "runA.xic.db", "identified": 1, "identified_in_db": 1,
                                             "report_ids": 2, "db_fgids": 3}


def test_identified_precursor_without_traces_blocks(tmp_path):
    run = _run(tmp_path, rows=[("runA", 99, "0.001")], dbs={"runA": [1, 2]})
    problems, _, _ = H.check(H.discover(str(run)))
    assert any("no traces" in p for p in problems)


def test_unidentified_precursor_without_traces_does_not_block(tmp_path):
    run = _run(tmp_path, rows=[("runA", 1, "0.001"), ("runA", 99, "0.5")], dbs={"runA": [1]})
    assert H.check(H.discover(str(run)))[0] == []


def test_report_run_without_a_db_blocks(tmp_path):
    run = _run(tmp_path, rows=[("runA", 1, "0.001"), ("runC", 1, "0.001")], dbs={"runA": [1]})
    assert any("no XIC db" in p for p in H.check(H.discover(str(run)))[0])


def test_no_done_file_blocks(tmp_path):
    assert any("DONE.txt" in p for p in H.check(H.discover(str(_run(tmp_path, done=False))))[0])


def test_factory_report_is_not_accepted(tmp_path):
    run = _run(tmp_path)
    rep = H.discover(str(run))["report"]
    txt = open(rep).read().replace("FG.XICDBID", "FG.Id").replace("F.FrgIon", "F.Other")
    open(rep, "w").write(txt); os.utime(rep, (os.path.getmtime(rep) + 120,) * 2)
    problems, _, _ = H.check(H.discover(str(run)))
    assert any("required columns" in p and "xicdbid" in p and "fragment_ion" in p for p in problems)


def test_report_older_than_the_sne_blocks(tmp_path):
    run = _run(tmp_path)
    d = H.discover(str(run))
    os.utime(d["report"], (os.path.getmtime(d["sne"]) - 3600,) * 2)
    assert any("OLDER than the .sne" in p for p in H.check(H.discover(str(run)))[0])


def test_time_file(tmp_path):
    f = tmp_path / "t.txt"
    f.write_text("\tElapsed (wall clock) time (h:mm:ss or m:ss): 20:43:11\n\tMaximum resident set size (kbytes): 98765432\n")
    assert H.read_time_file(str(f)) == {"elapsed_s": 20 * 3600 + 43 * 60 + 11, "max_rss_gb": 98.8}


def test_apply_refuses_without_the_checks():
    with pytest.raises(SystemExit):
        sys.argv = ["x", "--run-dir", "/nope", "--apply", "--no-link-check"]
        H.main()


def test_xicdbid_is_read_exactly_not_through_a_float(tmp_path):
    big = 9007199254740993                                   # 2**53 + 1: a float rounds it
    run = _run(tmp_path, rows=[("runA", big, "0.001")], dbs={"runA": [big]})
    assert H.check(H.discover(str(run)))[0] == []
