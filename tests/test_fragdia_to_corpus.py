"""FragDIA (FragPipe 25) -> the DIA-NN-shaped frame.

The shapes below are the ones measured on a real FragDIA 0.13.0 result: FragPipe column names,
retention times in seconds, `Is Contaminant` False on Cont_ rows, bare cysteine. Peptides and
accessions are made up.
"""
import importlib.util
import os
import sys

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

_HERE = os.path.dirname(os.path.abspath(__file__))
_INGEST = os.path.join(_HERE, "..", "ingest")
sys.path.insert(0, _INGEST)


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_INGEST, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fd = _load("fragdia_to_corpus")
_H2O = 18.0105646


def _mass(pep, extra=0.0):
    return sum(fd._AA[c] for c in pep) + _H2O + extra


def _row(**kw):
    pep = kw.get("Peptide", "AAADLMAYCEAHAK")
    r = {"Spectrum File": "run_A", "Peptide": pep, "Modified Peptide": pep, "Charge": 2,
         "Calculated M/Z": 500.5, "Calculated Peptide Mass": _mass(pep),
         "Assigned Modifications": "", "Precursor Q Value": 0.001,
         "Global Precursor Q Value": 0.0005, "Protein Q Value": 0.002,
         "Global Protein Q Value": 0.0002, "Library Precursor Q Value": 0.0,
         "Intensity": 1234.5, "Probability": 0.99, "Is Decoy": False, "Is Contaminant": False,
         "Is Unique": True, "Protein": "sp|P00001|ONE_HUMAN", "Protein ID": "P00001",
         "Protein Group": "P00001", "Gene": "ONE", "Mapped Proteins": "", "Mapped Genes": "",
         "Indistinguishable Proteins": "", "Indistinguishable Genes": "",
         "Apex Retention Time": 1216.2, "Retention Time Start": 1209.0,
         "Retention Time End": 1221.0, "Retention Time FWHM": 9.0, "Ion Mobility": 0.92,
         "Library Ion Mobility": 0.90, "Organism": "Homo sapiens"}
    r.update(kw)
    return r


def _frame(tmp_path, rows, workflow=None):
    out = tmp_path / "out" / "dia-quant-output"
    out.mkdir(parents=True)
    if workflow is not None:
        (tmp_path / "out" / "fragpipe.workflow").write_text(workflow)
    p = out / "precursor.parquet"
    pd.DataFrame(rows).to_parquet(p)
    return fd.to_diann_frame(str(p))


def test_seconds_become_minutes(tmp_path):
    d = _frame(tmp_path, [_row()])
    assert d["RT"].iloc[0] == pytest.approx(1216.2 / 60)
    assert d["RT.Start"].iloc[0] == pytest.approx(1209.0 / 60)
    assert d["RT.Stop"].iloc[0] == pytest.approx(1221.0 / 60)
    assert d["FWHM"].iloc[0] == pytest.approx(0.15)


def test_result_already_in_minutes_is_refused(tmp_path):
    with pytest.raises(fd.Refused, match="seconds"):
        _frame(tmp_path, [_row(**{"Apex Retention Time": 20.3, "Retention Time Start": 20.2,
                                  "Retention Time End": 20.4})])


def test_decoys_dropped_by_flag_and_by_tag(tmp_path):
    rows = [_row(),
            _row(Peptide="KAHAECYAMLDAAA", **{"Is Decoy": True, "Spectrum File": "run_B"}),
            _row(Peptide="AAAGELQEDSGLK", **{"Protein Group": "dcy_P00002", "Protein ID": "dcy_P00002",
                                             "Protein": "dcy_sp|P00002|TWO_HUMAN"})]
    d = _frame(tmp_path, rows, workflow="database.decoy-tag=dcy_\n")
    assert len(d) == 1
    assert d.attrs["fragdia"]["dropped_decoy"] == 2
    assert d.attrs["fragdia"]["decoy_tag"] == "dcy_"


def test_no_library_q_values_and_no_raw_quantity_when_absent(tmp_path):
    d = _frame(tmp_path, [_row()])
    for absent in ("Lib.PG.Q.Value", "Precursor.Quantity"):
        assert absent not in d.columns
    assert d["Lib.Q.Value"].iloc[0] == pytest.approx(0.0)      # one run: constant by definition
    assert d["Precursor.Normalised"].iloc[0] == pytest.approx(1234.5)


def test_q_values_and_identity_columns(tmp_path):
    d = _frame(tmp_path, [_row(), _row(Peptide="AAAGELQEDSGLK", **{"Precursor Q Value": 0.02})])
    assert len(d) == 1 and d.attrs["fragdia"]["dropped_above_q"] == 1
    r = d.iloc[0]
    assert (r["Q.Value"], r["Global.Q.Value"]) == pytest.approx((0.001, 0.0005))
    assert (r["PG.Q.Value"], r["Global.PG.Q.Value"]) == pytest.approx((0.002, 0.0002))
    assert r["Precursor.Mz"] == 500.5 and r["Precursor.Id"] == "AAADLMAYCEAHAK2"
    assert r["PEP"] == pytest.approx(0.01) and r["Proteotypic"] == 1


def test_contaminant_flag_ignored_prefix_kept(tmp_path):
    d = _frame(tmp_path, [_row(**{"Protein Group": "Cont_P02769", "Protein ID": "Cont_P02769",
                                  "Protein": "sp|Cont_P02769|ALBU_BOVIN", "Is Contaminant": False})])
    assert d["Protein.Group"].iloc[0] == "Cont_P02769"
    assert d.attrs["fragdia"]["contaminant_rows"] == 1


def test_shared_group_ids_and_genes(tmp_path):
    d = _frame(tmp_path, [_row(**{"Protein Group": "P0DMV8;P0DMV9", "Protein ID": "P0DMV8",
                                  "Gene": "HSPA1A", "Indistinguishable Genes": "HSPA1B",
                                  "Indistinguishable Proteins": "sp|P0DMV9|HS71B_HUMAN",
                                  "Mapped Proteins": "sp|P0DMV9|HS71B_HUMAN, sp|P11142|HSP7C_HUMAN"})])
    r = d.iloc[0]
    assert r["Protein.Group"] == "P0DMV8;P0DMV9"
    assert r["Protein.Ids"] == "P0DMV8;P0DMV9;P11142"
    assert r["Genes"] == "HSPA1A;HSPA1B"


def test_modifications_from_assigned_list():
    seq, dm = fd.modified_sequence("AMCSK", "2M(15.9949), 3C(57.0215), N-term(42.0106), 4S(79.9663)")
    assert seq == "(UniMod:1)AM(UniMod:35)C(UniMod:4)S(UniMod:21)K"
    assert dm == pytest.approx(15.9949 + 57.0215 + 42.0106 + 79.9663)
    assert fd.modified_sequence("QAK", "1Q(-17.0265)")[0] == "Q(UniMod:28)AK"
    assert fd.modified_sequence("CAK", "1C(-17.0265)")[0] == "C(UniMod:385)AK"
    assert fd.modified_sequence("AKK", "2K(100.0160)")[0] == "AK[+100.0160]K"   # unknown: kept as a mass


def test_modification_on_the_wrong_residue_is_refused():
    with pytest.raises(fd.Refused):
        fd.modified_sequence("AMCSK", "3M(15.9949)")
    with pytest.raises(fd.Refused):
        fd.modified_sequence("AMCSK", "oxidation")


def test_modified_row_passes_the_mass_check(tmp_path):
    pep = "AAADLMAYCEAHAK"
    d = _frame(tmp_path, [_row(**{"Assigned Modifications": "6M(15.9949)",
                                  "Modified Peptide": "AAADLM[147]AYCEAHAK",
                                  "Calculated Peptide Mass": _mass(pep, 15.9949)})])
    assert d["Modified.Sequence"].iloc[0] == "AAADLM(UniMod:35)AYCEAHAK"
    assert d["Stripped.Sequence"].iloc[0] == pep
    assert d.attrs["fragdia"]["modified_rows"] == 1


def test_unlisted_fixed_modification_is_refused(tmp_path):
    # Carbamidomethyl applied as a fixed mass but not listed: storing the bare sequence would
    # record the wrong peptidoform for every cysteine peptide.
    pep = "AAADLMAYCEAHAK"
    with pytest.raises(fd.Refused, match="calculated mass"):
        _frame(tmp_path, [_row(**{"Calculated Peptide Mass": _mass(pep, 57.021464)})])


def test_missing_values_do_not_slip_through(tmp_path):
    import numpy as np
    with pytest.raises(fd.Refused, match="calculated mass"):       # a NaN mass is not a pass
        _frame(tmp_path / "a", [_row(**{"Calculated Peptide Mass": np.nan})])
    d = _frame(tmp_path / "b", [_row(**{"Assigned Modifications": None, "Protein Group": None,
                                        "Is Unique": None}), _row(Peptide="AAAGELQEDSGLK")])
    assert d["Modified.Sequence"].iloc[0] == "AAADLMAYCEAHAK"
    assert d["Protein.Group"].iloc[0] == "P00001"                  # falls back to Protein ID
    assert d["Proteotypic"].isna().iloc[0]
    with pytest.raises(fd.Refused, match="Charge"):
        _frame(tmp_path / "c", [_row(Charge=None), _row(Peptide="AAAGELQEDSGLK")])
    d = _frame(tmp_path / "d", [_row(**{"Precursor Q Value": np.nan}), _row(Peptide="AAAGELQEDSGLK")])
    assert len(d) == 1 and d.attrs["fragdia"]["dropped_no_q"] == 1


def test_duplicate_precursor_keeps_the_most_confident(tmp_path):
    d = _frame(tmp_path, [_row(**{"Precursor Q Value": 0.009}), _row(**{"Precursor Q Value": 0.0001})])
    assert len(d) == 1 and d["Q.Value"].iloc[0] == pytest.approx(0.0001)
    assert d.attrs["fragdia"]["dropped_duplicate"] == 1


def test_group_with_a_target_member_is_not_a_decoy(tmp_path):
    d = _frame(tmp_path, [_row(**{"Protein Group": "P00001;rev_P00002"}),
                          _row(Peptide="AAAGELQEDSGLK", **{"Protein Group": "rev_P00003", "Protein ID": "rev_P00003"})])
    assert len(d) == 1 and d.attrs["fragdia"]["dropped_decoy"] == 1


def test_n_terminal_pyroglu_gets_the_same_name_either_way():
    assert fd.modified_sequence("QAK", "N-term(-17.0265)")[0] == "(UniMod:28)QAK"


def test_missing_columns_are_refused(tmp_path):
    r = _row()
    del r["Is Decoy"], r["Apex Retention Time"]
    with pytest.raises(fd.Refused, match="Is Decoy"):
        _frame(tmp_path, [r])


def test_run_stem():
    assert fd.clean_run("/data/stage/20260101_run_1_123.d") == "20260101_run_1_123"
    assert fd.clean_run("20260101_run_1_123") == "20260101_run_1_123"
    assert fd.clean_run("C:\\x\\run.raw") == "run"


def test_corpus_ingest_reads_a_fragdia_result(tmp_path):
    """End to end through corpus_ingest's own reader: the record every later step sees."""
    out = tmp_path / "out" / "dia-quant-output"
    out.mkdir(parents=True)
    pd.DataFrame([_row(), _row(**{"Spectrum File": "run_B"})]).to_parquet(out / "precursor.parquet")
    ci = _load("corpus_ingest")
    recs = list(ci._records(str(out / "precursor.parquet"), "fragdia"))
    assert len(recs) == 2
    x = recs[0]
    assert x["run"] == "run_A" and x["stripped_seq"] == "AAADLMAYCEAHAK" and x["charge"] == 2
    assert x["rt"] == pytest.approx(1216.2 / 60) and x["im"] == pytest.approx(0.92)
    assert x["normalized_intensity"] == pytest.approx(1234.5)
    assert x["intensity"] is None                       # no non-normalised quantity
    assert x["lib_q_value"] == pytest.approx(0.0)       # FragDIA's own value, constant per precursor
    assert x["lib_pg_q_value"] is None                  # no equivalent: NULL, never 0.0
    assert x["organism"] == "Homo sapiens" and x["protein_group"] == "P00001"
    ci._warn_unmapped_record_keys(x)                    # every key has somewhere to go


def test_version_and_database_from_the_workflow(tmp_path):
    out = tmp_path / "out"
    (out / "dia-quant-output").mkdir(parents=True)
    fasta = tmp_path / "db.fas"
    fasta.write_text(">sp|P00001|ONE_HUMAN One OS=Homo sapiens OX=9606 GN=ONE PE=1 SV=1\nAAAK\n"
                     ">sp|P00002|TWO_HUMAN Two OS=Homo sapiens OX=9606 GN=TWO PE=1 SV=1\nCCCK\n"
                     ">rev_sp|P00001|ONE_HUMAN One OS=Homo sapiens OX=9606 GN=ONE PE=1 SV=1\nKAAA\n"
                     ">rev_sp|P00002|TWO_HUMAN Two OS=Homo sapiens OX=9606 GN=TWO PE=1 SV=1\nKCCC\n")
    (out / "fragpipe.workflow").write_text(
        "# Version info:\n# FragPipe version 25.0\n# FragDIA version 0.13.0\n"
        f"database.db-path={fasta}\ndatabase.decoy-tag=rev_\n")
    (out / "dia-quant-output" / "log.txt").write_text(
        "[2026-01-01 00:00:00 INFO ] FragDIA 0.13.0 (abc1234, 2026-01-01; linux x86_64)\n")
    report = str(out / "dia-quant-output" / "precursor.parquet")
    ev = _load("engine_version")
    assert ev.detect("fragdia", report, str(out / "dia-quant-output")) == "0.13.0 (FragPipe 25.0)"
    ef = _load("engine_fasta")
    found = ef.detect_all("fragdia", report, str(out / "dia-quant-output"))
    assert found and found["source"] == "fragpipe_workflow"
    db = found["databases"][0]
    assert db["file_name"] == "db.fas"
    # FragPipe's FASTA carries its decoys; they are not proteins of the database.
    assert db["n_entries"] == 2 and db["n_decoy_entries"] == 2


def test_raw_quantities_predicted_rt_and_protein_maxlfq_are_kept(tmp_path):
    out = tmp_path / "out" / "dia-quant-output"
    out.mkdir(parents=True)
    (out / "combined_protein.tsv").write_text(
        "Protein\tProtein ID\trun_A Intensity\trun_A MaxLFQ Intensity\trun_B MaxLFQ Intensity\n"
        "sp|P00001|ONE_HUMAN\tP00001\t10\t777.5\t0\n")
    rows = [_row(**{"MS2 Raw Intensity": 900.0, "MS1 Raw Intensity": 4000.0, "MS1 Intensity": 3900.0,
                    "Library Retention Time": 20.4}),
            _row(**{"Spectrum File": "run_B", "MS2 Raw Intensity": 800.0, "MS1 Raw Intensity": 3000.0,
                    "MS1 Intensity": 2900.0, "Library Retention Time": 10.1,
                    "Apex Retention Time": 600.0, "Retention Time Start": 590.0,
                    "Retention Time End": 610.0})]
    p = out / "precursor.parquet"
    pd.DataFrame(rows).to_parquet(p)
    d = fd.to_diann_frame(str(p)).set_index("Run")
    assert d.loc["run_A", "Precursor.Quantity"] == pytest.approx(900.0)
    assert d.loc["run_A", "Ms1.Area"] == pytest.approx(4000.0)
    assert d.loc["run_A", "Ms1.Normalised"] == pytest.approx(3900.0)
    assert d.loc["run_A", "PG.MaxLFQ"] == pytest.approx(777.5)
    assert pd.isna(d.loc["run_B", "PG.MaxLFQ"])          # 0 there means "not quantified"
    assert "Predicted.RT" in d.columns


def test_library_rt_on_another_scale_is_not_stored_as_minutes(tmp_path):
    d = _frame(tmp_path, [_row(**{"Library Retention Time": 95.0}),
                          _row(**{"Peptide": "AAADLMAYAEAHAK", "Modified Peptide": "AAADLMAYAEAHAK",
                                  "Calculated Peptide Mass": _mass("AAADLMAYAEAHAK"),
                                  "Library Retention Time": -20.0, "Apex Retention Time": 1300.0})])
    assert "Predicted.RT" not in d.columns


def test_empty_blended_intensity_still_loads_the_raw_quantity(tmp_path):
    d = _frame(tmp_path, [_row(**{"Intensity": float("nan"), "MS2 Raw Intensity": 55.0})])
    assert pd.isna(d["Precursor.Normalised"].iloc[0])
    assert d["Precursor.Quantity"].iloc[0] == pytest.approx(55.0)


def test_library_q_that_varies_by_run_is_not_a_library_value(tmp_path):
    d = _frame(tmp_path, [_row(**{"Library Precursor Q Value": 0.001}),
                          _row(**{"Spectrum File": "run_B", "Library Precursor Q Value": 0.004})])
    assert "Lib.Q.Value" not in d.columns


def test_gene_maxlfq_and_protein_pep(tmp_path):
    out = tmp_path / "out" / "dia-quant-output"
    out.mkdir(parents=True)
    (out / "combined_gene.tsv").write_text("Gene\tProteins\trun_A MaxLFQ Intensity\nONE\tx\t42.5\n")
    p = out / "precursor.parquet"
    pd.DataFrame([_row(**{"Protein Probability": 0.99})]).to_parquet(p)
    d = fd.to_diann_frame(str(p))
    assert d["Genes.MaxLFQ"].iloc[0] == pytest.approx(42.5)
    assert d["PG.PEP"].iloc[0] == pytest.approx(0.01)
