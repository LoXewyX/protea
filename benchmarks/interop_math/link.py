#!/usr/bin/env python3
"""Link a Protea program against a C library the driver cannot add itself.

`proteac` ends with `ld --gc-sections -o out *.o`: no `-lm`, no `-lc`, no
dynamic linker. A shim that calls into libm therefore fails to link with
"referencia a `sin' sin definir". This script does what `proteac` does (compile
to assembly, assemble every import, then link) and adds the libraries by hand.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from protea.driver import compile_source, split_asm_sections  # noqa: E402


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: link.py <source.p> <output>", file=sys.stderr)
        return 2
    source = Path(sys.argv[1]).resolve()
    output = Path(sys.argv[2]).resolve()

    asm_text, imports, _ir = compile_source(source, optimize_level=2)
    with tempfile.TemporaryDirectory(prefix="protea-interop-") as temp:
        tempdir = Path(temp)
        program = tempdir / "program.asm"
        program.write_text(split_asm_sections(asm_text), encoding="utf-8")
        objects = []
        subprocess.run(["nasm", "-f", "elf64", str(program), "-o", str(tempdir / "program.o")], check=True)
        objects.append(str(tempdir / "program.o"))
        cc = shutil.which("cc") or shutil.which("gcc")
        for index, imported in enumerate(imports):
            obj = tempdir / f"import_{index}.o"
            if imported.suffix == ".asm":
                split_path = tempdir / f"import_{index}.asm"
                split_path.write_text(split_asm_sections(imported.read_text(encoding="utf-8")), encoding="utf-8")
                subprocess.run(["nasm", "-f", "elf64", str(split_path), "-o", str(obj)], check=True)
            else:
                subprocess.run([cc, "-c", str(imported), "-o", str(obj)], check=True)
            objects.append(str(obj))
        subprocess.run(
            [
                "ld",
                "--gc-sections",
                "-dynamic-linker",
                "/lib64/ld-linux-x86-64.so.2",
                "-o",
                str(output),
                *objects,
                "-lm",
                "-lc",
            ],
            check=True,
        )
    print(f"Linked {output} against libm")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
