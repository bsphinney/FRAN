import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ingest"))
import search_fingerprint as SF  # noqa: E402

ROWS = [("D:\\x\\Run_A.d", "_PEPTIDEK_", 2, 0.001, False), ("Run_B.raw", "_PEPTIDEK_", 2, 0.002, False),
        ("Run_B.raw", "_AC[Carbamidomethyl (C)]DK_", 3, 0.009, False)]


def test_same_content_gives_the_same_fingerprint_whatever_the_order_or_repeats():
    a = SF.from_rows(ROWS)
    b = SF.from_rows(list(reversed(ROWS)) + [ROWS[0]])           # fragment-level repeat
    assert a == b
    assert (a["n_runs"], a["n_precursors"], a["n_pairs"]) == (2, 2, 3)


def test_run_spelling_and_charge_type_do_not_matter():
    assert SF.from_rows(ROWS) == SF.from_rows([("run_a", "_PEPTIDEK_", "2.0", 0.001, False)] + ROWS[1:])


def test_rows_over_one_percent_decoys_and_missing_q_are_left_out():
    extra = [("Run_A.d", "_XXXK_", 2, 0.02, False), ("Run_A.d", "_YYYK_", 2, 0.001, True),
             ("Run_A.d", "_ZZZK_", 2, None, False)]
    assert SF.from_rows(ROWS + extra) == SF.from_rows(ROWS)


def test_a_different_analysis_of_the_same_runs_differs_only_in_the_pairs():
    a = SF.from_rows(ROWS)
    b = SF.from_rows(ROWS[:2] + [("Run_B.raw", "_OTHERK_", 3, 0.009, False)])
    assert a["runs_md5"] == b["runs_md5"] and a["pairs_md5"] != b["pairs_md5"]


def test_norm_run_agrees_with_the_lane_job():
    import fill_spectrum_lanes as F
    for x in ("D:\\a\\Run_A.d", "/x/y/Run_B.RAW", "plain", "a.b.mzML", "/x/Run.d/"):
        assert SF.norm_run(x) == F.norm_run(x)


def test_fingerprint_of_a_tsv_report():
    d = tempfile.mkdtemp()
    f = os.path.join(d, "x_Report_FRAN (Normal).tsv")
    with open(f, "w") as fh:
        fh.write("R.FileName\tEG.ModifiedSequence\tFG.Charge\tEG.Qvalue\tEG.IsDecoy\n")
        for run, seq, z, q, dec in ROWS:
            fh.write(f"{run}\t{seq}\t{z}\t{q}\t{dec}\n")
    assert SF.fingerprint(f) == SF.from_rows(ROWS)


class _Cur:
    def __init__(self, exists):
        self.exists, self.sql = exists, []

    def execute(self, sql, args=None):
        self.sql.append((sql, args))

    def fetchone(self):
        return ("delimp_search_fingerprint",) if self.exists else (None,)


class _Con:
    def __init__(self, exists):
        self.cur, self.commits = _Cur(exists), 0

    def cursor(self):
        return self.cur

    def commit(self):
        self.commits += 1


def test_store_writes_nothing_when_the_table_is_absent():
    c = _Con(False)
    assert SF.store(c, "sid", SF.from_rows(ROWS), "/r") is False
    assert len(c.cur.sql) == 1 and c.commits == 0
    c = _Con(True)
    assert SF.store(c, "sid", SF.from_rows(ROWS), "/r") is True
    assert "ON CONFLICT (search_id)" in c.cur.sql[1][0] and c.commits == 1
