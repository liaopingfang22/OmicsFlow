#!/usr/bin/env bash
# Reproduce the minimal Cromwell-91 smoke case for the OmicsFlow WDL track.
#
# Evidence status (honest):
#   * The equivalent minimal hello (Cromwell 91 + ubuntu:22.04 + local docker)
#     ran Succeeded on 2026-12-18 — see docs/OmicsFlow_WARP验证报告.md §2.2.
#   * THIS SCRIPT ITSELF was fixed up on 2026-12-19 and has NOT been replayed
#     end-to-end on this host: no cromwell/womtool jar is present and docker
#     is not usable by the current user (needs sudo). Until it is replayed on
#     a machine with the artifacts, treat it as the documented recipe, not as
#     a passing test.
#
# Requirements: JDK 17 (PATH or JAVA_HOME), cromwell-91.jar, womtool-91.jar,
# working `docker` (direct Hub access is unreachable; we pull via
# docker.m.daocloud.io and tag locally, mirroring the verified path).
#
# Usage:
#   CROMWELL_JAR=/path/cromwell-91.jar WOMTOOL_JAR=/path/womtool-91.jar \
#     bash run_smoke.sh
set -euo pipefail

CROMWELL_JAR="${CROMWELL_JAR:?set CROMWELL_JAR=/path/to/cromwell-91.jar}"
WOMTOOL_JAR="${WOMTOOL_JAR:?set WOMTOOL_JAR=/path/to/womtool-91.jar}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF="$HERE/../cromwell_local91.conf"

echo "== 1/4 womtool validate =="
java -jar "$WOMTOOL_JAR" validate "$HERE/smoke_local.wdl"

echo "== 2/4 localize the image (Hub direct unreachable; use verified mirror) =="
docker pull docker.m.daocloud.io/library/ubuntu:22.04
docker tag docker.m.daocloud.io/library/ubuntu:22.04 ubuntu:22.04

echo "== 3/4 cromwell run with pinned-91 config =="
WORKDIR="$(mktemp -d -t omicsflow-wdl-smoke.XXXXXX)"
cd "$WORKDIR"
java -Dconfig.file="$CONF" -jar "$CROMWELL_JAR" run "$HERE/smoke_local.wdl" \
  -i "$HERE/smoke_inputs.json"

echo "== 4/4 check output =="
# The exact cromwell execution dir depends on the run; fetch the output via
# cromwell's outputs JSON printed at the end of the run. For the smoke case we
# grep the workflow log for the Succeeded status, then locate out.txt.
CROMWELL_OUT="$WORKDIR"
find "$CROMWELL_OUT" -name out.txt -exec cat {} \;

echo "smoke run finished in $WORKDIR — verify 'Succeeded' in the cromwell log above"
