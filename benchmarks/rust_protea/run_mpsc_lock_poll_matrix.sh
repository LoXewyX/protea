#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$ROOT/benchmarks/rust_protea/run_benchmarks.py"
PYTHON="${PYTHON:-python}"
RUNS="${RUNS:-30}"
WARMUPS="${WARMUPS:-5}"
ROUNDS="${ROUNDS:-2}"
PAUSE_BUDGET="${PAUSE_BUDGET:-64}"
POLL_INTERVAL_VALUES_RAW="${POLL_INTERVAL_VALUES:-1 2 4 8 16 32 64}"
SHUFFLE_SEED="${SHUFFLE_SEED:-}"
OUTPUT_DIR="${OUTPUT_DIR:-$ROOT/benchmarks/rust_protea/mpsc-lock-poll-results}"
RUN_ID="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="${LOG_FILE:-$OUTPUT_DIR/mpsc-lock-poll-$RUN_ID.log}"
CSV_FILE="${CSV_FILE:-$OUTPUT_DIR/mpsc-lock-poll-$RUN_ID.csv}"
TMP_ROOT="$(mktemp -d -t protea-mpsc-lock-poll-XXXXXX)"
trap 'rm -rf "$TMP_ROOT"' EXIT

read -r -a POLL_INTERVAL_VALUES <<< "$POLL_INTERVAL_VALUES_RAW"

if [[ ! "$RUNS" =~ ^[0-9]+$ || "$RUNS" -lt 1 ||
      ! "$WARMUPS" =~ ^[0-9]+$ ||
      ! "$ROUNDS" =~ ^[0-9]+$ || "$ROUNDS" -lt 1 ||
      ! "$PAUSE_BUDGET" =~ ^[0-9]+$ ]]; then
    echo "RUNS/ROUNDS must be positive integers; WARMUPS/PAUSE_BUDGET must be non-negative integers" >&2
    exit 2
fi
if [[ "${#POLL_INTERVAL_VALUES[@]}" -eq 0 ]]; then
    echo "POLL_INTERVAL_VALUES must contain at least one integer" >&2
    exit 2
fi

declare -A SEEN_INTERVALS=()
for interval in "${POLL_INTERVAL_VALUES[@]}"; do
    if [[ ! "$interval" =~ ^[0-9]+$ ]] || (( interval < 1 )); then
        echo "Invalid poll interval: $interval (must be >= 1)" >&2
        exit 2
    fi
    if (( PAUSE_BUDGET > 0 && PAUSE_BUDGET % interval != 0 )); then
        echo "Poll interval $interval must divide PAUSE_BUDGET=$PAUSE_BUDGET" >&2
        exit 2
    fi
    if [[ -n "${SEEN_INTERVALS[$interval]:-}" ]]; then
        echo "Duplicate poll interval: $interval" >&2
        exit 2
    fi
    SEEN_INTERVALS[$interval]=1
done

mkdir -p "$OUTPUT_DIR"
: > "$LOG_FILE"
printf 'round,pause_budget,poll_interval,affinity,workload,rust_ms,protea_ms,ratio_of_medians,median_paired_ratio\n' > "$CSV_FILE"

prepare_variant() {
    local interval="$1"
    local variant="$TMP_ROOT/interval-${interval}"
    local lib_root="$variant/lib"
    local std="$lib_root/std"
    if [[ ! -d "$std" ]]; then
        mkdir -p "$lib_root"
        cp -a "$ROOT/stdlib/std" "$std"
        sed -i \
            -e "s/^%define MPSC_SEND_LOCK_PAUSES [0-9][0-9]*$/%define MPSC_SEND_LOCK_PAUSES $PAUSE_BUDGET/" \
            -e "s/^%define MPSC_SEND_LOCK_POLL_INTERVAL .*/%define MPSC_SEND_LOCK_POLL_INTERVAL $interval/" \
            "$std/channel.asm"
        grep -q "^%define MPSC_SEND_LOCK_PAUSES $PAUSE_BUDGET$" "$std/channel.asm" || {
            echo "Could not set MPSC_SEND_LOCK_PAUSES=$PAUSE_BUDGET" >&2; return 1;
        }
        grep -q "^%define MPSC_SEND_LOCK_POLL_INTERVAL $interval$" "$std/channel.asm" || {
            echo "Could not set MPSC_SEND_LOCK_POLL_INTERVAL=$interval" >&2; return 1;
        }
    fi
    printf '%s\n' "$lib_root"
}

run_case() {
    local round="$1" interval="$2" cpus="$3" workload="$4"
    local lib_root output rust_ms protea_ms ratio paired
    lib_root="$(prepare_variant "$interval")"
    printf '\n===== round=%s/%s pause_budget=%s poll_interval=%s send_full_spins=32 recv_empty_spins=32 affinity=%s workload=%s =====\n' \
        "$round" "$ROUNDS" "$PAUSE_BUDGET" "$interval" "$cpus" "$workload" | tee -a "$LOG_FILE"

    if output=$(taskset -c "$cpus" "$PYTHON" "$SCRIPT" \
        --workload "$workload" --runs "$RUNS" --warmups "$WARMUPS" \
        --std-path "$lib_root" 2>&1); then
        printf '%s\n' "$output" | tee -a "$LOG_FILE"
    else
        local status=$?
        printf '%s\n' "$output" | tee -a "$LOG_FILE" >&2
        echo "Benchmark failed (round=$round, poll_interval=$interval, workload=$workload)" >&2
        return "$status"
    fi

    rust_ms="$(awk '/^Timed workload/ {section=1; next} /^Whole-process/ {section=0} section && $1=="Rust" && $2=="median" {print $3; exit}' <<< "$output")"
    protea_ms="$(awk '/^Timed workload/ {section=1; next} /^Whole-process/ {section=0} section && $1=="Protea" && $2=="median" {print $3; exit}' <<< "$output")"
    ratio="$(sed -n 's/^Ratio of medians: \([0-9.][0-9.]*\)x.*/\1/p' <<< "$output" | head -n 1)"
    paired="$(sed -n 's/^Median paired ratio: \([0-9.][0-9.]*\)x.*/\1/p' <<< "$output" | head -n 1)"
    if [[ -z "$rust_ms" || -z "$protea_ms" || -z "$ratio" || -z "$paired" ]]; then
        echo "Could not extract medians/ratios; see $LOG_FILE" >&2
        return 1
    fi
    printf '%s,%s,%s,%s,%s,%s,%s,%s,%s\n' \
        "$round" "$PAUSE_BUDGET" "$interval" "$cpus" "$workload" \
        "$rust_ms" "$protea_ms" "$ratio" "$paired" >> "$CSV_FILE"
}

make_jobs() {
    local round="$1"
    shift
    "$PYTHON" - "$round" "$SHUFFLE_SEED" "$@" <<'PY'
import random
import sys
round_index = int(sys.argv[1])
seed_text = sys.argv[2]
intervals = sys.argv[3:]
jobs = []
for interval in intervals:
    jobs.append((interval, "0-3", "channel-mpsc-affinity-p-producers-together-mpsc"))
    jobs.append((interval, "4-13", "channel-mpsc-affinity-e-distributed-mpsc"))
seed = (int(seed_text) + round_index) if seed_text else None
random.Random(seed).shuffle(jobs)
for job in jobs:
    print("\t".join(job))
PY
}

printf 'MPSC producer-lock poll-interval matrix\n' | tee -a "$LOG_FILE"
printf 'Runs=%s Warmups=%s Rounds=%s PauseBudget=%s PollIntervals=%s\n' \
    "$RUNS" "$WARMUPS" "$ROUNDS" "$PAUSE_BUDGET" "${POLL_INTERVAL_VALUES[*]}" | tee -a "$LOG_FILE"
printf 'Queue-full spins=32; receive-empty spins=32\n' | tee -a "$LOG_FILE"
printf 'CSV: %s\nLog: %s\n' "$CSV_FILE" "$LOG_FILE" | tee -a "$LOG_FILE"

for ((round=1; round<=ROUNDS; round++)); do
    mapfile -t JOBS < <(make_jobs "$round" "${POLL_INTERVAL_VALUES[@]}")
    for job in "${JOBS[@]}"; do
        IFS=$'\t' read -r interval cpus workload <<< "$job"
        run_case "$round" "$interval" "$cpus" "$workload"
    done
done

"$PYTHON" - "$CSV_FILE" <<'PY' | tee -a "$LOG_FILE"
import csv
import statistics
import sys
from collections import defaultdict
rows = defaultdict(list)
with open(sys.argv[1], newline="", encoding="utf-8") as source:
    for row in csv.DictReader(source):
        rows[(row["poll_interval"], row["affinity"])].append(float(row["ratio_of_medians"]))
print("\nMedian ratio across randomized rounds (Protea/Rust; lower is better):")
print(f"{'poll':>6} {'placement':>12} {'median ratio':>14} {'rounds':>8}")
for (interval, affinity), ratios in sorted(rows.items(), key=lambda item: (int(item[0][0]), item[0][1])):
    placement = "P-core" if affinity == "0-3" else "E-core"
    print(f"{interval:>6} {placement:>12} {statistics.median(ratios):>14.3f}x {len(ratios):>8}")
PY

printf '\nCompleted. Raw results: %s\nFull log: %s\n' "$CSV_FILE" "$LOG_FILE" | tee -a "$LOG_FILE"
