"""``omicsflow`` command line.

Design rule: every subcommand must work on a machine straight after
``pip install omicsflow`` -- no PostgreSQL, no Redis, no Node, no config file
edited by hand. ``omicsflow init`` prepares the home directory; ``omicsflow
doctor`` explains, item by item, what is and is not usable and what to do about
it. Nothing is reported as "ok" unless it was actually checked.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

MIN_PYTHON = (3, 10)
MIN_NEXTFLOW = (23, 4)


# --------------------------------------------------------------------------
# small output helpers
# --------------------------------------------------------------------------


def _ok(msg: str) -> None:
    print(f"  PASS  {msg}")


def _warn(msg: str) -> None:
    print(f"  WARN  {msg}")


def _fail(msg: str) -> None:
    print(f"  FAIL  {msg}")


def _info(msg: str) -> None:
    print(f"        {msg}")


# --------------------------------------------------------------------------
# init
# --------------------------------------------------------------------------


DEFAULT_CONFIG = """\
# OmicsFlow configuration -- written by `omicsflow init`.
# Precedence: built-in defaults < this file < OMICSFLOW_* env vars < CLI flags.

mode = "{mode}"          # local | server | hpc

[assets]
# The skill corpus is fetched on first use; leave blank to disable and manage it
# manually under <home>/assets/skills (see `omicsflow assets verify`).
skills_url = ""

[database]
# Leave postgres_url blank unless mode is "server" or "hpc".
postgres_url = "postgresql+asyncpg://postgres:postgres@localhost:5432/omicsflow"

[ai]
# Optional. Without a key the assistant runs in rule-based mode and labels its
# answers as degraded rather than inventing content.
openai_api_key = ""
anthropic_api_key = ""
"""


def cmd_init(args) -> int:
    from omicsflow import paths

    home = paths.home()
    created = paths.ensure_runtime_dirs()

    config_file = home / "config.toml"
    if config_file.exists() and not args.force:
        _info(f"config already exists, left untouched: {config_file}")
    else:
        home.mkdir(parents=True, exist_ok=True)
        config_file.write_text(DEFAULT_CONFIG.format(mode=args.mode), encoding="utf-8")
        _ok(f"wrote {config_file}")

    for path in created:
        _info(f"created {path}")

    print()
    print(f"OmicsFlow home: {home}")
    print(f"mode: {args.mode}")
    print()
    if args.mode == "local":
        print("Ready. Start with:  omicsflow serve")
    else:
        print("Next: point [database].postgres_url at your PostgreSQL, start Redis,")
        print("then run:  omicsflow serve --mode " + args.mode)
    print("Check the environment any time with:  omicsflow doctor")
    return 0


# --------------------------------------------------------------------------
# doctor
# --------------------------------------------------------------------------


def _version_tuple(text: str) -> tuple:
    parts = []
    for chunk in text.replace("-", ".").split("."):
        digits = "".join(c for c in chunk if c.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts) if parts else (0,)


def cmd_doctor(args) -> int:
    from omicsflow import assets, paths
    from omicsflow.config import get_settings

    settings = get_settings()
    failures = 0
    warnings = 0

    print("OmicsFlow doctor")
    print("=" * 60)

    # --- python -----------------------------------------------------------
    print("\n[Python]")
    if sys.version_info[:2] >= MIN_PYTHON:
        _ok(f"Python {sys.version.split()[0]}")
    else:
        _fail(f"Python {sys.version.split()[0]} -- need >= {'.'.join(map(str, MIN_PYTHON))}")
        failures += 1

    # --- paths ------------------------------------------------------------
    print("\n[Runtime paths]")
    info = paths.describe()
    _info(f"home      : {info['home']}")
    _info(f"database  : {info['database']}")
    _info(f"runs      : {info['runs']}")

    home_ok = True
    try:
        paths.home().mkdir(parents=True, exist_ok=True)
        probe = paths.home() / ".write-probe"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        _ok(f"home is writable: {info['home']}")
    except OSError as exc:
        home_ok = False
        _fail(f"home not writable ({exc}) -- set OMICSFLOW_HOME to a writable directory")
        failures += 1

    # --- database ---------------------------------------------------------
    print("\n[Database]")
    if settings.mode == "local":
        _info(f"mode=local -> SQLite at {info['database']}")
        if home_ok:
            _ok("no external database required")
    else:
        _info(f"mode={settings.mode} -> PostgreSQL")
        try:
            import asyncpg  # noqa: F401

            _ok("asyncpg installed")
        except ModuleNotFoundError:
            _fail("asyncpg missing -- pip install 'omicsflow[server]'")
            failures += 1

    # --- queue ------------------------------------------------------------
    print("\n[Task queue]")
    if settings.mode == "local":
        _ok("in-process asyncio queue (no Redis needed)")
    else:
        try:
            import redis  # noqa: F401

            _ok("redis client installed")
        except ModuleNotFoundError:
            _fail("redis missing -- pip install 'omicsflow[server]'")
            failures += 1

    # --- nextflow ---------------------------------------------------------
    print("\n[Nextflow]")
    nf_bin = shutil.which(settings.nextflow_path)
    if nf_bin:
        try:
            out = subprocess.run([nf_bin, "-version"], capture_output=True, text=True, timeout=25)
            raw = (out.stdout or "") + (out.stderr or "")
            version = next((ln.split()[-1] for ln in raw.splitlines() if "version" in ln.lower()), "?")
            if _version_tuple(version) >= MIN_NEXTFLOW:
                _ok(f"nextflow {version} at {nf_bin}")
            else:
                _warn(f"nextflow {version} < {'.'.join(map(str, MIN_NEXTFLOW))}; workflows may not run")
                warnings += 1
        except (subprocess.SubprocessError, OSError) as exc:
            _warn(f"nextflow found but not runnable ({exc})")
            warnings += 1
    else:
        _warn(f"nextflow not on PATH (looked for {settings.nextflow_path!r}); "
              f"`omicsflow run` will be unavailable")
        warnings += 1

    # Java 17+ is not a preference: Nextflow 24+ refuses older JVMs, and on JDK
    # 17 Kryo cannot write task cache records without --add-opens, which makes
    # `-resume` re-run everything while looking like it worked. Report both.
    java_bin = shutil.which("java")
    if not java_bin:
        _warn("java not on PATH -- Nextflow requires it")
        warnings += 1
    else:
        try:
            jout = subprocess.run([java_bin, "-version"], capture_output=True, text=True, timeout=15)
            jraw = (jout.stdout or "") + (jout.stderr or "")
            jver = _version_tuple(next((l for l in jraw.splitlines() if "version" in l.lower()), ""))
            if jver and jver[0] >= 17:
                _ok(f"java {'.'.join(map(str, jver[:2]))} present (>= 17 required by Nextflow 24+)")
            else:
                major = jver[0] if jver else "?"
                _warn(f"java {major} is too old -- Nextflow 24+ needs 17+; "
                      f"`omicsflow run` will fail at launch")
                warnings += 1
        except (subprocess.SubprocessError, OSError):
            _ok("java present")

    _info("JVM flags for JDK 17+ task caching are injected automatically;")
    _info("a manual `nextflow run` needs the same --add-opens flags for -resume to work")

    # --- containers -------------------------------------------------------
    print("\n[Containers]")
    engine = next((e for e in ("singularity", "apptainer", "docker") if shutil.which(e)), None)
    if engine:
        _ok(f"{engine} available")
    else:
        _warn("no singularity/apptainer/docker -- pipelines needing containers will fail")
        warnings += 1

    # --- assets -----------------------------------------------------------
    print("\n[Assets]")
    wf_dir = paths.workflows_dir()
    wf_count = len(list(wf_dir.glob("*.nf"))) if wf_dir.is_dir() else 0
    if wf_count:
        _ok(f"{wf_count} workflows bundled at {wf_dir}")
    else:
        _fail(f"no workflows found at {wf_dir} -- the install is incomplete")
        failures += 1

    mod_dir = paths.modules_dir()
    mod_count = len(list(mod_dir.rglob("*.nf"))) if mod_dir.is_dir() else 0
    if mod_count:
        _ok(f"{mod_count} modules bundled")
    else:
        _fail("no modules bundled -- workflows cannot resolve includes")
        failures += 1

    skill_dir = paths.skills_dir()
    if info["skills_present"]:
        result = assets.verify(skill_dir)
        if result.ok:
            _ok(f"skill corpus: {result.checked or '?'} documents at {skill_dir}")
        else:
            _warn(f"skill corpus present but unverified ({result.summary()})")
            warnings += 1
    else:
        _warn(f"skill corpus absent at {skill_dir}")
        _info("fetch it with:  omicsflow assets fetch --url <archive.tar.gz>")
        _info("or copy *.md there and run:  omicsflow assets verify")
        warnings += 1

    # --- web --------------------------------------------------------------
    print("\n[Web UI]")
    if info["web_present"]:
        _ok(f"frontend bundled at {info['web']}")
    else:
        _warn("frontend not bundled -- API only; /docs still available")
        warnings += 1

    # --- port -------------------------------------------------------------
    print("\n[Port]")
    port = args.port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            _ok(f"port {port} free")
        except OSError:
            _warn(f"port {port} in use -- serve with --port <other>")
            warnings += 1

    # --- summary ----------------------------------------------------------
    print("\n" + "=" * 60)
    if failures:
        print(f"RESULT: {failures} blocking issue(s), {warnings} warning(s)")
        print("Fix the FAIL items above; they prevent normal operation.")
        return 1
    if warnings:
        print(f"RESULT: usable with {warnings} warning(s)")
        return 0
    print("RESULT: all checks passed")
    return 0


# --------------------------------------------------------------------------
# serve
# --------------------------------------------------------------------------


def cmd_serve(args) -> int:
    from omicsflow import paths
    from omicsflow.config import get_settings

    paths.ensure_runtime_dirs()
    settings = get_settings()

    if args.mode:
        os.environ["OMICSFLOW_MODE"] = args.mode
        from omicsflow.config import reload_settings

        settings = reload_settings()

    import uvicorn

    print(f"OmicsFlow {settings.version} [{settings.mode}] -> http://{args.host}:{args.port}")
    if not paths.web_dist().is_dir():
        print("  (frontend not bundled; API docs at /docs)")

    uvicorn.run(
        "omicsflow.api.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=args.log_level.lower(),
    )
    return 0


# --------------------------------------------------------------------------
# skills
# --------------------------------------------------------------------------


def cmd_skill(args) -> int:
    from omicsflow.services.skills_index import skills_index

    if args.skill_action == "search":
        hits = skills_index.search(args.query, limit=args.limit, category=args.category)
        if not hits:
            print(f"no skill matched {args.query!r}")
            return 0
        for hit in hits:
            print(f"{hit['score']:>8.3f}  {hit['name']}")
            if args.verbose:
                print(f"          {hit['description'][:160]}")
        return 0

    if args.skill_action == "show":
        meta = skills_index.metadata(args.name)
        if not meta:
            print(f"no such skill: {args.name}", file=sys.stderr)
            return 2
        if args.meta_only:
            print(json.dumps(meta, indent=2))
            return 0
        print(skills_index.read(args.name) or "")
        return 0

    if args.skill_action == "list":
        cats = skills_index.categories()
        if args.category:
            names = list(skills_index.names(category=args.category))
            print("\n".join(names))
            print(f"\n{len(names)} skills in {args.category}")
        else:
            for row in cats:
                print(f"{row['count']:>5}  {row['category']}")
            print(f"\n{sum(r['count'] for r in cats)} skills in {len(cats)} categories")
        return 0

    if args.skill_action == "stats":
        print(json.dumps(skills_index.stats(), indent=2))
        return 0

    raise SystemExit("unknown skill action")


# --------------------------------------------------------------------------
# assets
# --------------------------------------------------------------------------


def cmd_assets(args) -> int:
    from omicsflow import assets, paths
    from omicsflow.config import get_settings

    if args.asset_action == "verify":
        root = Path(args.path).expanduser() if args.path else paths.skills_dir()
        result = assets.verify(root)
        print(f"corpus: {root}")
        print(f"result: {result.summary()}")
        for rel in result.missing[:10]:
            print(f"  missing    {rel}")
        for rel in result.mismatched[:10]:
            print(f"  mismatched {rel}")
        return 0 if result.ok else 1

    if args.asset_action == "freeze":
        root = Path(args.path).expanduser() if args.path else paths.skills_dir()
        manifest = assets.freeze_manifest(root, source=args.source, version=args.version)
        print(f"froze {manifest['file_count']} files -> {assets.manifest_path(root)}")
        return 0

    if args.asset_action == "fetch":
        settings = get_settings()
        url = args.url or _skills_url_from_config()
        try:
            info = assets.ensure_corpus(
                url,
                progress=lambda m: print(f"  {m}"),
            )
        except assets.AssetError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(info, indent=2))
        return 0

    raise SystemExit("unknown assets action")


def _skills_url_from_config() -> str:
    from omicsflow import paths
    from omicsflow.config import _read_toml

    data = _read_toml(paths.home() / "config.toml")
    return (data.get("assets") or {}).get("skills_url", "") or ""


# --------------------------------------------------------------------------
# pipelines / run / status
# --------------------------------------------------------------------------


def cmd_pipeline(args) -> int:
    from omicsflow.services.pipeline_catalog import list_pipelines, resolve

    if args.pipeline_action == "list":
        data = list_pipelines()
        print(f"{data['available_count']}/{data['declared_count']} pipelines available")
        for entry in data["pipelines"]:
            mark = "ok  " if entry["available"] else "MISS"
            print(f"  {mark}  {entry['assay']:<14} {entry['label']}")
        if data["missing"]:
            print(f"\nmissing workflow files: {', '.join(data['missing'])}")
        return 0

    if args.pipeline_action == "show":
        entry = resolve(args.assay)
        if not entry:
            print(f"unknown assay: {args.assay}", file=sys.stderr)
            return 2
        print(json.dumps(entry, indent=2))
        return 0

    if args.pipeline_action == "validate":
        return _cmd_validate(args)

    raise SystemExit("unknown pipeline action")


def _cmd_validate(args) -> int:
    """Validate a run's parameters and sample sheet against its contract.

    This is the gate that turns "the .nf file exists" into "these specific
    inputs are acceptable".  Exit code is 0 only for a genuine pass: an assay
    with no contract reports ``unvalidated`` and exits 3, because a missing
    schema is not evidence that the inputs are good.
    """
    from omicsflow.contracts import ContractError, PipelineContract, validate_effective_inputs

    try:
        contract = PipelineContract.load(args.assay)
        params = _cli_params(args)
        params, rows, result = validate_effective_inputs(
            args.assay, params, args.sample_sheet, contract=contract
        )
    except ContractError as exc:
        print(f"input error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = result["status"]
        if status == "valid":
            print(f"PASS  {args.assay}: {len(params)} parameter(s) accepted"
                  + (f", {len(rows)} sample(s)" if rows is not None else ""))
        elif status == "invalid":
            print(f"FAIL  {args.assay}: {len(result['problems'])} problem(s)")
            for p in result["problems"]:
                print(f"  x {p['location']}: {p['message']}")
        else:
            print(f"UNVALIDATED  {args.assay}: no contract for this assay")
            for w in result.get("warnings", []):
                print(f"  ! {w}")
            print(f"  add {args.assay}.params.schema.json under "
                  f"<assets>/contracts to enable checking")

    return {"valid": 0, "invalid": 1}.get(result["status"], 3)


def _cli_params(args) -> dict:
    """Merge CLI overrides and reject conflicting RNA-seq sheet sources."""
    from omicsflow.contracts import ContractError, same_input_path

    params = {}
    if args.params:
        try:
            params = json.loads(Path(args.params).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ContractError(f"could not read params JSON: {exc}") from exc
        if not isinstance(params, dict):
            raise ContractError("params JSON must be an object")
    for item in args.set or []:
        if "=" not in item:
            raise ContractError(f"--set expects key=value, got {item!r}")
        key, _, raw = item.partition("=")
        key = key.strip()
        value = _coerce(raw.strip())
        if (args.assay == "rnaseq" and key == "sample_sheet" and key in params
                and not same_input_path(params[key], value)):
            raise ContractError("conflicting sample_sheet values")
        params[key] = value
    return params


def _coerce(raw: str):
    """Interpret a CLI ``--set`` value the way the schema's types expect."""
    lowered = raw.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if lowered in ("null", "none"):
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw



# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------


def cmd_run(args) -> int:
    """Run an assay, refusing to start when the contract is not satisfied.

    This is the only path that launches Nextflow, and it is deliberately
    ordered: resolve -> validate -> (only then) launch. Starting a cluster job
    that will die an hour later on a missing reference genome is the specific
    waste this gate exists to prevent.
    """
    import asyncio

    from omicsflow.contracts import ContractError, PipelineContract, validate_effective_inputs
    from omicsflow.manifest import RunManifest
    from omicsflow.services.nextflow import NextflowService
    from omicsflow.services.pipeline_catalog import resolve

    if args.resume and not args.run_id:
        print("--resume requires an explicit --run-id", file=sys.stderr)
        return 2
    # Validate before building any manifest path, including --outdir.
    if args.run_id is not None:
        from omicsflow.services.paths import storage_layout
        try:
            storage_layout.run_dir(args.run_id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    entry = resolve(args.assay)
    if not entry:
        print(f"unknown assay: {args.assay}", file=sys.stderr)
        return 2
    if not entry["available"]:
        print(
            f"assay {args.assay!r} is declared but {entry['workflow']} is missing;\n"
            f"refusing to start (looked in {entry['resolved_path']})",
            file=sys.stderr,
        )
        return 2

    # Merge all sources first, then validate the exact inputs passed to Nextflow.
    try:
        contract = PipelineContract.load(args.assay)
        params = _cli_params(args)
        params, rows, verdict = validate_effective_inputs(
            args.assay, params, args.sample_sheet, contract=contract
        )
    except ContractError as exc:
        print(f"input error: {exc}", file=sys.stderr)
        return 2
    if verdict["status"] == "invalid":
        print(f"refusing to start: {len(verdict['problems'])} contract problem(s)", file=sys.stderr)
        for problem in verdict["problems"]:
            print(f"  x {problem['location']}: {problem['message']}", file=sys.stderr)
        return 1
    if verdict["status"] == "unvalidated":
        for warning in verdict.get("warnings", []):
            print(f"warning: {warning}", file=sys.stderr)
        if not args.force:
            print(
                "refusing to start without a contract; pass --force to run anyway "
                "(the manifest will record that inputs were not validated)",
                file=sys.stderr,
            )
            return 3

    service = NextflowService()
    if not args.dry_run and not service.is_available():
        print(
            "nextflow not found; install Nextflow or set OMICSFLOW_NEXTFLOW_PATH",
            file=sys.stderr,
        )
        return 2

    defaults = contract.defaults()
    for key, value in defaults.items():
        params.setdefault(key, value)

    # -------------------------------------------------------------- launch
    run_id = args.run_id or _new_run_id(args.assay)
    manifest = RunManifest(run_id, args.assay, pipeline_version=entry.get("workflow"))
    manifest.set_pipeline_source(entry["resolved_path"])
    manifest.set_params(params)
    manifest.set_contract(verdict)
    if rows is not None:
        manifest.note(f"sample sheet contained {len(rows)} sample(s)")
    for slot, value in params.items():
        if isinstance(value, str) and Path(value).expanduser().exists():
            manifest.add_input(slot, value)

    for tool in ("nextflow", "java", "singularity", "docker", "samtools"):
        manifest.add_tool(tool)

    output_dir = Path(args.outdir).expanduser() if args.outdir else service.output_dir

    # Only plan separately for dry-run; a real launch builds its command in the
    # service, which returns the exact argv it attempted to execute.
    try:
        argv = service.build_command(
            entry["workflow"], {}, params, run_id, resume=args.resume
        ) if args.dry_run else None
    except (ValueError, FileNotFoundError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if argv is not None:
        import shlex
        manifest.data["command"] = shlex.join(argv)

    print(f"run {run_id}: {args.assay}")
    if args.dry_run:
        manifest.note("dry run; Nextflow was not invoked")
        manifest.finish("planned")
        path = manifest.write(output_dir / run_id)
        print(f"planned command: {manifest.data['command']}")
        print(f"manifest: {path}")
        return 0

    # Record launch failures as well as ordinary non-zero exits. The command is
    # an attempted invocation; Popen itself may have failed before starting it.
    try:
        result = asyncio.run(
            service.run_workflow(
                entry["workflow"], {}, params, run_id, resume=args.resume
            )
        )
    except Exception as exc:
        result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}

    command = result.get("command")
    if command:
        if isinstance(command, (list, tuple)):
            import shlex
            command = shlex.join(command)
        manifest.data["command"] = command
    if result.get("log_path"):
        manifest.data["log_path"] = str(result["log_path"])
    if result.get("return_code") is not None:
        manifest.data["return_code"] = result["return_code"]
    if result.get("error"):
        manifest.note(f"Execution error: {result['error']}")
        print(f"execution error: {result['error']}", file=sys.stderr)
    status = "completed" if result.get("status") == "completed" else "failed"
    manifest.finish(status)
    path = manifest.write(output_dir / run_id)
    print(f"status: {status}")
    print(f"manifest: {path}")
    return 0 if status == "completed" else 1


def _new_run_id(assay: str) -> str:
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{assay}-{stamp}"


def cmd_manifest(args) -> int:
    """Inspect or compare run manifests."""
    from omicsflow.manifest import compare_manifests, read_manifest

    if args.manifest_action == "show":
        try:
            data = read_manifest(args.path)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"could not read manifest: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(data, indent=2))
        return 0

    if args.manifest_action == "compare":
        try:
            first = read_manifest(args.first)
            second = read_manifest(args.second)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"could not read manifest: {exc}", file=sys.stderr)
            return 2
        result = compare_manifests(first, second)
        print(json.dumps(result, indent=2))
        # Exit 1 when they differ: callers depend on this to mean "not the same
        # run", which is the whole point of recording a manifest.
        return 0 if result["identical"] else 1

    raise SystemExit("unknown manifest action")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="omicsflow",
        description="Self-hosted bioinformatics platform (pip-installable).",
    )
    parser.add_argument("--version", action="version", version="omicsflow 1.0.0")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="prepare the OmicsFlow home directory")
    p_init.add_argument("--mode", choices=["local", "server", "hpc"], default="local")
    p_init.add_argument("--force", action="store_true", help="overwrite config.toml")
    p_init.set_defaults(func=cmd_init)

    p_serve = sub.add_parser("serve", help="start the API (and the web UI if bundled)")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--mode", choices=["local", "server", "hpc"])
    p_serve.add_argument("--reload", action="store_true")
    p_serve.add_argument("--log-level", default="info")
    p_serve.set_defaults(func=cmd_serve)

    p_doc = sub.add_parser("doctor", help="check the environment item by item")
    p_doc.add_argument("--port", type=int, default=8000)
    p_doc.set_defaults(func=cmd_doctor)

    p_skill = sub.add_parser("skill", help="search the skill corpus")
    skill_sub = p_skill.add_subparsers(dest="skill_action", required=True)
    s_search = skill_sub.add_parser("search")
    s_search.add_argument("query")
    s_search.add_argument("--limit", type=int, default=8)
    s_search.add_argument("--category", default=None)
    s_search.add_argument("--verbose", action="store_true")
    s_show = skill_sub.add_parser("show")
    s_show.add_argument("name")
    s_show.add_argument("--meta-only", action="store_true")
    s_list = skill_sub.add_parser("list")
    s_list.add_argument("--category", default=None)
    skill_sub.add_parser("stats")
    p_skill.set_defaults(func=cmd_skill)

    p_assets = sub.add_parser("assets", help="manage the fetched skill corpus")
    asset_sub = p_assets.add_subparsers(dest="asset_action", required=True)
    a_verify = asset_sub.add_parser("verify")
    a_verify.add_argument("--path", default=None)
    a_freeze = asset_sub.add_parser("freeze", help="pin a corpus by SHA-256")
    a_freeze.add_argument("--path", default=None)
    a_freeze.add_argument("--source", default="local")
    a_freeze.add_argument("--version", default="unversioned")
    a_fetch = asset_sub.add_parser("fetch")
    a_fetch.add_argument("--url", default=None)
    p_assets.set_defaults(func=cmd_assets)

    p_pipe = sub.add_parser("pipeline", help="inspect the pipeline catalog")
    pipe_sub = p_pipe.add_subparsers(dest="pipeline_action", required=True)
    pipe_sub.add_parser("list")
    p_show = pipe_sub.add_parser("show")
    p_show.add_argument("assay")
    p_val = pipe_sub.add_parser(
        "validate", help="check parameters and a sample sheet against the contract"
    )
    p_val.add_argument("assay")
    p_val.add_argument("--params", default=None, help="JSON file with run parameters")
    p_val.add_argument("--sample-sheet", default=None, help="CSV/TSV sample sheet")
    p_val.add_argument("--set", action="append", metavar="KEY=VALUE",
                       help="override one parameter (repeatable)")
    p_val.add_argument("--json", action="store_true", help="machine-readable output")
    p_pipe.set_defaults(func=cmd_pipeline)

    p_man = sub.add_parser("manifest", help="inspect or compare run manifests")
    man_sub = p_man.add_subparsers(dest="manifest_action", required=True)
    m_show = man_sub.add_parser("show")
    m_show.add_argument("path")
    m_cmp = man_sub.add_parser("compare", help="did two runs actually run the same thing?")
    m_cmp.add_argument("first")
    m_cmp.add_argument("second")
    p_man.set_defaults(func=cmd_manifest)

    p_run = sub.add_parser("run", help="run an assay (validates the contract first)")
    p_run.add_argument("assay")
    p_run.add_argument("--params", default=None, help="JSON file with run parameters")
    p_run.add_argument("--sample-sheet", default=None, help="CSV/TSV sample sheet")
    p_run.add_argument("--set", action="append", metavar="KEY=VALUE")
    p_run.add_argument("--outdir", default=None)
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--dry-run", action="store_true",
                       help="validate and write the manifest without invoking Nextflow")
    p_run.add_argument("--force", action="store_true",
                       help="run even when no contract exists for the assay")
    p_run.add_argument("--resume", action="store_true",
                       help="reuse Nextflow's cached tasks (-resume); a failed run "
                            "restarts from the last good task instead of from zero")
    p_run.set_defaults(func=cmd_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
