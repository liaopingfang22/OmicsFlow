version 1.0

# Minimal local smoke case for the Cromwell 91 track (OmicsFlow WDL backend).
#
# Shape follows docs/OmicsFlow_WARP验证报告.md §2.2: the smallest WDL 1.0
# workflow that ran Succeeded under Cromwell 91 with local docker on
# 2026-12-18 (out.txt == "hello warp-verify"). Kept in-tree so the config in
# ../cromwell_local91.conf can be re-verified with run_smoke.sh on any machine
# that has the jars and docker.
#
# Image note: registry-1.docker.io is unreachable from this site; the image is
# expected to be pre-pulled through docker.m.daocloud.io and tagged locally
# (see run_smoke.sh). Cromwell 91 requires /bin/bash inside the image —
# busybox:1.36 failed, ubuntu:22.04 succeeded (verified 2026-12-18).

task hello {
  input {
    String message
  }
  command <<<
    set -euo pipefail
    echo '~{message}' > out.txt
    cat out.txt
  >>>
  runtime {
    docker: "ubuntu:22.04"
    cpu: 1
    memory: "1 GiB"
  }
  output {
    File out_file = "out.txt"
  }
}

workflow smoke_local {
  input {
    String message = "hello warp-verify"
  }
  call hello {
    input: message = message
  }
  output {
    File out_file = hello.out_file
  }
}
