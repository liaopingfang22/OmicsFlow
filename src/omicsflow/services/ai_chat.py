"""Conversational analysis assistant.

Session state is kept in-process; swap ``_sessions`` for Redis when running
more than one API worker. The service is intentionally honest about failure:
when no LLM key is configured it answers with the deterministic rule-based
intent radar rather than pretending to reason.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from omicsflow.config import get_settings

logger = logging.getLogger("omicsflow.ai_chat")

MAX_TURNS = 20
_SESSION_TTL_SECONDS = 6 * 60 * 60


@dataclass
class _Session:
    messages: list[dict] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)


class AIChatService:
    def __init__(self) -> None:
        self._sessions: dict[str, _Session] = {}

    # ------------------------------------------------------------------ utils
    def _session(self, session_id: str) -> _Session:
        self._expire()
        sess = self._sessions.get(session_id)
        if sess is None:
            sess = _Session()
            self._sessions[session_id] = sess
        return sess

    def _expire(self) -> None:
        cutoff = time.time() - _SESSION_TTL_SECONDS
        for sid in [k for k, v in self._sessions.items() if v.updated_at < cutoff]:
            self._sessions.pop(sid, None)

    def _provider(self) -> tuple[Optional[str], Optional[str], str]:
        s = get_settings()
        if s.anthropic_api_key:
            return "anthropic", s.anthropic_api_key, s.ai_model
        if s.openai_api_key:
            return "openai", s.openai_api_key, s.ai_model
        return None, None, s.ai_model

    # ------------------------------------------------------------------- chat
    async def chat(self, session_id: str, message: str) -> dict:
        sess = self._session(session_id)
        intent = _rule_intent(message)
        provider, key, model = self._provider()

        if not provider:
            answer = _offline_answer(message, intent)
            cited_skills = _suggest_skills(intent["category"])
            sess.messages.append({"role": "user", "content": message})
            sess.messages.append({"role": "assistant", "content": answer})
            sess.messages = sess.messages[-MAX_TURNS * 2 :]
            sess.updated_at = time.time()
            return {
                "session_id": session_id,
                "mode": "offline_rules",
                "answer": answer,
                "intent": intent,
                "skills": cited_skills,
                "turns": len(sess.messages) // 2,
            }

        context_block = _skill_context(intent["category"])
        system = (
            "You are OmicsFlow's bioinformatics analysis assistant for a small sequencing team. "
            "Answer concisely in the user's language. Ground tool and version claims in the "
            "provided skill excerpts; if an excerpt does not cover the question, say so instead "
            "of inventing parameters. Never claim a pipeline was executed."
        )
        user_content = f"{message}\n\n--- Internal skill excerpts ---\n{context_block}"

        try:
            answer = await self._call_llm(provider, key, model, system, sess.messages, user_content)
        except Exception as exc:  # noqa: BLE001 - degrade, never 500 the route
            logger.warning("LLM call failed (%s); falling back to rules", exc)
            answer = _offline_answer(message, intent)
            mode = "offline_fallback"
        else:
            mode = f"llm:{provider}"

        sess.messages.append({"role": "user", "content": message})
        sess.messages.append({"role": "assistant", "content": answer})
        sess.messages = sess.messages[-MAX_TURNS * 2 :]
        sess.updated_at = time.time()

        return {
            "session_id": session_id,
            "mode": mode,
            "answer": answer,
            "intent": intent,
            "skills": _suggest_skills(intent["category"]),
            "turns": len(sess.messages) // 2,
        }

    async def _call_llm(
        self,
        provider: str,
        key: str,
        model: str,
        system: str,
        history: list[dict],
        user_content: str,
    ) -> str:
        settings = get_settings()
        timeout = settings.ai_timeout

        if provider == "anthropic":
            url = "https://api.anthropic.com/v1/messages"
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
            payload = {
                "model": model,
                "max_tokens": settings.ai_max_tokens,
                "system": system,
                "messages": history + [{"role": "user", "content": user_content}],
            }
        else:
            url = "https://api.openai.com/v1/chat/completions"
            headers = {"Authorization": f"Bearer {key}"}
            payload = {
                "model": model,
                "max_tokens": settings.ai_max_tokens,
                "messages": [{"role": "system", "content": system}]
                + history
                + [{"role": "user", "content": user_content}],
            }

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        if provider == "anthropic":
            return data["content"][0]["text"]
        return data["choices"][0]["message"]["content"]


# ---------------------------------------------------------------- rule engine
_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("cnv", ("cnv", "copy number", "copy-number", "拷贝数")),
    ("de", ("differential", "dea", "de analysis", "edger", "deseq2", "差异表达")),
    ("qc", ("quality", "qc", "fastqc", "质控")),
    ("rnaseq", ("rna-seq", "rnaseq", "rna_seq", "transcriptome", "star", "salmon", "转录组")),
    ("wgs", ("wgs", "whole genome", "variant calling", "snp", "indel", "haplotypecaller")),
    ("metagenomics", ("metagenomics", "kraken", "bracken", "microbiome", "pathogen", "宏基因组")),
    ("single_cell", ("single cell", "single-cell", "scrna", "scanpy", "seurat", "单细胞")),
    ("amplicon", ("16s", "its", "amplicon", "dada2", "phyloseq", "扩增子", "微生物组")),
    ("tcr", ("tcr", "bcr", "repertoire", "mixcr", "免疫组库")),
    ("atac", ("atac", "chromatin", "accessibility", "染色质")),
    ("spatial", ("spatial", "visium", "stereo", "空间")),
    ("chipseq", ("chipseq", "chip-seq", "histone", "组蛋白")),
    ("smrna", ("small rna", "mirna", "mirge", "mirdeep")),
    ("somatic", ("somatic", "mutect", "tumor", "体细胞", "肿瘤")),
    ("methylation", ("methylation", "bisulfite", "wgbs", "bismark", "甲基化")),
    ("longread", ("long read", "longread", "nanopore", "pacbio", "长读长")),
    ("wes", ("wes", "exome", "exome capture", "外显子")),
    ("proteomics", ("proteomics", "mass spec", "mass-spec", "质谱", "蛋白质组")),
]


def _rule_intent(message: str) -> dict:
    text = message.lower()
    for category, kws in _KEYWORDS:
        hits = [k for k in kws if k in text]
        if hits:
            return {
                "category": category,
                "confidence": 0.9 if len(hits) > 1 else 0.75,
                "matched": hits,
            }
    return {"category": "unknown", "confidence": 0.2, "matched": []}


_PIPELINE_LABEL = {
    "rnaseq": "RNA-seq (STAR + Salmon)",
    "wgs": "WGS variant calling (BWA-MEM2 + GATK)",
    "de": "differential expression (edgeR/DESeq2)",
    "cnv": "CNV (CNVkit)",
    "metagenomics": "metagenomics (Kraken2 + Bracken)",
    "single_cell": "scRNA-seq (Scanpy)",
    "amplicon": "16S/ITS amplicon (DADA2 + Phyloseq)",
    "tcr": "TCR/BCR repertoire (MiXCR)",
    "atac": "ATAC-seq (Bowtie2 + MACS3)",
    "spatial": "spatial transcriptomics (Squidpy)",
    "chipseq": "ChIP-seq (Bowtie2 + MACS3 + HOMER)",
    "smrna": "small RNA (miRDeep2/miRge3)",
    "somatic": "somatic variants (Mutect2)",
    "methylation": "methylation (Bismark + methylKit)",
    "longread": "long-read (Minimap2 + Sniffles + Clair3)",
    "wes": "WES (BWA + GATK + panel QC)",
    "proteomics": "proteomics (MaxQuant / DIA-NN)",
    "qc": "QC (FastQC + MultiQC)",
}


def _offline_answer(message: str, intent: dict) -> str:
    cat = intent["category"]
    if cat == "unknown":
        return (
            "没有识别到具体的组学类型。请补充数据类型（如 RNA-seq、WGS、16S、scRNA-seq）、"
            "物种、样本数与单双端信息，我再给出管线与参数建议。\n"
            "（当前未配置 LLM API Key，回答来自内置规则引擎。）"
        )
    label = _PIPELINE_LABEL.get(cat, cat)
    return (
        f"识别为 **{label}**（置信度 {intent['confidence']:.2f}）。\n"
        f"- 建议管线：`{cat}`\n"
        f"- 需求参数：`species`、`input`（FASTQ 目录）、`sample_sheet`\n"
        f"- 可参考的技能文档已在 `skills/` 中按需检索\n"
        "（当前未配置 LLM API Key，回答来自内置规则引擎。）"
    )


# Natural-language expansion for retrieval: the internal category name alone is a
# poor query ("single_cell" vs the corpus's "single-cell RNA-seq clustering").
_SKILL_QUERY = {
    "cnv": "copy number variation CNVkit segmentation",
    "de": "differential expression DESeq2 edgeR limma",
    "qc": "fastqc multiqc read quality control",
    "rnaseq": "rna-seq quantification STAR Salmon",
    "wgs": "whole genome sequencing variant calling GATK",
    "metagenomics": "metagenomics Kraken2 taxonomic profiling",
    "single_cell": "single-cell RNA-seq clustering cell type annotation",
    "amplicon": "16S amplicon DADA2 microbiome",
    "tcr": "T cell receptor repertoire MiXCR clonotype",
    "atac": "ATAC-seq peak calling chromatin accessibility",
    "spatial": "spatial transcriptomics Visium deconvolution",
    "chipseq": "ChIP-seq peak calling MACS3 motif",
    "smrna": "small RNA microRNA quantification",
    "somatic": "somatic variant calling Mutect2 tumour",
    "methylation": "DNA methylation bisulfite calling DMR",
    "longread": "long read nanopore assembly variant calling",
    "wes": "whole exome sequencing coverage variant",
    "proteomics": "proteomics mass spectrometry DIA quantification",
}


def _suggest_skills(category: str) -> list[str]:
    try:
        from omicsflow.services.skills_index import skills_index

        query = _SKILL_QUERY.get(category, category.replace("_", " "))
        return [hit["name"] for hit in skills_index.search(query, limit=3)]
    except Exception:  # noqa: BLE001
        return []


def _skill_context(category: str) -> str:
    try:
        from omicsflow.services.skills_index import skills_index

        query = _SKILL_QUERY.get(category, category.replace("_", " "))
        hits = skills_index.search(query, limit=3)
    except Exception:  # noqa: BLE001
        return "(skill index unavailable)"
    if not hits:
        return "(no matching skill)"
    blocks = []
    for hit in hits:
        body = skills_index.read(hit["name"]) or ""
        blocks.append(f"### {hit['name']}\n{body[:1500]}")
    return "\n\n".join(blocks)


_ai_chat_service_singleton = None


def get_ai_chat_service():
    """Lazily construct the service.

    Module-level instantiation ran at import time, which could touch the
    filesystem or read settings the caller had not configured yet.
    """
    global _ai_chat_service_singleton
    if _ai_chat_service_singleton is None:
        _ai_chat_service_singleton = AIChatService()
    return _ai_chat_service_singleton


def __getattr__(name: str):
    if name == 'ai_chat_service':
        return get_ai_chat_service()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

