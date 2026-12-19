"""Pipeline contracts: validate inputs and parameters *before* a run starts.

Why this exists
---------------
``pipeline_catalog`` could only answer "does the ``.nf`` file exist". It said
nothing about which inputs a pipeline needs or which parameter values are
legal, so a run started with a missing reference genome would fail 40 minutes
later inside Nextflow, having already consumed the cluster.

The contract format here is deliberately **not invented**: it follows
nf-core's published conventions, so the same files would be meaningful to
nf-core tooling and to anyone who has used nf-core.

* Input sample sheets are validated with a JSON Schema in the same style as
  nf-core's ``assets/schema_input.json`` (draft 2020-12, ``format:
  "file-path"``, ``exists``, ``pattern``, ``errorMessage``, ``meta`` for
  sample-sheet column mapping).
* Parameters are described in the same shape as nf-core's
  ``nextflow_schema.json``: groups under ``$defs`` composed via ``allOf``,
  each parameter carrying ``type``, ``default``, ``enum``, ``minimum`` /
  ``maximum``, ``pattern``, ``help_text`` and ``errorMessage``. nf-core sets
  ``validate_params: true`` by default; we do the same — a run refuses to
  start on an invalid parameter rather than coercing it.

Validation is implemented locally (a small subset of JSON Schema) so the
installed package does not take a hard runtime dependency on ``jsonschema``.
If ``jsonschema`` *is* installed, it is used for a stricter cross-check and
any disagreement is reported, because two independent opinions on an invalid
input are worth more than one.

Degradation contract
--------------------
``validate()`` never claims success it did not verify. When no schema exists
for an assay the result carries ``status="unvalidated"`` and an explicit
warning — it does **not** silently pass.
"""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------- exceptions


class ContractError(Exception):
    """A contract could not be loaded or is internally inconsistent."""


class ValidationFailed(Exception):
    """Inputs failed validation; carries the individual problems."""

    def __init__(self, problems: list[dict]) -> None:
        self.problems = problems
        detail = "; ".join(p["message"] for p in problems[:5])
        super().__init__(f"{len(problems)} validation problem(s): {detail}")


# ------------------------------------------------------------ type checking

_JSON_TYPES = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}


def _type_ok(value: Any, spec: Any) -> bool:
    """Check ``value`` against a ``type`` that may be a string or a list."""
    types = spec if isinstance(spec, list) else [spec]
    for t in types:
        check = _JSON_TYPES.get(t)
        if check and check(value):
            return True
    return False


def _problem(location: str, message: str, value: Any = None) -> dict:
    out = {"location": location, "message": message}
    if value is not None:
        rendered = repr(value)
        out["value"] = rendered if len(rendered) <= 80 else rendered[:77] + "..."
    return out


# --------------------------------------------------------------- validators


def _validate_value(value: Any, schema: dict, location: str, problems: list) -> None:
    """Validate one value against a JSON-Schema-style subschema."""
    error_message = schema.get("errorMessage")

    if "type" in schema and not _type_ok(value, schema["type"]):
        problems.append(
            _problem(
                location,
                error_message or f"expected type {schema['type']}, got {type(value).__name__}",
                value,
            )
        )
        return  # further checks would be meaningless

    if "enum" in schema and value not in schema["enum"]:
        problems.append(
            _problem(
                location,
                error_message or f"must be one of {schema['enum']}",
                value,
            )
        )

    if isinstance(value, str):
        if "pattern" in schema:
            try:
                if not re.search(schema["pattern"], value):
                    problems.append(
                        _problem(location, error_message or f"does not match {schema['pattern']!r}", value)
                    )
            except re.error as exc:  # a broken pattern is the schema's fault
                problems.append(
                    _problem(location, f"invalid 'pattern' in schema: {exc}")
                )
        if "minLength" in schema and len(value) < schema["minLength"]:
            problems.append(
                _problem(location, error_message or f"shorter than {schema['minLength']}", value)
            )
        if schema.get("format") == "file-path" and schema.get("exists") is True:
            # "exists: true" is meaningful only for a real path; we skip a bare
            # filename with no directory because it may be resolved by Nextflow.
            candidate = Path(value).expanduser()
            if not candidate.is_absolute() and len(candidate.parts) == 1:
                pass
            elif not candidate.exists():
                # Report the actual defect. The declared ``errorMessage`` here
                # is the "is missing" wording from the required check, which
                # would wrongly claim the parameter was absent when it was
                # supplied but points nowhere.
                problems.append(
                    _problem(location, f"path does not exist: {value}", value)
                )

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(
                _problem(location, error_message or f"below minimum {schema['minimum']}", value)
            )
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(
                _problem(location, error_message or f"above maximum {schema['maximum']}", value)
            )

    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            _validate_value(item, schema["items"], f"{location}[{i}]", problems)

    if isinstance(value, dict) and "properties" in schema:
        _validate_object(value, schema, location, problems)


def _validate_object(
    obj: dict, schema: dict, location: str, problems: list, *, require: bool = True
) -> None:
    """Validate an object's required keys and its properties."""
    if require:
        for key in schema.get("required", []):
            if key not in obj or obj[key] in (None, ""):
                prop = schema.get("properties", {}).get(key, {})
                problems.append(
                    _problem(
                        f"{location}.{key}" if location else key,
                        prop.get("errorMessage")
                        or f"required field {key!r} is missing or empty",
                    )
                )
    for key, sub in schema.get("properties", {}).items():
        if key in obj and obj[key] is not None:
            _validate_value(obj[key], sub, f"{location}.{key}" if location else key, problems)


# ------------------------------------------------------------------ contract


def _contracts_dir_for_default_path() -> Path:
    """Where the shipped contracts live when no explicit dir is given.

    These schemas are *published specifications* about the pipelines, not
    relocatable user content, so they ship inside the package. Resolving them
    against ``$HOME`` (as ``assets_dir`` once did) made a clean install load
    zero contracts and answer UNVALIDATED for every assay.

    Kept as a named function so tests can assert that the directory the loader
    reads is the same one the schemas are installed into, instead of only
    checking that some file exists somewhere.
    """
    from omicsflow import paths

    return paths.assets_dir() / "contracts"


class PipelineContract:
    """Input + parameter contract for one assay, loaded from JSON files."""

    def __init__(
        self,
        assay: str,
        params_schema: Optional[dict] = None,
        input_schema: Optional[dict] = None,
        source: Optional[str] = None,
    ) -> None:
        self.assay = assay
        self.params_schema = params_schema or {}
        self.input_schema = input_schema or {}
        self.source = source

    # ------------------------------------------------------------- loading
    @classmethod
    def load(cls, assay: str, contracts_dir: Optional[Path] = None) -> "PipelineContract":
        if contracts_dir is None:
            contracts_dir = _contracts_dir_for_default_path()
        contracts_dir = Path(contracts_dir)

        params_path = contracts_dir / f"{assay}.params.schema.json"
        input_path = contracts_dir / f"{assay}.input.schema.json"

        params_schema: dict = {}
        input_schema: dict = {}
        sources = []

        for path, attr in ((params_path, "params"), (input_path, "input")):
            if not path.exists():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ContractError(f"{path.name} is not readable JSON: {exc}") from exc
            if attr == "params":
                params_schema = data
            else:
                input_schema = data
            sources.append(str(path))

        return cls(assay, params_schema, input_schema, ", ".join(sources) or None)

    # ------------------------------------------------------------ inspect
    @property
    def has_any_schema(self) -> bool:
        return bool(self.params_schema or self.input_schema)

    def required_params(self) -> list[str]:
        required: list[str] = []
        if not self.params_schema:
            return required
        for group in self.params_schema.get("allOf", []):
            ref = group.get("$ref", "")
            name = ref.rsplit("/", 1)[-1]
            group_def = self.params_schema.get("$defs", {}).get(name, {})
            required.extend(group_def.get("required", []))
        return sorted(set(required))

    def param_properties(self) -> dict:
        """Flatten grouped ``$defs`` params into one ``name -> spec`` mapping."""
        out: dict = {}
        if not self.params_schema:
            return out
        for group in self.params_schema.get("allOf", []):
            name = group.get("$ref", "").rsplit("/", 1)[-1]
            group_def = self.params_schema.get("$defs", {}).get(name, {})
            out.update(group_def.get("properties", {}))
        return out

    def defaults(self) -> dict:
        return {
            k: v["default"]
            for k, v in self.param_properties().items()
            if isinstance(v, dict) and "default" in v
        }

    # ------------------------------------------------------------ validate
    def validate_params(self, params: dict) -> list[dict]:
        """Validate run parameters; empty list means every check passed."""
        if not self.params_schema:
            return []
        problems: list[dict] = []

        # Group required lists are per-group; collect across all groups.
        for group in self.params_schema.get("allOf", []):
            name = group.get("$ref", "").rsplit("/", 1)[-1]
            group_def = self.params_schema.get("$defs", {}).get(name, {})
            for key in group_def.get("required", []):
                if key not in params or params[key] in (None, ""):
                    spec = group_def.get("properties", {}).get(key, {})
                    problems.append(
                        _problem(
                            f"params.{key}",
                            spec.get("errorMessage") or f"required parameter {key!r} is missing",
                        )
                    )

        for key, spec in self.param_properties().items():
            if key in params and params[key] is not None:
                _validate_value(params[key], spec, f"params.{key}", problems)

        return problems

    def validate_input(self, rows: list[dict], *, require: bool = True) -> list[dict]:
        """Validate sample-sheet rows against ``input.schema.json``."""
        if not self.input_schema:
            return []
        problems: list[dict] = []
        if not isinstance(rows, list):
            return [_problem("input", "sample sheet must be a list of records")]

        if require and not rows:
            return [_problem("input", "sample sheet is empty")]

        item_schema = self.input_schema.get("items", self.input_schema)
        for i, row in enumerate(rows):
            _validate_object(row, item_schema, f"rows[{i}]", problems)
        return problems

    # ------------------------------------------------------------- compare
    def validate_all(self, params: dict, rows: Optional[list[dict]]) -> dict:
        """Validate both params and inputs; return a status object.

        ``status`` is ``valid`` / ``invalid`` / ``unvalidated``.  The third
        state is deliberate: no schema means we did not check, and saying
        "valid" there would be a claim we cannot support.
        """
        param_problems = self.validate_params(params)
        input_problems: list[dict] = []
        if rows is not None:
            input_problems = self.validate_input(rows)
        problems = param_problems + input_problems

        if not self.has_any_schema:
            return {
                "status": "unvalidated",
                "assay": self.assay,
                "problems": [],
                "warnings": [
                    f"no contract found for assay {self.assay!r}; inputs were not validated"
                ],
                "schema_source": None,
            }

        return {
            "status": "invalid" if problems else "valid",
            "assay": self.assay,
            "problems": problems,
            "warnings": [],
            "schema_source": self.source,
            "checked_params": len(self.param_properties()),
            "required_params": self.required_params(),
        }


# ------------------------------------------------------- sample sheet parsing


def read_sample_sheet(path: str | Path) -> list[dict]:
    """Read a CSV/TSV sample sheet using CSV quoting rules.

    This generic reader preserves the historical delimiter selection and short
    row padding used for non-RNA-seq contracts.
    """
    path = Path(path)
    try:
        with path.open(encoding="utf-8", errors="replace", newline="") as handle:
            first = handle.readline()
            if not first:
                return []
            delimiter = "\t" if path.suffix.lower() in {".tsv", ".txt"} and "\t" in first else ","
            handle.seek(0)
            reader = csv.reader(handle, delimiter=delimiter)
            header = next((record for record in reader if record and any(c.strip() for c in record)), [])
            header = [h.strip() for h in header]
            rows = []
            for cells in reader:
                if not cells or not any(c.strip() for c in cells):
                    continue
                cells = [c.strip() for c in cells]
                cells += [""] * (len(header) - len(cells))
                rows.append(dict(zip(header, cells)))
            return rows
    except (OSError, csv.Error) as exc:
        raise ContractError(f"cannot read sample sheet {path}: {exc}") from exc


def same_input_path(first: Any, second: Any, *, base_dir: str | Path | None = None) -> bool:
    """Compare two caller-relative local paths without requiring they exist."""
    if not isinstance(first, (str, Path)) or not isinstance(second, (str, Path)):
        return first == second
    base = Path(base_dir or Path.cwd()).resolve()
    def resolved(value: str | Path) -> Path:
        p = Path(value).expanduser()
        return (p if p.is_absolute() else base / p).resolve()
    return resolved(first) == resolved(second)


def validate_effective_inputs(
    assay: str,
    params: dict,
    sample_sheet: str | Path | None = None,
    *,
    base_dir: str | Path | None = None,
    contract: PipelineContract | None = None,
) -> tuple[dict, Optional[list[dict]], dict]:
    """Validate the effective inputs and return (launch parameters, rows, verdict).

    Web callers may use this before scheduling and must launch with the returned
    parameters. ``base_dir`` is the caller's path base, not the Nextflow working
    directory. For rnaseq the sheet and other input parameters are made absolute;
    read1/read2 must already be absolute because the workflow reads them directly
    from the sheet in its separate run directory. The sheet is not rewritten.
    Conflicting sheet sources and malformed files raise ContractError.
    """
    contract = contract or PipelineContract.load(assay)
    effective = dict(params)
    rows = None
    if assay != "rnaseq":
        if sample_sheet:
            rows = read_sample_sheet(sample_sheet)
            effective.setdefault("sample_sheet", sample_sheet)
        return effective, rows, contract.validate_all(effective, rows)

    # Defaults must participate in validation because they also reach Nextflow.
    for key, value in contract.defaults().items():
        effective.setdefault(key, value)
    base = Path(base_dir or Path.cwd()).resolve()
    given = effective.get("sample_sheet")
    if sample_sheet is not None:
        if given is not None and not same_input_path(given, sample_sheet, base_dir=base):
            raise ContractError("conflicting sample_sheet values")
        effective["sample_sheet"] = str(sample_sheet)

    # Normalize only the paths passed as parameters; workflow sheet values are
    # consumed verbatim and cannot safely be rebased without changing the file.
    for key in ("sample_sheet", "fastq_dir", "reference", "gtf", "transcriptome"):
        value = effective.get(key)
        if isinstance(value, str) and value:
            p = Path(value).expanduser()
            effective[key] = str((p if p.is_absolute() else base / p).resolve())

    sheet = effective.get("sample_sheet")
    if isinstance(sheet, str) and sheet:
        try:
            with open(sheet, encoding="utf-8", newline="") as handle:
                reader = csv.reader(handle, delimiter="\t", strict=True)
                header = next(reader, None)
                if not header:
                    raise ContractError("RNA-seq sample sheet is empty")
                if len(set(header)) != len(header) or any(not h for h in header):
                    raise ContractError("RNA-seq sample sheet has duplicate or empty column names")
                missing = set(("sample_id", "read1", "read2")) - set(header)
                if missing:
                    raise ContractError("RNA-seq sample sheet missing columns: " + ", ".join(sorted(missing)))
                rows = []
                for record in reader:
                    if not record:
                        continue
                    if len(record) != len(header):
                        raise ContractError(f"RNA-seq sample sheet malformed at line {reader.line_num}: expected {len(header)} columns, got {len(record)}")
                    rows.append(dict(zip(header, record)))
        except (OSError, UnicodeError, csv.Error) as exc:
            raise ContractError(f"cannot read RNA-seq sample sheet {sheet}: {exc}") from exc

    verdict = contract.validate_all(effective, rows)
    problems = verdict["problems"]
    for key in ("fastq_dir", "reference", "gtf", "transcriptome"):
        value = effective.get(key)
        if isinstance(value, str) and value:
            path = Path(value)
            valid = path.is_dir() if key == "fastq_dir" else path.is_file()
            if not valid:
                problems.append(_problem(f"params.{key}", f"{'directory' if key == 'fastq_dir' else 'file'} does not exist: {value}"))
    seen = set()
    for i, row in enumerate(rows or []):
        sid = row.get("sample_id", "")
        if sid:
            if sid in seen:
                problems.append(_problem(f"rows[{i}].sample_id", "duplicate sample_id", sid))
            seen.add(sid)
        for key in ("read1", "read2"):
            value = row.get(key, "")
            if not value:
                continue  # schema already reports the missing field
            if not Path(value).is_absolute():
                problems.append(_problem(f"rows[{i}].{key}", "read path must be absolute (Nextflow uses a separate run directory)", value))
            elif not Path(value).is_file():
                problems.append(_problem(f"rows[{i}].{key}", "read file does not exist", value))
    if problems:
        verdict["status"] = "invalid"
    return effective, rows, verdict


def cross_check_with_jsonschema(schema: dict, instance: Any) -> Optional[list[str]]:
    """Run the reference validator too, when it happens to be installed.

    Returns ``None`` when ``jsonschema`` is unavailable so callers can tell
    "no disagreement" from "could not check".
    """
    try:
        import jsonschema  # type: ignore
    except ImportError:
        return None
    try:
        validator = jsonschema.Draft202012Validator(schema)
        return [
            f"{'/'.join(str(p) for p in err.path) or '<root>'}: {err.message}"
            for err in validator.iter_errors(instance)
        ]
    except Exception as exc:  # schema itself may be malformed
        return [f"jsonschema could not evaluate the schema: {exc}"]
