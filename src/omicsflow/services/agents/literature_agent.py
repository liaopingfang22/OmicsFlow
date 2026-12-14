"""Literature agent: real PubMed lookups, and honest emptiness.

The previous version returned a hard-coded list of "key papers" per analysis
type. Those titles were not verified against PubMed, so the platform could cite
work that does not exist — unacceptable in a lab report.

This version queries NCBI E-utilities live, returns PMIDs with titles and
journals, and returns an empty list (with a reason) when the network or query
fails, instead of falling back to invented citations.
"""
from __future__ import annotations

import logging
from typing import Optional
from xml.etree import ElementTree

import httpx

from omicsflow.config import get_settings
from omicsflow.services.agents.base import AgentResponse, BaseAgent

logger = logging.getLogger("omicsflow.agent.literature")

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_TIMEOUT = 20.0

# Analysis-type -> a query that is specific enough to be useful.
QUERY_TEMPLATES = {
    "rnaseq": '("RNA-Seq"[MeSH] OR "RNA-seq") AND (pipeline OR workflow)',
    "wgs": '("whole genome sequencing") AND (variant calling)',
    "wes": '("whole exome sequencing") AND (variant)',
    "de": '("differential expression") AND (RNA-seq) AND (edgeR OR DESeq2)',
    "cnv": '("copy number") AND (CNVkit OR "copy number variation")',
    "metagenomics": '(metagenomics) AND (Kraken2 OR taxonomic profiling)',
    "amplicon": '("16S rRNA") AND (amplicon) AND (DADA2 OR QIIME2)',
    "scrnaseq": '("single-cell RNA") AND (Scanpy OR Seurat)',
    "atac": '("ATAC-seq") AND (peak calling)',
    "chipseq": '("ChIP-seq") AND (peak calling OR MACS)',
    "smrna": '(microRNA) AND (small RNA sequencing)',
    "somatic": '(somatic) AND (mutation) AND (tumor)',
    "methylation": '(bisulfite) AND (methylation) AND (WGBS)',
    "longread": '(nanopore OR "long-read") AND (sequencing) AND (variant)',
    "spatial": '("spatial transcriptomics")',
    "proteomics": '(proteomics) AND ("mass spectrometry") AND (DIA)',
    "tcr": '(T-cell receptor) AND (repertoire) AND (sequencing)',
    "qc": '("quality control") AND (sequencing) AND (FastQC OR MultiQC)',
}


class LiteratureAgent(BaseAgent):
    name = "literature_agent"
    system_prompt = (
        "You summarize published methods for a bioinformatics assay. Cite only the "
        "PMIDs provided. Do not add references that were not retrieved."
    )

    async def get_references(
        self,
        assay: str,
        limit: int = 5,
        query: Optional[str] = None,
    ) -> dict:
        result = AgentResponse(agent=self.name, status="ok", summary="")
        term = query or QUERY_TEMPLATES.get(assay)
        if not term:
            result.status = "degraded"
            result.summary = f"No literature query defined for assay '{assay}'."
            result.data = {"assay": assay, "references": [], "query": None}
            return result.as_dict()

        try:
            ids = await self._esearch(term, limit)
            refs = await self._esummary(ids) if ids else []
        except Exception as exc:  # noqa: BLE001 - network must not 500 the agent
            logger.warning("PubMed lookup failed: %s", exc)
            result.status = "degraded"
            result.degraded = True
            result.summary = "PubMed lookup failed; no references were returned."
            result.warnings.append(
                f"Network/parse error: {exc}. No citations are given rather than unverified ones."
            )
            result.data = {"assay": assay, "query": term, "references": [], "error": str(exc)}
            return result.as_dict()

        result.data = {
            "assay": assay,
            "query": term,
            "references": refs,
            "count": len(refs),
            "source": "NCBI PubMed E-utilities",
        }
        result.evidence = [f"pmid:{r['pmid']}" for r in refs]
        result.summary = (
            f"Retrieved {len(refs)} PubMed reference(s)." if refs else "PubMed returned no matches."
        )
        if not refs:
            result.warnings.append("Empty result set — treat as 'not searched successfully', not as 'no literature'.")
        return result.as_dict()

    async def _esearch(self, term: str, limit: int) -> list[str]:
        settings = get_settings()
        params = {"db": "pubmed", "term": term, "retmode": "json", "retmax": str(limit), "sort": "relevance"}
        if getattr(settings, "ncbi_api_key", None):
            params["api_key"] = settings.ncbi_api_key  # type: ignore[attr-defined]
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.get(f"{EUTILS}/esearch.fcgi", params=params)
            resp.raise_for_status()
            return resp.json().get("esearchresult", {}).get("idlist", []) or []

    async def _esummary(self, pmids: list[str]) -> list[dict]:
        params = {"db": "pubmed", "id": ",".join(pmids), "retmode": "xml"}
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.get(f"{EUTILS}/esummary.fcgi", params=params)
            resp.raise_for_status()
            root = ElementTree.fromstring(resp.text)

        refs = []
        for docsum in root.findall(".//DocSum"):
            pmid = (docsum.findtext("Id") or "").strip()
            title = ""
            journal = ""
            pubdate = ""
            for item in docsum.findall("Item"):
                name = item.get("Name")
                if name == "Title":
                    title = (item.text or "").strip()
                elif name == "FullJournalName" or (name == "Source" and not journal):
                    journal = (item.text or "").strip()
                elif name == "PubDate":
                    pubdate = (item.text or "").strip()
            if pmid:
                refs.append(
                    {
                        "pmid": pmid,
                        "title": title or "(title unavailable)",
                        "journal": journal,
                        "pubdate": pubdate,
                        "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                    }
                )
        return refs


literature_agent = LiteratureAgent()
