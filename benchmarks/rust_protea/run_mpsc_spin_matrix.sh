#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$ROOT/benchmarks/rust_protea/run_benchmarks.py"
PYTHON="${PYTHON:-python}"
RUNS="${RUNS:-15}"
WARMUPS="${WARMUPS:-3}"
TMP_ROOT="$(mktemp -d -t protea-mpsc-spin-XXXXXX)"
trap 'rm -rf "$TMP_ROOT"' EXIT

# Producer/consumer spin budgets are independently overridden in a private
# copy of stdlib/std. The project checkout is never modified by this script.
run_case() {
    local send_spins="$1" recv_spins="$2" cpus="$3" workload="$4"
    local variant="$TMP_ROOT/send-${send_spins}-recv-${recv_spins}"
    local lib_root="$variant/lib"
    local std="$lib_root/std"
    mkdir -p "$variant"
    if [[ ! -d "$std" ]]; then
        mkdir -p "$lib_root"
        cp -a "$ROOT/stdlib/std" "$std"
        sed -i \
            -e "s/^%define MPSC_SEND_ADAPTIVE_SPINS [0-9][0-9]*$/%define MPSC_SEND_ADAPTIVE_SPINS $send_spins/" \
            -e "s/^%define MPSC_RECV_ADAPTIVE_SPINS [0-9][0-9]*$/%define MPSC_RECV_ADAPTIVE_SPINS $recv_spins/" \
            "$std/channel.asm"
    fi
    printf '\n===== send_spins=%s recv_spins=%s affinity=%s workload=%s =====\n' \
        "$send_spins" "$recv_spins" "$cpus" "$workload"
    taskset -c "$cpus" "$PYTHON" "$SCRIPT" \
        --workload "$workload" \
        --runs "$RUNS" --warmups "$WARMUPS" \
        --std-path "$lib_root"
}

# P-core case with producers sharing one physical P-core and consumer on the
# second P-core. This was the best/most stable Protea topology in the first sweep.
# E-core case distributes producer and consumer over distinct E-cores.
# Budgets include no-spin, short-spin, current default, and longer-spin controls.
for budget in 0 8 32 128; do
    run_case "$budget" "$budget" 0-3 \
        channel-mpsc-affinity-p-producers-together-mpsc
    run_case "$budget" "$budget" 4-13 \
        channel-mpsc-affinity-e-distributed-mpsc
done

# Hold receive spinning at 32 and vary only producer spinning, then vice versa.
# This separates time spent contending for SEND from time spent waiting for data.
for send_budget in 0 8 128; do
    run_case "$send_budget" 32 0-3 \
        channel-mpsc-affinity-p-producers-together-mpsc
done
for recv_budget in 0 8 128; do
    run_case 32 "$recv_budget" 0-3 \
        channel-mpsc-affinity-p-producers-together-mpsc
done

# Measure asymmetric budgets on E-cores as well; the P-core winner (32/8)
# must not be assumed to generalize to the slower core type.
for pair in "0 8" "8 0" "8 32" "32 8" "32 128" "128 8"; do
    read -r send_budget recv_budget <<< "$pair"
    run_case "$send_budget" "$recv_budget" 4-13 \
        channel-mpsc-affinity-e-distributed-mpsc
done
