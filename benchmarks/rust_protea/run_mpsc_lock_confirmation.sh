#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# Focus the follow-up on the P-core and E-core candidates identified by the
# first randomized matrix. Five settings x two placements x four rounds gives
# the same number of benchmark cases as the ten-setting/two-round matrix,
# while doubling replication per candidate.
export RUNS="${RUNS:-30}"
export WARMUPS="${WARMUPS:-5}"
export ROUNDS="${ROUNDS:-4}"
export PAUSE_VALUES="${PAUSE_VALUES:-2 8 32 64 128}"

exec bash "$SCRIPT_DIR/run_mpsc_lock_matrix.sh" "$@"
