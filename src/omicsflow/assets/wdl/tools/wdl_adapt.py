#!/usr/bin/env python3
"""Offline WDL / Cromwell adaptation tool for OmicsFlow's WDL backend track.

Purpose (maps to `docs/OmicsFlow_半月优化计划.md` section 2.3, items 2/4/5,
under the two hard blockers recorded in `docs/OmicsFlow_WARP验证报告.md`):

* us.gcr.io (and every other GCR / Docker Hub direct endpoint) is unreachable
  from this site, so WARP task images cannot be pulled as referenced;
* Cromwell 92 fails on WDL 1.0 `runtime { docker: ... }` with the upstream
  `No coercion defined from ... Containers ... to String?` error, so this site
  pins Cromwell 91 (which keeps `docker:`) or rewrites the attribute to
  `container:` when a Cromwell 92 run is forced.

What this tool does — deterministically, offline, and never silently:

* `inventory`      list every `docker:`/`container:` image reference in a WDL
                   text (no rewriting) so the per-image sourcing work in 2.3(5)
                   starts from the real references instead of a hand-copied list;
* `map-images`     rewrite image references using an explicit mapping file.
                   Only exact overrides and *enabled* prefix rules are applied;
                   anything else is left byte-for-byte unchanged and reported as
                   `unmapped`. A disabled rule that matches is reported as
                   `disabled_match` and does not rewrite;
* `runtime-attr`   convert the runtime attribute key between `docker:` and
                   `container:` (line-scoped, values untouched) for the
                   documented Cromwell 92 workaround;
* `localize-inputs` rewrite `gs://...` values in a Cromwell inputs JSON into
                   local paths using an explicit prefix map. Unmapped `gs://`
                   values are preserved and reported (`unresolved`) — never
                   dropped or pointed at a guessed path.

Honesty boundary: this is a text/JSON layer only. It does not validate WDL
syntax (use womtool), does not pull or check images, and does not prove that a
rewritten pipeline runs. A rewritten WDL is "candidate" until `womtool validate`
plus a real pull/run succeeds on a machine that has the artifacts.

Self-contained on purpose: stdlib only, no omicsflow imports, so it can be
promoted or vendored without coupling.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# A runtime-attribute line that carries a quoted image reference. Line-scoped
# by construction: struct literals could theoretically carry a same-named key,
# which would be counted in the inventory; no pipeline WDL reviewed so far uses
# that form, and inventory/map steps never invent content either way.
_ATTR_RE = re.compile(
    r"""(?mx)
    ^(?P<indent>\s*)
    (?P<attr>docker|container)\s*:\s*
    (?P<q>["'])(?P<image>[^"']+)(?P=q)
    """
)

GS_PREFIX = "gs://"


@dataclass
class ImageRef:
    attr: str
    image: str
    line: int  # 1-based

    def as_dict(self) -> Dict[str, Any]:
        return {"attr": self.attr, "image": self.image, "line": self.line}


def inventory(wdl_text: str) -> List[ImageRef]:
    """Return every quoted docker/container image reference, in file order."""
    refs: List[ImageRef] = []
    for i, line in enumerate(wdl_text.splitlines(), start=1):
        m = _ATTR_RE.match(line)
        if m:
            refs.append(ImageRef(attr=m.group("attr"), image=m.group("image"), line=i))
    return refs


def _longest_enabled_prefix(image: str, rules: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    best: Optional[Dict[str, Any]] = None
    for rule in rules or []:
        frm = rule.get("from", "")
        if frm and image.startswith(frm):
            if best is None or len(frm) > len(best["from"]):
                best = rule
    return best


def map_images(
    wdl_text: str,
    mapping: Dict[str, Any],
) -> Tuple[str, Dict[str, Any]]:
    """Rewrite image refs per `mapping`; never rewrite anything unmapped.

    Mapping schema::

        {
          "image_overrides": { "<exact image>": {"target": "<new>", "status": "..."} },
          "prefix_rules": [
            {"from": "us.gcr.io/", "to": "mirror/...", "enabled": true, "status": "..."}
          ]
        }

    Exact overrides win over prefix rules; prefix rules resolve by longest
    `from` prefix, and only when `enabled` is true.
    """
    overrides: Dict[str, Dict[str, Any]] = mapping.get("image_overrides") or {}
    rules: List[Dict[str, Any]] = mapping.get("prefix_rules") or []

    rewritten: List[Dict[str, Any]] = []
    unmapped: List[Dict[str, Any]] = []
    disabled_matches: List[Dict[str, Any]] = []

    def _rewrite_line(line: str, lineno: int) -> str:
        m = _ATTR_RE.match(line)
        if not m:
            return line
        image = m.group("image")
        ov = overrides.get(image)
        if ov and ov.get("target"):
            target = ov["target"]
            rewritten.append({"from": image, "to": target, "line": lineno, "via": "override"})
            return line[: m.start("image")] + target + line[m.end("image") :]
        rule = _longest_enabled_prefix(image, rules)
        if rule is not None:
            if rule.get("enabled") is True and rule.get("to"):
                target = rule["to"] + image[len(rule["from"]):]
                rewritten.append(
                    {"from": image, "to": target, "line": lineno, "via": "prefix"}
                )
                return line[: m.start("image")] + target + line[m.end("image") :]
            disabled_matches.append({"image": image, "rule_from": rule["from"], "line": lineno})
        unmapped.append({"image": image, "line": lineno})
        return line

    new_lines = [
        _rewrite_line(line, lineno)
        for lineno, line in enumerate(wdl_text.splitlines(), start=1)
    ]
    report = {
        "rewritten": rewritten,
        "unmapped": unmapped,
        "disabled_matches": disabled_matches,
        "total_refs": len(rewritten) + len(unmapped) + len(disabled_matches),
    }
    return "\n".join(new_lines) + ("\n" if wdl_text.endswith("\n") else ""), report


def runtime_attr(wdl_text: str, to: str) -> Tuple[str, Dict[str, Any]]:
    """Rename the runtime image attribute key to `docker` or `container`.

    Values and quoting are preserved. This is the documented Cromwell 92
    workaround (`docker:` -> `container:`) and the reverse when pinning to
    Cromwell 91 semantics.
    """
    if to not in ("docker", "container"):
        raise ValueError("target attribute must be 'docker' or 'container'")

    changed = 0

    def _swap(line: str) -> str:
        nonlocal changed
        m = _ATTR_RE.match(line)
        if m and m.group("attr") != to:
            changed += 1
            start = m.start("attr")
            return line[:start] + to + line[m.end("attr"):]
        return line

    new_lines = [_swap(line) for line in wdl_text.splitlines()]
    report = {"converted": changed, "to": to}
    return "\n".join(new_lines) + ("\n" if wdl_text.endswith("\n") else ""), report


def _walk_strings(node: Any, path: str) -> List[Tuple[str, str, str]]:
    """Yield (json_path, value) for every string leaf; lists get [i] indices."""
    out: List[Tuple[str, str, str]] = []
    if isinstance(node, dict):
        for k, v in node.items():
            out.extend(_walk_strings(v, f"{path}.{k}" if path else str(k)))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out.extend(_walk_strings(v, f"{path}[{i}]"))
    elif isinstance(node, str):
        out.append((path, node, "str"))
    return out


def localize_inputs(
    inputs: Any,
    prefix_map: Dict[str, str],
) -> Tuple[Any, Dict[str, Any]]:
    """Rewrite `gs://` prefixed values in an inputs structure to local paths.

    Only whole-string values starting with a mapped prefix are rewritten.
    Any other value that mentions `gs://` is preserved verbatim and reported
    under `unresolved`, so nothing silently points at a wrong location.
    """
    rewritten: List[Dict[str, str]] = []
    unresolved: List[Dict[str, str]] = []
    report_obj = json.loads(json.dumps(inputs))  # deep copy, keeps JSON types

    def _fix(node: Any, path: str) -> Any:
        if isinstance(node, dict):
            return {k: _fix(v, f"{path}.{k}" if path else str(k)) for k, v in node.items()}
        if isinstance(node, list):
            return [_fix(v, f"{path}[{i}]") for i, v in enumerate(node)]
        if isinstance(node, str) and GS_PREFIX in node:
            for frm in sorted(prefix_map, key=len, reverse=True):
                if node.startswith(frm):
                    to = prefix_map[frm] + node[len(frm):]
                    rewritten.append({"path": path, "from": node, "to": to})
                    return to
            unresolved.append({"path": path, "value": node})
        return node

    new_obj = _fix(report_obj, "")
    report = {"rewritten": rewritten, "unresolved": unresolved}
    return new_obj, report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _load_mapping(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wdl_adapt",
        description="Offline WDL image/runtime-attr/gs:// adapter (see module docstring).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("inventory", help="list docker/container image refs in a WDL")
    p.add_argument("wdl")

    p = sub.add_parser("map-images", help="rewrite image refs per a mapping JSON")
    p.add_argument("wdl")
    p.add_argument("-m", "--mapping", required=True)
    p.add_argument("-o", "--out", required=True, help="rewritten WDL output path")
    p.add_argument("--report", help="optional JSON report path (default: stdout)")

    p = sub.add_parser("runtime-attr", help="convert docker:/container: attribute keys")
    p.add_argument("wdl")
    p.add_argument("--to", required=True, choices=["docker", "container"])
    p.add_argument("-o", "--out", required=True)

    p = sub.add_parser("localize-inputs", help="rewrite gs:// values in an inputs JSON")
    p.add_argument("inputs")
    p.add_argument("-m", "--mapping", required=True, help="JSON object of gs-prefix -> local prefix")
    p.add_argument("-o", "--out", required=True)
    p.add_argument("--report", help="optional JSON report path (default: stdout)")

    args = parser.parse_args(argv)

    if args.cmd == "inventory":
        text = Path(args.wdl).read_text(encoding="utf-8")
        print(json.dumps([r.as_dict() for r in inventory(text)], indent=2))
        return 0

    if args.cmd == "map-images":
        text = Path(args.wdl).read_text(encoding="utf-8")
        mapping = _load_mapping(args.mapping)
        new_text, report = map_images(text, mapping)
        Path(args.out).write_text(new_text, encoding="utf-8")
        payload = json.dumps(report, indent=2, ensure_ascii=False)
        if args.report:
            Path(args.report).write_text(payload, encoding="utf-8")
        else:
            print(payload)
        return 0

    if args.cmd == "runtime-attr":
        text = Path(args.wdl).read_text(encoding="utf-8")
        new_text, report = runtime_attr(text, args.to)
        Path(args.out).write_text(new_text, encoding="utf-8")
        print(json.dumps(report, indent=2))
        return 0

    if args.cmd == "localize-inputs":
        inputs = json.loads(Path(args.inputs).read_text(encoding="utf-8"))
        prefix_map = _load_mapping(args.mapping)
        new_inputs, report = localize_inputs(inputs, prefix_map)
        Path(args.out).write_text(
            json.dumps(new_inputs, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        payload = json.dumps(report, indent=2, ensure_ascii=False)
        if args.report:
            Path(args.report).write_text(payload, encoding="utf-8")
        else:
            print(payload)
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
