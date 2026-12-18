#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$ROOT/benchmarks/rust_protea/run_benchmarks.py"
PYTHON="${PYTHON:-python}"
RUNS="${RUNS:-30}"
WARMUPS="${WARMUPS:-5}"
ROUNDS="${ROUNDS:-2}"
PAUSE_VALUES_RAW="${PAUSE_VALUES:-1 2 4 8 16 32 48 64 96 128}"
SHUFFLE_SEED="${SHUFFLE_SEED:-}"
OUTPUT_DIR="${OUTPUT_DIR:-$ROOT/benchmarks/rust_protea/mpsc-lock-results}"
RUN_ID="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="${LOG_FILE:-$OUTPUT_DIR/mpsc-lock-matrix-$RUN_ID.log}"
CSV_FILE="${CSV_FILE:-$OUTPUT_DIR/mpsc-lock-matrix-$RUN_ID.csv}"
TMP_ROOT="$(mktemp -d -t protea-mpsc-lock-XXXXXX)"
trap 'rm -rf "$TMP_ROOT"' EXIT

read -r -a PAUSE_VALUES <<< "$PAUSE_VALUES_RAW"

if [[ "$RUNS" -lt 1 || "$WARMUPS" -lt 0 || "$ROUNDS" -lt 1 ]]; then
    echo "RUNS must be >= 1, WARMUPS >= 0 and ROUNDS >= 1" >&2
    exit 2
fi
if [[ "${#PAUSE_VALUES[@]}" -eq 0 ]]; then
    echo "PAUSE_VALUES must contain at least one integer" >&2
    exit 2
fi

# Validate values and reject duplicates: duplicate settings waste a full run
# and make the summary misleading.
declare -A SEEN_PAUSES=()
for pauses in "${PAUSE_VALUES[@]}"; do
    if [[ ! "$pauses" =~ ^[0-9]+$ ]]; then
        echo "Invalid PAUSE_VALUES entry: $pauses" >&2
        exit 2
    fi
    if [[ -n "${SEEN_PAUSES[$pauses]:-}" ]]; then
        echo "Duplicate PAUSE_VALUES entry: $pauses" >&2
        exit 2
    fi
    SEEN_PAUSES[$pauses]=1
done

mkdir -p "$OUTPUT_DIR"
: > "$LOG_FILE"
printf 'round,pauses,affinity,workload,rust_ms,protea_ms,ratio_of_medians,median_paired_ratio\n' > "$CSV_FILE"

# One isolated stdlib copy per pause budget. The only altered source line is
# MPSC_SEND_LOCK_PAUSES; queue-full and receive-empty budgets remain at 32.
prepare_variant() {
    local pauses="$1"
    local variant="$TMP_ROOT/pauses-${pauses}"
    local lib_root="$variant/lib"
    local std="$lib_root/std"
    if [[ ! -d "$std" ]]; then
        mkdir -p "$lib_root"
        cp -a "$ROOT/stdlib/std" "$std"
        if ! sed -i \
            -e "s/^%define MPSC_SEND_LOCK_PAUSES [0-9][0-9]*$/%define MPSC_SEND_LOCK_PAUSES $pauses/" \
            "$std/channel.asm"; then
            echo "Could not set MPSC_SEND_LOCK_PAUSES=$pauses" >&2
            return 1
        fi
        if ! grep -q "^%define MPSC_SEND_LOCK_PAUSES $pauses$" "$std/channel.asm"; then
            echo "MPSC_SEND_LOCK_PAUSES definition not found after patching" >&2
            return 1
        fi
    fi
    printf '%s\n' "$lib_root"
}

run_case() {
    local round="$1" pauses="$2" cpus="$3" workload="$4"
    local lib_root output rust_ms protea_ms ratio paired
    lib_root="$(prepare_variant "$pauses")"

    printf '\n===== round=%s/%s MPSC_SEND_LOCK_PAUSES=%s send_full_spins=32 recv_empty_spins=32 affinity=%s workload=%s =====\n' \
        "$round" "$ROUNDS" "$pauses" "$cpus" "$workload" | tee -a "$LOG_FILE"

    if output=$(taskset -c "$cpus" "$PYTHON" "$SCRIPT" \
        --workload "$workload" \
        --runs "$RUNS" --warmups "$WARMUPS" \
        --std-path "$lib_root" 2>&1); then
        printf '%s\n' "$output" | tee -a "$LOG_FILE"
    else
        local status=$?
        printf '%s\n' "$output" | tee -a "$LOG_FILE" >&2
        echo "Benchmark failed (round=$round, pauses=$pauses, workload=$workload)" >&2
        return "$status"
    fi

    rust_ms="$(awk '/^Timed workload/ {section=1; next} /^Whole-process/ {section=0} section && $1=="Rust" && $2=="median" {print $3; exit}' <<< "$output")"
    protea_ms="$(awk '/^Timed workload/ {section=1; next} /^Whole-process/ {section=0} section && $1=="Protea" && $2=="median" {print $3; exit}' <<< "$output")"
    ratio="$(sed -n 's/^Ratio of medians: \([0-9.][0-9.]*\)x.*/\1/p' <<< "$output" | head -n 1)"
    paired="$(sed -n 's/^Median paired ratio: \([0-9.][0-9.]*\)x.*/\1/p' <<< "$output" | head -n 1)"

    if [[ -z "$rust_ms" || -z "$protea_ms" || -z "$ratio" || -z "$paired" ]]; then
        echo "Could not extract benchmark medians/ratios; see $LOG_FILE" >&2
        return 1
    fi
    printf '%s,%s,%s,%s,%s,%s,%s,%s\n' \
        "$round" "$pauses" "$cpus" "$workload" \
        "$rust_ms" "$protea_ms" "$ratio" "$paired" >> "$CSV_FILE"
}

# Shuffle the complete set of (pause, affinity) jobs every round so no pause
# value consistently benefits from cooler/less-loaded early-run conditions.
# SHUFFLE_SEED makes the ordering reproducible when set to an integer.
make_jobs() {
    local round="$1"
    shift
    "$PYTHON" - "$round" "$SHUFFLE_SEED" "$@" <<'PY'
import random
import sys

round_index = int(sys.argv[1])
seed_text = sys.argv[2]
pauses = sys.argv[3:]
jobs = []
for value in pauses:
    jobs.append((value, "0-3", "channel-mpsc-affinity-p-producers-together-mpsc"))
    jobs.append((value, "4-13", "channel-mpsc-affinity-e-distributed-mpsc"))
seed = (int(seed_text) + round_index) if seed_text else None
random.Random(seed).shuffle(jobs)
for job in jobs:
    print("\t".join(job))
PY
}

printf 'MPSC producer-lock backoff matrix\n' | tee -a "$LOG_FILE"
printf 'Runs=%s Warmups=%s Rounds=%s Values=%s\n' \
    "$RUNS" "$WARMUPS" "$ROUNDS" "${PAUSE_VALUES[*]}" | tee -a "$LOG_FILE"
printf 'Queue-full spins=32; receive-empty spins=32\n' | tee -a "$LOG_FILE"
printf 'CSV: %s\nLog: %s\n' "$CSV_FILE" "$LOG_FILE" | tee -a "$LOG_FILE"

for ((round=1; round<=ROUNDS; round++)); do
    mapfile -t JOBS < <(make_jobs "$round" "${PAUSE_VALUES[@]}")
    for job in "${JOBS[@]}"; do
        IFS=$'\t' read -r pauses cpus workload <<< "$job"
        run_case "$round" "$pauses" "$cpus" "$workload"
    done
done

# Summarize ratios across shuffled rounds for each pause/placement. Lower is
# better; 1.0 means parity with Rust. Keep each raw round in the CSV above.
"$PYTHON" - "$CSV_FILE" <<'PY' | tee -a "$LOG_FILE"
import csv
import statistics
import sys
from collections import defaultdict

rows = defaultdict(list)
with open(sys.argv[1], newline="", encoding="utf-8") as source:
    for row in csv.DictReader(source):
        key = (row["pauses"], row["affinity"])
        rows[key].append(float(row["ratio_of_medians"]))

print("\nMedian ratio across randomized rounds (Protea/Rust; lower is better):")
print(f"{'PAUSE':>6} {'placement':>12} {'median ratio':>14} {'rounds':>8}")
for (pauses, affinity), ratios in sorted(rows.items(), key=lambda item: (int(item[0][0]), item[0][1])):
    placement = "P-core" if affinity == "0-3" else "E-core"
    print(f"{pauses:>6} {placement:>12} {statistics.median(ratios):>14.3f}x {len(ratios):>8}")
PY

printf '\nCompleted. Raw results: %s\nFull log: %s\n' "$CSV_FILE" "$LOG_FILE" | tee -a "$LOG_FILE"
