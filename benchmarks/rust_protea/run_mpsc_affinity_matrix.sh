#!/usr/bin/env bash
set -euo pipefail

RUNS="${RUNS:-30}"
WARMUPS="${WARMUPS:-5}"
SCRIPT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/run_benchmarks.py"
PYTHON="${PYTHON:-python}"

run_case() {
    local cpus="$1"
    local workload="$2"
    printf '\n===== affinity=%s workload=%s =====\n' "$cpus" "$workload"
    taskset -c "$cpus" "$PYTHON" "$SCRIPT" \
        --workload "$workload" --runs "$RUNS" --warmups "$WARMUPS"
}

# P-core topology on the tested host:
#   CPU 0/1 = SMT siblings on P-core 0
#   CPU 2/3 = SMT siblings on P-core 1
run_case 0-3 channel-mpsc-affinity-p-balanced-mpsc
run_case 0-3 channel-mpsc-affinity-p-balanced-generic
run_case 0-3 channel-mpsc-affinity-p-producers-together-mpsc
run_case 0-3 channel-mpsc-affinity-p-producers-together-generic

# E-core topology on the tested host: CPUs 4-13 are distinct E-cores.
run_case 4-13 channel-mpsc-affinity-e-distributed-mpsc
run_case 4-13 channel-mpsc-affinity-e-distributed-generic
