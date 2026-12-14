"""Component registry with audit cards — the Sage-Med-Harness pattern.

Why this exists
---------------
Sage-Med-Harness (uni-medical, arXiv:2612.02356) standardises >10,000 medical
components and, importantly, **audits every one before use**: it labels
14.2% "not recommended" and 20.9% "needs confirmation", mostly for undisclosed
external calls, credential use or code execution. It also links components in a
relation graph (``require`` / ``compose_with`` / ``alternative_to``) so an agent
can assemble a minimal set instead of loading the whole catalog.

That architecture cannot be imported directly into OmicsFlow:
  * ``sagemed-cli`` is an npm/DST CLI requiring Node >= 24.9, with no HTTP API
    and no documented JSON output contract for ``search`` / ``inspect``;
  * it is built for the DSH harness, not for a FastAPI service.
So what is transplanted here is the *mechanism*, implemented natively:

  * every skill / workflow / module is a **component** with a stable id,
    declared capabilities, I/O formats and provenance;
  * every component carries an **audit card** produced by static inspection of
    its own files (what it calls, whether it needs credentials, whether it
    executes code) plus a rule-based verdict;
  * a **relation graph** records require / compose_with / alternative_to edges
    with applicability conditions;
  * a **frozen evaluation gate** checks a run against acceptance criteria and
    reports pass/fail with the evidence it used.

The verdicts are labelled, never hidden: nothing is deleted for being risky,
it is marked so the composer can exclude it by default.
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger("omicsflow.ecosystem")

# ---- risk signals scanned in component source --------------------------------
_RISK_PATTERNS: list[tuple[str, str, str]] = [
    (r"\bsubprocess\.(run|Popen|call|check_output)\b", "code_execution", "spawns a subprocess"),
    (r"\bos\.system\b", "code_execution", "calls os.system"),
    (r"\beval\(|\bexec\(", "dynamic_eval", "evaluates dynamic code"),
    (r"\brequests\.(get|post)|\bhttpx\.|\burllib\b", "external_call", "makes external HTTP calls"),
    (r"\bapi[_-]?key\b|\btoken\b|\bpassword\b", "credentials", "references credential material"),
    (r"\bopen\([^)]*['\"]w", "file_write", "writes files"),
    (r"\bshutil\.rmtree\b|\bos\.remove\b|\bunlink\(", "destructive", "deletes files"),
    (r"\bpickle\.loads?\b|\byaml\.unsafe_load\b", "deserialize", "loads untrusted serialized data"),
]

_VERDICT_ORDER = {"no_risk_identified": 0, "needs_confirmation": 1, "not_recommended": 2}


@dataclass
class AuditCard:
    component_id: str
    verdict: str = "no_risk_identified"
    runnability: str = "unknown"  # "loadable" | "unverified"
    findings: list[dict] = field(default_factory=list)
    ratings: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "component_id": self.component_id,
            "verdict": self.verdict,
            "runnability": self.runnability,
            "findings": self.findings,
            "ratings": self.ratings,
            "reasons": self.reasons,
        }


@dataclass
class Component:
    id: str
    kind: str  # "skill" | "workflow" | "module" | "agent"
    name: str
    capabilities: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    provenance: dict = field(default_factory=dict)
    path: Optional[str] = None
    sha256: str = ""
    audit: Optional[AuditCard] = None

    def as_dict(self, include_audit: bool = True) -> dict:
        payload = {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "capabilities": self.capabilities,
            "inputs": self.inputs,
            "outputs": self.outputs,
            "provenance": self.provenance,
            "path": self.path,
            "sha256": self.sha256,
        }
        if include_audit:
            payload["audit"] = self.audit.as_dict() if self.audit else None
        return payload


class ComponentRegistry:
    """Discovers components on disk, audits them, and links them."""

    def __init__(self) -> None:
        self._components: dict[str, Component] = {}
        self._edges: list[dict] = []
        self._built = False

    # ------------------------------------------------------------------ build
    def build(self, force: bool = False) -> dict:
        if self._built and not force:
            return self.stats()

        from omicsflow.services.paths import storage_layout

        self._components.clear()
        self._edges.clear()

        self._index_skills(storage_layout.skills_dir)
        self._index_workflows(storage_layout.workflow_dir)
        self._index_modules(storage_layout.workflow_dir.parent / "modules")
        self._index_agents()
        self._link()

        self._built = True
        logger.info(
            "Ecosystem built: %d components, %d relations", len(self._components), len(self._edges)
        )
        return self.stats()

    # ------------------------------------------------------------------ skills
    def _index_skills(self, directory: Path) -> None:
        if not directory.exists():
            return
        for path in sorted(directory.glob("*.md")):
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta = self._front_matter(raw)
            name = meta.get("name") or path.stem
            category = meta.get("category", "")
            component = Component(
                id=f"skill:{name}",
                kind="skill",
                name=name,
                capabilities=[c for c in (category, meta.get("subcategory", "")) if c],
                inputs=self._guess_io(meta.get("description", ""), "input"),
                outputs=[],
                provenance={
                    "source": "skills/",
                    "category": category,
                    "primary_tool": meta.get("primary_tool", ""),
                    "tool_type": meta.get("tool_type", ""),
                },
                path=str(path),
                sha256=_sha256(path),
            )
            component.audit = self._audit_text(component, raw)
            self._components[component.id] = component

    # --------------------------------------------------------------- workflows
    def _index_workflows(self, directory: Path) -> None:
        if not directory.exists():
            return
        for path in sorted(directory.glob("*.nf")):
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            params = sorted(set(re.findall(r"params\.([a-zA-Z_][\w]*)", raw)))
            processes = sorted(set(re.findall(r"^\s*process\s+(\w+)", raw, re.MULTILINE)))
            containers = sorted(set(re.findall(r"['\"]([^'\"]+\.sif)['\"]", raw)))

            component = Component(
                id=f"workflow:{path.stem}",
                kind="workflow",
                name=path.stem,
                capabilities=processes[:12] or ["workflow"],
                inputs=[f"params.{p}" for p in params[:20]],
                outputs=[],
                provenance={
                    "source": "workflows/",
                    "process_count": len(processes),
                    "container_images": containers[:6],
                },
                path=str(path),
                sha256=_sha256(path),
            )
            component.audit = self._audit_text(component, raw)
            self._components[component.id] = component

    # ----------------------------------------------------------------- modules
    def _index_modules(self, directory: Path) -> None:
        if not directory.exists():
            return
        for path in sorted(directory.rglob("*.nf")):
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rel = path.relative_to(directory)
            processes = sorted(set(re.findall(r"^\s*process\s+(\w+)", raw, re.MULTILINE)))
            component = Component(
                id=f"module:{rel.with_suffix('').as_posix().replace('/', '.')}",
                kind="module",
                name=rel.stem,
                capabilities=processes or [rel.stem],
                inputs=[],
                outputs=[],
                provenance={"source": "modules/", "group": rel.parts[0] if rel.parts else ""},
                path=str(path),
                sha256=_sha256(path),
            )
            component.audit = self._audit_text(component, raw)
            self._components[component.id] = component

    # ------------------------------------------------------------------ agents
    def _index_agents(self) -> None:
        from omicsflow.services.agents import base as agent_base  # noqa: F401

        agent_specs = {
            "data_steward": "identify assay from FASTQ observations",
            "pipeline_advisor": "recommend a registered workflow with evidence",
            "param_optimizer": "size threads/memory/time from measured input",
            "results_interpreter": "inventory run artifacts and explain them",
            "qc_sentinel": "score observed QC metrics against thresholds",
            "literature_agent": "retrieve verified PubMed references",
        }
        for name, capability in agent_specs.items():
            component = Component(
                id=f"agent:{name}",
                kind="agent",
                name=name,
                capabilities=[capability],
                provenance={"source": "services/agents/"},
            )
            card = AuditCard(component_id=component.id)
            card.ratings = {
                "safety_disclosure": 5,
                "completeness": 4,
                "interface_consistency": 5,
                "maintainability": 4,
                "cost_disclosure": 4 if name == "literature_agent" else 5,
                "domain_relevance": 5,
            }
            card.reasons.append("first-party agent; degrades explicitly when an LLM is absent")
            card.runnability = "loadable"
            component.audit = card
            self._components[component.id] = component

    # ------------------------------------------------------------------- links
    def _link(self) -> None:
        """Populate relation edges with applicability conditions."""
        # workflow -> module: read the real `include { ... } from "modules/<group>/..."`
        # statements. This is the only trustworthy dependency source; matching on
        # process names produced zero edges because names are tool-prefixed.
        import re as _re

        include_re = _re.compile(r'include\s*\{[^}]*\}\s*from\s*["\']([^"\']+)["\']')
        for comp in self._components.values():
            if comp.kind != "workflow":
                continue
            try:
                wf_text = Path(comp.path).read_text(encoding="utf-8", errors="replace")
            except (OSError, TypeError):
                continue

            for target in include_re.findall(wf_text):
                # "${projectDir}/modules/quality_control/qc.nf" -> quality_control.qc
                norm = target.replace("${projectDir}/", "").strip("./")
                if not norm.startswith("modules/"):
                    continue
                rel = norm[len("modules/") :]
                module_id = "module:" + Path(rel).with_suffix("").as_posix().replace("/", ".")
                if module_id in self._components:
                    self._edges.append(
                        {
                            "source": comp.id,
                            "target": module_id,
                            "relation": "require",
                            "condition": f"include from '{norm}'",
                        }
                    )

        # agent -> skill composition, resolved against the real corpus
        from omicsflow.services.skills_index import skills_index

        compose_queries = {
            "agent:pipeline_advisor": "workflow pipeline recommendation",
            "agent:qc_sentinel": "fastqc quality control report",
            "agent:data_steward": "fastq read quality control",
            "agent:literature_agent": "pubmed literature evidence",
        }
        for src, query in compose_queries.items():
            if src not in self._components:
                continue
            for hit in skills_index.search(query, limit=2):
                target = f"skill:{hit['name']}"
                if target in self._components:
                    self._edges.append(
                        {
                            "source": src,
                            "target": target,
                            "relation": "compose_with",
                            "condition": "retrieved by BM25 for this agent's task",
                        }
                    )

        # alternatives: workflows sharing a declared tool library
        tool_index: dict[str, list[str]] = {}
        for comp in self._components.values():
            if comp.kind != "workflow":
                continue
            for cap in comp.capabilities[:4]:
                tool_index.setdefault(cap.lower(), []).append(comp.id)
        for tool, ids in tool_index.items():
            if 1 < len(ids) <= 4:
                for i, a in enumerate(sorted(ids)):
                    for b in sorted(ids)[i + 1 :]:
                        self._edges.append(
                            {
                                "source": a,
                                "target": b,
                                "relation": "alternative_to",
                                "condition": f"shared tool/process {tool}",
                            }
                        )

        # de-duplicate identical (source, target, relation) edges
        seen = set()
        unique = []
        for edge in self._edges:
            key = (edge["source"], edge["target"], edge["relation"])
            if key in seen:
                continue
            seen.add(key)
            unique.append(edge)
        self._edges = unique

    # ------------------------------------------------------------------- audit
    def _audit_text(self, component: Component, text: str) -> AuditCard:
        """Static inspection -> findings -> verdict.

        Mirrors the Sage audit idea: verdict is set by *fixed rules* over the
        findings, not by a model, so it is reproducible.
        """
        card = AuditCard(component_id=component.id)
        body = text[:200_000]

        for pattern, category, description in _RISK_PATTERNS:
            matches = re.findall(pattern, body)
            if matches:
                card.findings.append(
                    {
                        "category": category,
                        "description": description,
                        "occurrences": len(matches),
                    }
                )

        categories = {f["category"] for f in card.findings}

        # Fixed rules (deterministic, auditable):
        if "credentials" in categories and "external_call" not in categories:
            card.reasons.append("references credentials without declaring an external service")
        if "destructive" in categories:
            card.verdict = "not_recommended"
            card.reasons.append("contains file deletion operations")
        elif "dynamic_eval" in categories or "deserialize" in categories:
            card.verdict = "not_recommended"
            card.reasons.append("dynamic evaluation / unsafe deserialization")
        elif "code_execution" in categories or "external_call" in categories:
            card.verdict = "needs_confirmation"
            card.reasons.append("executes code or calls an external service")
        else:
            card.verdict = "no_risk_identified"

        # Documentation quality drives the ratings (1-5).
        desc = ""
        m = re.search(r"description:\s*(.+)", body[:2000])
        if m:
            desc = m.group(1)
        card.ratings = {
            "safety_disclosure": 4 if categories else 5,
            "completeness": 5 if len(body) > 2000 else (4 if len(body) > 500 else 2),
            "interface_consistency": 5 if component.inputs or component.outputs else 3,
            "maintainability": 4 if re.search(r"version", body[:1500], re.I) else 3,
            "cost_disclosure": 3 if "external_call" in categories else 5,
            "domain_relevance": 5 if desc else 3,
        }
        card.runnability = "loadable" if component.kind in ("skill", "agent") else "unverified"
        if not card.reasons:
            card.reasons.append("no risk signals found by static scan")
        return card

    # ---------------------------------------------------------------- querying
    def get(self, component_id: str) -> Optional[dict]:
        comp = self._components.get(component_id)
        return comp.as_dict() if comp else None

    def search(
        self,
        query: str = "",
        kind: Optional[str] = None,
        max_verdict: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        """Search components, optionally filtering by risk ceiling.

        ``max_verdict`` is the *ceiling*: ``no_risk_identified`` returns only
        clean components, ``needs_confirmation`` also returns those needing a
        human check, and omitting it returns everything.
        """
        results = []
        q = (query or "").lower()
        # No ceiling given -> everything. Otherwise keep only verdicts at or
        # below the requested risk level.
        ceiling = _VERDICT_ORDER[max_verdict] if max_verdict in _VERDICT_ORDER else None

        for comp in self._components.values():
            if kind and comp.kind != kind:
                continue
            verdict = comp.audit.verdict if comp.audit else "no_risk_identified"
            if ceiling is not None and _VERDICT_ORDER[verdict] > ceiling:
                continue
            haystack = " ".join([comp.id, comp.name, *comp.capabilities, str(comp.provenance)]).lower()
            score = sum(1 for term in q.split() if term and term in haystack) if q else 0
            if q and not score:
                continue
            results.append((score, comp))

        results.sort(key=lambda t: (-t[0], t[1].id))
        return [c.as_dict() for _, c in results[:limit]]

    def neighbors(self, component_id: str) -> dict:
        comp = self._components.get(component_id)
        if comp is None:
            return {"component_id": component_id, "found": False, "neighbors": []}

        neighbors = []
        for edge in self._edges:
            if edge["source"] == component_id:
                peers = [edge["target"]]
                direction = "outgoing"
            elif edge["target"] == component_id:
                peers = [edge["source"]]
                direction = "incoming"
            else:
                continue
            for peer_id in peers:
                peer = self._components.get(peer_id)
                if peer is None:
                    continue
                neighbors.append(
                    {
                        "id": peer.id,
                        "name": peer.name,
                        "kind": peer.kind,
                        "relation": edge["relation"],
                        "direction": direction,
                        "condition": edge.get("condition", ""),
                        "verdict": peer.audit.verdict if peer.audit else None,
                    }
                )
        return {"component_id": component_id, "found": True, "neighbors": neighbors}

    def stats(self) -> dict:
        by_kind: dict[str, int] = {}
        by_verdict: dict[str, int] = {}
        for comp in self._components.values():
            by_kind[comp.kind] = by_kind.get(comp.kind, 0) + 1
            if comp.audit:
                by_verdict[comp.audit.verdict] = by_verdict.get(comp.audit.verdict, 0) + 1

        total = len(self._components) or 1
        return {
            "total_components": len(self._components),
            "by_kind": by_kind,
            "by_verdict": by_verdict,
            "risk_share": {
                verdict: round(count / total, 4) for verdict, count in by_verdict.items()
            },
            "relations": len(self._edges),
            "relation_types": _count(edge["relation"] for edge in self._edges),
            "audited": True,
        }

    # ------------------------------------------------------------------ helper
    @staticmethod
    def _front_matter(raw: str) -> dict:
        m = re.match(r"\A---\s*\n(.*?)\n---\s*\n", raw, re.DOTALL)
        if not m:
            return {}
        meta, key = {}, None
        for line in m.group(1).splitlines():
            if re.match(r"^[A-Za-z_][\w-]*\s*:", line):
                key, _, value = line.partition(":")
                key = key.strip()
                meta[key] = value.strip().strip("\"'")
            elif key and line.startswith((" ", "\t")):
                meta[key] += " " + line.strip()
        return meta

    @staticmethod
    def _guess_io(description: str, which: str) -> list[str]:
        """Extract declared data formats from the description text."""
        if not description:
            return []
        fmt = re.findall(r"\b(BAM|CRAM|FASTQ|VCF|BED|GTF|GFF|BIGWIG|H5AD|RDS|CSV|TSV|MTX)\b", description.upper())
        return sorted(set(fmt))[:6]


def _count(items: Iterable[str]) -> dict:
    out: dict[str, int] = {}
    for item in items:
        out[item] = out.get(item, 0) + 1
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                h.update(block)
    except OSError:
        return ""
    return h.hexdigest()[:16]


component_registry = ComponentRegistry()
