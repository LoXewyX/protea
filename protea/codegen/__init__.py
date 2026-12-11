"""x86-64 NASM backend.

The former single-module backend is split by responsibility: ``common`` holds
shared constants and display helpers, ``assembly`` the line-level peephole
pipeline, ``compiler`` the program-level assembler, and ``function`` assembles
``FunctionCompiler`` from one mixin per lowering area (support, allocation,
pressure, xmm, calls, statements, loops, concurrency, cleanup, vector,
intrinsic_ops, aggregates, expressions). This module re-exports the public API
so callers keep importing from ``protea.codegen``.
"""

from __future__ import annotations

from .assembly import (
    _instruction_registers as _instruction_registers,
)
from .assembly import (
    align_function_entries,
    drop_unused_frames,
    eliminate_redundant_xmm_parking,
    fold_dead_copy_xor,
    peephole_assembly,
)
from .common import (
    is_aggregate_return,
    signed_division_magic,
    struct_display_strings,
    struct_display_symbols,
)
from .compiler import Compiler
from .function import FunctionCompiler

__all__ = [
    "Compiler",
    "FunctionCompiler",
    "align_function_entries",
    "drop_unused_frames",
    "eliminate_redundant_xmm_parking",
    "fold_dead_copy_xor",
    "is_aggregate_return",
    "peephole_assembly",
    "signed_division_magic",
    "struct_display_strings",
    "struct_display_symbols",
]
