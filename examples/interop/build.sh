#!/usr/bin/env bash
# Export Rust, C, and C++ to GNU Assembly, then build and run the demo.
#
# Protea links with `ld` and accepts `.asm`/`.s`/`.S` imports only: there is no
# flag for prebuilt `.o` archives or `.a` libraries, so the integration path for
# every language is "compile it to assembly first".
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
NATIVE="$HERE/native"
PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
if [ ! -x "$PYTHON" ]; then
    PYTHON=python3
fi

mkdir -p "$NATIVE"

# Rust: `no_std`, no allocator, panic=abort. Emitting assembly keeps the crate
# linkable by the Protea driver, which does not add the Rust runtime.
# Preprocess Protea-style `@` attributes into Rust `#[...]` attributes.
"$PYTHON" - "$HERE/rust/src/lib.rs" "$NATIVE/interop_rust.rs" <<'PY'
import sys
src, dst = sys.argv[1], sys.argv[2]
lines = open(src, encoding="utf-8").read().splitlines(keepends=True)
out = []
for line in lines:
    stripped = line.lstrip()
    if stripped.startswith("@"):
        indent = line[:len(line) - len(stripped)]
        newline = "\n" if line.endswith("\n") else ""
        body = stripped.rstrip("\n").rstrip()
        out.append(f"{indent}#[{body[1:]}]{newline}")
    else:
        out.append(line)
open(dst, "w", encoding="utf-8").write("".join(out))
PY
rustc --edition 2021 --crate-type=lib -C opt-level=3 -C panic=abort \
    --emit asm -o "$NATIVE/interop_rust.s" "$NATIVE/interop_rust.rs"
# rustc 1.100 emits `.prefalign`, which the GNU assembler in binutils 2.43
# rejects; `.p2align` is the equivalent alignment directive.
sed -i -E 's/^[[:space:]]*\.prefalign[[:space:]]+([0-9]+).*$/\t.p2align \1/' \
    "$NATIVE/interop_rust.s"

# C and C++: -S stops at assembly. -fno-pie keeps the code position-independent
# free; C++ also drops exceptions and RTTI so no libstdc++ runtime is needed.
cc -S -O2 -fno-pie -fno-stack-protector \
    "$HERE/c/helper.c" -o "$NATIVE/interop_c.s"
c++ -S -O2 -fno-pie -fno-stack-protector -fno-exceptions -fno-rtti \
    "$HERE/cpp/helper.cpp" -o "$NATIVE/interop_cpp.s"

"$PYTHON" "$ROOT/proteac.py" "$HERE/interop.p" -O2 -o "$HERE/interop"
"$HERE/interop"
