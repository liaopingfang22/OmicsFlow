"""Skill index: retrieve the ``skills/*.md`` corpus on demand.

This replaces ``skills_loader.SkillLoader``, which could only list names from
``registry.yaml`` and load a body by *exact* filename. That made the 441-document
knowledge base effectively unsearchable from the API, so the assistant could not
ground an answer in it.

Design (mirrors the progressive-disclosure pattern used by agent runtimes):

    index()   -> cheap metadata only (name, category, description, tokens)
    search(q) -> BM25-ranked hits with a short snippet
    read(nm)  -> full body, only when something actually needs it

The index is built once per process and invalidated when a file's mtime/size
changes, so editing a skill does not require a restart.
"""
from __future__ import annotations

import math
import re
import threading
from collections import Counter
from pathlib import Path
from typing import Iterable, Optional

FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9\-_.+]{1,}")
STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "for", "on", "with", "is",
    "are", "be", "as", "by", "at", "from", "that", "this", "it", "can", "use",
    "used", "using", "when", "which", "your", "you", "we", "will", "if", "not",
}


def _parse_front_matter(text: str) -> tuple[dict, str]:
    """Parse the ``---`` YAML-ish header without requiring PyYAML.

    bioSkills headers are flat ``key: value`` pairs, so a tiny parser is enough
    and keeps this module dependency-free.
    """
    match = FRONT_MATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict[str, str] = {}
    key = None
    for line in match.group(1).splitlines():
        if not line.strip():
            continue
        if re.match(r"^[A-Za-z_][\w-]*\s*:", line):
            key, _, value = line.partition(":")
            key = key.strip()
            meta[key] = value.strip().strip("\"'")
        elif key and line.startswith((" ", "\t")):
            meta[key] += " " + line.strip()
    return meta, text[match.end():]


def _tokenize(text: str) -> list[str]:
    """Tokenise and also emit underscore/hyphen-split parts.

    Without splitting, a query like ``single_cell`` (the internal category name)
    never matched ``single-cell`` documents, so skill suggestions came back
    empty for a whole assay family.
    """
    raw = TOKEN_RE.findall(text.lower())
    tokens: list[str] = []
    for token in raw:
        if token in STOPWORDS or len(token) <= 1:
            continue
        tokens.append(token)
        if "_" in token or "-" in token:
            for part in re.split(r"[_\-]", token):
                if part and part not in STOPWORDS and len(part) > 1:
                    tokens.append(part)
    return tokens


class _Doc:
    __slots__ = ("name", "category", "subcategory", "description", "path", "mtime", "size", "tf", "length")

    def __init__(self, name, category, subcategory, description, path, mtime, size, tf, length):
        self.name = name
        self.category = category
        self.subcategory = subcategory
        self.description = description
        self.path = path
        self.mtime = mtime
        self.size = size
        self.tf = tf
        self.length = length


class SkillsIndex:
    """In-process BM25 index over the markdown skill corpus."""

    K1 = 1.4
    B = 0.72

    def __init__(self, skills_dir: Optional[Path] = None) -> None:
        self._explicit_dir = skills_dir
        self._docs: dict[str, _Doc] = {}
        self._lock = threading.Lock()
        self._built_at: float = 0.0
        self._df: Counter = Counter()
        self._avg_len: float = 0.0

    # ------------------------------------------------------------------ build
    @property
    def skills_dir(self) -> Path:
        if self._explicit_dir is not None:
            return self._explicit_dir
        from omicsflow.services.paths import storage_layout

        return storage_layout.skills_dir

    def _signature(self) -> tuple:
        directory = self.skills_dir
        if not directory.exists():
            return ()
        return tuple(
            sorted((p.name, p.stat().st_mtime, p.stat().st_size) for p in directory.glob("*.md"))
        )

    def ensure_fresh(self) -> None:
        signature = self._signature()
        if signature == getattr(self, "_sig", None):
            return
        with self._lock:
            if signature == getattr(self, "_sig", None):
                return
            self._rebuild()
            self._sig = signature

    def _rebuild(self) -> None:
        directory = self.skills_dir
        docs: dict[str, _Doc] = {}
        df: Counter = Counter()
        total_len = 0

        if not directory.exists():
            self._docs, self._df, self._avg_len = {}, Counter(), 0.0
            return

        for path in sorted(directory.glob("*.md")):
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = _parse_front_matter(raw)
            name = meta.get("name") or path.stem
            description = meta.get("description", "")

            # Weight the curated description and the name above body prose: the
            # body is an implementation walkthrough and would otherwise dominate
            # ranking with tool names repeated hundreds of times.
            weighted = " ".join(
                [
                    name.replace("-", " "),
                    description,
                    meta.get("category", "").replace("-", " "),
                    (meta.get("subcategory") or "").replace("-", " "),
                ]
            ) * 3 + " " + body[:6000]

            tokens = _tokenize(weighted)
            tf = Counter(tokens)
            docs[name] = _Doc(
                name=name,
                category=meta.get("category", ""),
                subcategory=meta.get("subcategory", ""),
                description=description,
                path=str(path),
                mtime=path.stat().st_mtime,
                size=path.stat().st_size,
                tf=tf,
                length=len(tokens),
            )
            for term in tf:
                df[term] += 1
            total_len += len(tokens)

        self._docs = docs
        self._df = df
        self._avg_len = (total_len / len(docs)) if docs else 0.0
        self._built_at = __import__("time").time()

    # ----------------------------------------------------------------- search
    def search(
        self,
        query: str,
        limit: int = 10,
        category: Optional[str] = None,
    ) -> list[dict]:
        self.ensure_fresh()
        terms = _tokenize(query or "")
        if not terms:
            return []

        n_docs = len(self._docs) or 1
        results: list[tuple[float, _Doc, list[str]]] = []

        for doc in self._docs.values():
            if category and doc.category != category:
                continue
            score = 0.0
            matched: list[str] = []
            for term in set(terms):
                freq = doc.tf.get(term, 0)
                if not freq:
                    continue
                matched.append(term)
                idf = math.log(1 + (n_docs - self._df[term] + 0.5) / (self._df[term] + 0.5))
                denom = freq + self.K1 * (
                    1 - self.B + self.B * (doc.length / (self._avg_len or 1))
                )
                score += idf * (freq * (self.K1 + 1)) / denom

            if doc.name.replace("-", " ") == " ".join(terms):
                score += 6.0  # exact name hit
            elif any(t in doc.name.lower() for t in terms):
                score += 1.2  # name-substring bonus

            if score > 0:
                results.append((score, doc, matched))

        results.sort(key=lambda r: (-r[0], r[1].name))
        return [
            {
                "name": doc.name,
                "category": doc.category,
                "subcategory": doc.subcategory,
                "description": doc.description[:300],
                "score": round(score, 4),
                "matched_terms": matched,
            }
            for score, doc, matched in results[:limit]
        ]

    def read(self, name: str) -> Optional[str]:
        self.ensure_fresh()
        doc = self._docs.get(name)
        if doc is None:
            # fall back to filename stem so callers can pass either form
            doc = self._docs.get(Path(name).stem)
        if doc is None:
            return None
        try:
            return Path(doc.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    # ------------------------------------------------------------- inspection
    def metadata(self, name: str) -> Optional[dict]:
        self.ensure_fresh()
        doc = self._docs.get(name) or self._docs.get(Path(name).stem)
        if doc is None:
            return None
        return {
            "name": doc.name,
            "category": doc.category,
            "subcategory": doc.subcategory,
            "description": doc.description,
            "size_bytes": doc.size,
            "tokens": doc.length,
        }

    def categories(self) -> list[dict]:
        self.ensure_fresh()
        counts: Counter = Counter(d.category for d in self._docs.values() if d.category)
        return [
            {"category": cat, "count": n}
            for cat, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

    def stats(self) -> dict:
        self.ensure_fresh()
        return {
            "skills_indexed": len(self._docs),
            "unique_terms": len(self._df),
            "avg_tokens": round(self._avg_len, 1),
            "skills_dir": str(self.skills_dir),
            "built_at": self._built_at,
        }

    def names(self, category: Optional[str] = None) -> Iterable[str]:
        self.ensure_fresh()
        for doc in self._docs.values():
            if category is None or doc.category == category:
                yield doc.name


skills_index = SkillsIndex()
