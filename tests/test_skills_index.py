"""Tests for the skills index (BM25 retrieval over skills/*.md)."""
import gzip
import textwrap

import pytest

from omicsflow.services.skills_index import SkillsIndex


@pytest.fixture()
def corpus(tmp_path):
    (tmp_path / "bio-de-deseq2-basics.md").write_text(
        textwrap.dedent(
            """\
            ---
            name: bio-de-deseq2-basics
            description: Differential expression with DESeq2 on RNA-seq counts.
            category: differential-expression
            ---
            # DESeq2 basics
            Build a DESeqDataSet and run the DESeq workflow.
            """
        )
    )
    (tmp_path / "bio-atac-seq-atac-qc.md").write_text(
        textwrap.dedent(
            """\
            ---
            name: bio-atac-seq-atac-qc
            description: ATAC-seq quality control, TSS enrichment and FRiP.
            category: atac-seq
            ---
            # ATAC QC
            Evaluate fragment size distribution and nucleosome periodicity.
            """
        )
    )
    return tmp_path


def test_search_ranks_the_matching_document_first(corpus):
    index = SkillsIndex(corpus)
    hits = index.search("deseq2 differential expression")
    assert hits, "search returned nothing for a document that exists"
    assert hits[0]["name"] == "bio-de-deseq2-basics"


def test_search_does_not_return_unrelated_documents(corpus):
    index = SkillsIndex(corpus)
    names = [h["name"] for h in index.search("nucleosome fragment size")]
    assert names == ["bio-atac-seq-atac-qc"]


def test_empty_query_returns_nothing(corpus):
    index = SkillsIndex(corpus)
    assert index.search("") == []
    assert index.search("   ") == []


def test_read_returns_full_body(corpus):
    index = SkillsIndex(corpus)
    body = index.read("bio-de-deseq2-basics")
    assert body is not None
    assert "DESeqDataSet" in body
    assert body.startswith("---"), "front matter should be preserved on disk reads"


def test_read_accepts_filename_stem(corpus):
    index = SkillsIndex(corpus)
    assert index.read("bio-de-deseq2-basics.md") is not None


def test_missing_document_returns_none(corpus):
    index = SkillsIndex(corpus)
    assert index.read("does-not-exist") is None
    assert index.metadata("does-not-exist") is None


def test_index_refreshes_when_a_file_changes(corpus):
    index = SkillsIndex(corpus)
    assert index.search("bisulfite methylation") == []

    (corpus / "bio-methylation.md").write_text(
        "---\nname: bio-methylation\ndescription: Bisulfite methylation calling.\n---\nbody"
    )
    hits = index.search("bisulfite methylation")
    assert [h["name"] for h in hits] == ["bio-methylation"]


def test_category_filter(corpus):
    index = SkillsIndex(corpus)
    hits = index.search("quality control", category="atac-seq")
    assert all(h["category"] == "atac-seq" for h in hits)


def test_missing_skills_dir_is_not_an_error(tmp_path):
    index = SkillsIndex(tmp_path / "nope")
    assert index.search("anything") == []
    assert index.stats()["skills_indexed"] == 0
