#!/usr/bin/env bash
# Call a Cargo crate (serde + serde_json) from Protea.
#
# Protea links with `ld` and accepts assembly imports only, so the crate is
# exported as a single fat-LTO `.s` file. With `lto = "fat"` that file already
# contains the crate, serde, serde_json, core, and alloc. The remaining
# external symbols are the compiler-generated mem* routines, which are appended
# below; the crate itself supplies the allocator and panic handler.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
if [ ! -x "$PYTHON" ]; then
    PYTHON=python3
fi
OUT="$HERE/native"
mkdir -p "$OUT"

(cd "$HERE" && cargo rustc --release -- --emit asm)

ASM="$(find "$HERE/target/release" -name '*.s' -printf '%s %p\n' \
    | sort -nr | head -n 1 | cut -d' ' -f2-)"
if [ -z "$ASM" ]; then
    echo "cargo did not emit assembly" >&2
    exit 1
fi

# Strip the DWARF line-table directives binutils' `as` rejects (`.file`/`.loc`)
# and rewrite `.prefalign`, which rustc 1.100 emits but gas 2.43 does not know.
python3 - "$ASM" "$OUT/serde_probe.s" <<'PY'
import sys
from pathlib import Path

source, target = Path(sys.argv[1]), Path(sys.argv[2])
kept: list[str] = []
for line in source.read_text().splitlines(keepends=True):
    stripped = line.lstrip()
    if stripped.startswith((".file", ".loc")):
        continue
    if stripped.startswith(".prefalign"):
        line = f"\t.p2align {stripped.split()[1]}\n"
    kept.append(line)
target.write_text("".join(kept))
PY

# Compiler-generated calls that libc would normally provide. The imported
# assembly defines these symbols, so `ld` resolves them without a C runtime.
cat >> "$OUT/serde_probe.s" <<'EOF'

	.text
	.globl memcpy
	.type memcpy,@function
memcpy:
	movq %rdi, %rax
	testq %rdx, %rdx
	je 1f
0:	movb (%rsi), %cl
	movb %cl, (%rdi)
	incq %rsi
	incq %rdi
	decq %rdx
	jne 0b
1:	ret
	.size memcpy, .-memcpy

	.globl memset
	.type memset,@function
memset:
	movq %rdi, %rax
	testq %rdx, %rdx
	je 3f
0:	movb %sil, (%rdi)
	incq %rdi
	decq %rdx
	jne 0b
3:	ret
	.size memset, .-memset

	.globl memmove
	.type memmove,@function
memmove:
	movq %rdi, %rax
	cmpq %rsi, %rdi
	jbe memcpy
	leaq -1(%rsi,%rdx), %rsi
	leaq -1(%rdi,%rdx), %rdi
	testq %rdx, %rdx
	je 5f
0:	movb (%rsi), %cl
	movb %cl, (%rdi)
	decq %rsi
	decq %rdi
	decq %rdx
	jne 0b
5:	ret
	.size memmove, .-memmove

	.globl bcmp
	.type bcmp,@function
bcmp:
	testq %rdx, %rdx
	je 7f
0:	movzbl (%rdi), %eax
	movzbl (%rsi), %ecx
	cmpl %ecx, %eax
	jne 8f
	incq %rdi
	incq %rsi
	decq %rdx
	jne 0b
7:	xorl %eax, %eax
	ret
8:	movl $1, %eax
	ret
	.size bcmp, .-bcmp
EOF

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cat > "$TMP/probe.p" <<EOF
use std::io;
use "$OUT/serde_probe.s" {
    extern "C" fn serde_probe_sum(data: *u8, length: i64) -> i64;
}

// {"a":20,"b":22} as a Protea-owned byte buffer, parsed by serde_json.
#[unsafe]
fn main() {
    var json: u8[15] = [123, 34, 97, 34, 58, 50, 48, 44, 34, 98, 34, 58, 50, 50, 125];
    let sum: i64 = serde_probe::serde_probe_sum(&raw json[0], 15);
    io::println("serde_json pair sum = ", sum);
}
EOF

# --heap: the crate's allocator maps pages, which the heap-free profile rejects.
"$PYTHON" "$ROOT/proteac.py" "$TMP/probe.p" --heap -O2 -o "$TMP/probe"
"$TMP/probe"
