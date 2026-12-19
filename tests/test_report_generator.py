"""Behavioural tests for report_generator parsing of real pipeline outputs."""
from pathlib import Path

from omicsflow.services.report_generator import ReportGenerator, _as_float


def test_as_float_rejects_na_and_nan():
    assert _as_float("NA") is None
    assert _as_float("nan") is None
    assert _as_float("") is None
    assert _as_float(None) is None
    assert _as_float("1.5") == 1.5
    assert _as_float("-2") == -2.0


def test_de_report_deseq2_with_na_rows(tmp_path):
    (tmp_path / "deseq2_results.csv").write_text(
        "Gene,baseMean,log2FoldChange,lfcSE,stat,pvalue,padj\n"
        "g1,100,2.5,0.1,25,1e-10,1e-8\n"
        "g2,50,-1.5,0.2,-7.5,1e-5,0.001\n"
        "g3,10,0.1,0.3,0.3,0.8,0.9\n"
        "g4,0,NA,NA,NA,NA,NA\n"
        "g5,5,0.5,0.2,2,0.04,0.06\n",
        encoding="utf-8",
    )
    report = ReportGenerator()._de_report("t1", tmp_path)
    assert "| deseq2 | 5 | 2 | 1 | 1 |" in report


def test_de_report_edger_fdr_logfc_columns(tmp_path):
    (tmp_path / "dge_results.csv").write_text(
        "Gene,logFC,logCPM,F,PValue,FDR\n"
        "g1,1.2,5,10,1e-6,1e-4\n"
        "g2,-2.0,4,20,1e-8,1e-6\n"
        "g3,0.1,3,0.1,0.9,0.95\n",
        encoding="utf-8",
    )
    report = ReportGenerator()._de_report("t2", tmp_path)
    assert "| dge | 3 | 2 | 1 | 1 |" in report


def test_de_report_without_significance_column_is_explicit(tmp_path):
    (tmp_path / "odd_results.csv").write_text("Gene,score\nA,1\nB,2\n", encoding="utf-8")
    report = ReportGenerator()._de_report("t3", tmp_path)
    assert "未识别 padj/FDR 列" in report


def test_rnaseq_report_maps_star_logs_to_samples(tmp_path):
    star = tmp_path / "star"
    star.mkdir()
    (star / "s1.Log.final.out").write_text(
        "                                 Number of input reads |\t1000\n"
        "                      Uniquely mapped reads number |\t800\n"
        "                           Uniquely mapped reads % |\t80.00%\n",
        encoding="utf-8",
    )
    (star / "s2.Log.final.out").write_text(
        "                                 Number of input reads |\t2000\n"
        "                      Uniquely mapped reads number |\t1800\n"
        "                           Uniquely mapped reads % |\t90.00%\n",
        encoding="utf-8",
    )
    report = ReportGenerator()._rnaseq_report("t4", tmp_path)
    assert "| s1 | 1000 | 800 | 80.00% |" in report
    assert "| s2 | 2000 | 1800 | 90.00% |" in report


def test_metagenomics_report_lists_every_bracken_file(tmp_path):
    (tmp_path / "a.bracken.species").write_text(
        "name\tnew_est_reads\tfraction_total_reads\n"
        "Species A\t100\t0.5\n", encoding="utf-8",
    )
    (tmp_path / "b.bracken.species").write_text(
        "name\tnew_est_reads\tfraction_total_reads\n"
        "Species B\t50\t0.25\n", encoding="utf-8",
    )
    report = ReportGenerator()._metagenomics_report("t5", tmp_path)
    assert "a.bracken.species" in report
    assert "b.bracken.species" in report
    assert "Species A" in report and "Species B" in report


def test_generate_report_writes_markdown(tmp_path):
    (tmp_path / "deseq2_results.csv").write_text(
        "Gene,log2FoldChange,padj\ng1,2,0.001\n", encoding="utf-8",
    )
    path = ReportGenerator().generate_report("t6", "de", str(tmp_path))
    assert path == str(tmp_path / "analysis_report.md")
    assert Path(path).is_file()
    assert "差异表达" in Path(path).read_text(encoding="utf-8")
