#!/usr/bin/env bash
# Build the libm interop benchmark.
#
# 1. `proteac` cannot link libm (its final `ld` has no -lm/-lc), so the shim is
#    compiled to GNU assembly and the program is linked by link.py.
# 2. `-fno-pie -fno-stack-protector` keep the generated assembly free of
#    relocations the lean link cannot resolve.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)

cc -S -O2 -fno-pie -fno-stack-protector "$here/helper.c" -o "$here/helper.s"
"$root/.venv/bin/python" "$here/link.py" "$here/benchmark.p" /tmp/interop_math_bench
