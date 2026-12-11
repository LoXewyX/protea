from __future__ import annotations

from . import (
    aggregates,
    allocation,
    calls,
    cleanup,
    concurrency,
    expressions,
    intrinsic_ops,
    loops,
    pressure,
    statements,
    support,
    vector,
    xmm,
)
from .aggregates import AggregatesMixin
from .allocation import AllocationMixin
from .calls import CallsMixin
from .cleanup import CleanupMixin
from .concurrency import ConcurrencyMixin
from .expressions import ExpressionsMixin
from .intrinsic_ops import IntrinsicOpsMixin
from .loops import LoopsMixin
from .pressure import PressureMixin
from .statements import StatementsMixin
from .support import SupportMixin
from .vector import VectorMixin
from .xmm import XmmMixin


class FunctionCompiler(
    SupportMixin,
    AllocationMixin,
    PressureMixin,
    XmmMixin,
    CallsMixin,
    StatementsMixin,
    LoopsMixin,
    ConcurrencyMixin,
    CleanupMixin,
    VectorMixin,
    IntrinsicOpsMixin,
    AggregatesMixin,
    ExpressionsMixin,
):
    ARG_REGS = ["rdi", "rsi", "rdx", "rcx", "r8", "r9"]
    FLOAT_ARG_REGS = [f"xmm{index}" for index in range(8)]
    ARG_LOW_REGS = ["dil", "sil", "dl", "cl", "r8b", "r9b"]
    ARG_DWORD_REGS = ["edi", "esi", "edx", "ecx", "r8d", "r9d"]
    ARG_WORD_REGS = ["di", "si", "dx", "cx", "r8w", "r9w"]
    REG_PARTS = {
        "rax": ("al", "ax", "eax"),
        "rbx": ("bl", "bx", "ebx"),
        "rcx": ("cl", "cx", "ecx"),
        "rdx": ("dl", "dx", "edx"),
        "rsi": ("sil", "si", "esi"),
        "rdi": ("dil", "di", "edi"),
        "r8": ("r8b", "r8w", "r8d"),
        "r9": ("r9b", "r9w", "r9d"),
        "r10": ("r10b", "r10w", "r10d"),
        "r11": ("r11b", "r11w", "r11d"),
        "r12": ("r12b", "r12w", "r12d"),
        "r13": ("r13b", "r13w", "r13d"),
        "r14": ("r14b", "r14w", "r14d"),
        "r15": ("r15b", "r15w", "r15d"),
    }


# Methods in the mixin modules call static helpers as
# ``FunctionCompiler._helper(...)``, so publish the assembled class in each
# mixin module once it exists.
for _mixin_module in (
    support,
    allocation,
    pressure,
    xmm,
    calls,
    statements,
    loops,
    concurrency,
    cleanup,
    vector,
    intrinsic_ops,
    aggregates,
    expressions,
):
    _mixin_module.FunctionCompiler = FunctionCompiler
