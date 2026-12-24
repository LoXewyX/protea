from __future__ import annotations

import atexit
import contextlib
import functools
import os
import re
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
from typing import (
    Any,
)

from .. import accel


def _loop_has_break(statements: list[dict[str, Any]]) -> bool:
    for st in statements:
        kind = st.get("kind")
        if kind == "break":
            return True
        if kind in ("while", "for", "for_in"):
            continue
        if kind == "if" and (_loop_has_break(st["yes"]) or _loop_has_break(st["no"])):
            return True
        if kind == "block" and _loop_has_break(st["body"]):
            return True
    return False


def _block_terminates(statements: list[dict[str, Any]]) -> bool:
    if not statements:
        return False
    last = statements[-1]
    if last["kind"] in ("tail", "ret"):
        return True
    if last["kind"] == "block":
        return _block_terminates(last["body"])
    if last["kind"] == "if" and last["no"]:
        return _block_terminates(last["yes"]) and _block_terminates(last["no"])
    if last["kind"] == "while" and last["cond"].get("kind") == "bool" and last["cond"].get("value"):
        return not _loop_has_break(last["body"])
    if last["kind"] == "for" and last["cond"].get("kind") == "bool" and last["cond"].get("value"):
        return not _loop_has_break(last["body"])
    return False


_PEEPHOLE_GPRS = {
    "rax",
    "rbx",
    "rcx",
    "rdx",
    "rsi",
    "rdi",
    "rbp",
    "rsp",
    "r8",
    "r9",
    "r10",
    "r11",
    "r12",
    "r13",
    "r14",
    "r15",
}


_INVERTED_JCC = {
    "je": "jne",
    "jz": "jnz",
    "jne": "je",
    "jnz": "jz",
    "jl": "jge",
    "jle": "jg",
    "jg": "jle",
    "jge": "jl",
    "jb": "jae",
    "jbe": "ja",
    "ja": "jbe",
    "jae": "jb",
    "js": "jns",
    "jns": "js",
}


@functools.lru_cache(maxsize=131072)
def _split_assembly_cached(line: str) -> tuple[str, tuple[str, ...]] | None:
    """Split one NASM line, memoised: peepholes re-parse the same lines often."""
    body = line.strip()
    if not body or body.endswith(":") or body.startswith(";"):
        return None
    parts = body.split(None, 1)
    mnemonic = parts[0].lower()
    operands = tuple(operand.strip().lower() for operand in parts[1].split(",")) if len(parts) > 1 else ()
    return mnemonic, operands


def _split_assembly(line: str) -> tuple[str, list[str]] | None:
    """Split one NASM line into its mnemonic and comma-separated operands."""
    cached = _split_assembly_cached(line)
    if cached is None:
        return None
    return cached[0], list(cached[1])


_FLAG_WRITING_MNEMONICS = frozenset(
    [
        "add",
        "sub",
        "cmp",
        "test",
        "and",
        "or",
        "xor",
        "inc",
        "dec",
        "neg",
        "imul",
        "mul",
        "idiv",
        "div",
        "shl",
        "shr",
        "sar",
        "sal",
        "adc",
        "sbb",
        "rol",
        "ror",
        "rcl",
        "rcr",
        "bt",
        "bts",
        "btr",
        "btc",
        "popcnt",
        "lzcnt",
        "tzcnt",
    ]
)


def _fuse_tail_loop_backedges(text: str) -> str:
    """Reuse a decrement's flags in the test a self-tail loop re-enters.

    A self-tail call is lowered to a loop whose body starts with the base-case
    test. Every back edge decrements a parameter and jumps to that test, so the
    loop pays a compare (and keeps it in the critical path) on every iteration.
    ``lea REG, [REG - 1] / jmp BODY`` can set the flags itself, and the body's
    ``cmp REG, 0 / je`` can be skipped on that path when the next instruction
    overwrites the flags, which removes the compare from the hot path.
    """
    lines = text.splitlines()
    labels: dict[str, int] = {}
    for index, line in enumerate(lines):
        if ":" not in line or line.startswith(";"):
            continue
        stripped = line.strip()
        if stripped.endswith(":"):
            labels.setdefault(stripped[:-1], index)

    pending: list[tuple[int, int, int, str, str, str]] = []
    tail_jump_re = re.compile(r"\s*jmp\s+(\S+)\s*")
    branch_target_re = re.compile(r"\s*j(?:e|z)\s+(\S+)\s*")
    for jump_index, line in enumerate(lines):
        if "jmp" not in line:
            continue
        match = tail_jump_re.fullmatch(line)
        if match is None:
            continue
        label_index = labels.get(match.group(1))
        if label_index is None or label_index >= jump_index:
            continue
        block = []
        for offset in (1, 2, 3):
            if label_index + offset >= len(lines):
                break
            parsed = _split_assembly(lines[label_index + offset])
            if parsed is None:
                break
            block.append(parsed)
        if len(block) != 3:
            continue
        (compare_mnemonic, compare_operands), (branch_mnemonic, branch_operands), (after_mnemonic, _) = block
        branch_target = branch_target_re.fullmatch(lines[label_index + 2])
        if (
            compare_mnemonic != "cmp"
            or len(compare_operands) != 2
            or compare_operands[1] != "0"
            or branch_mnemonic not in ("je", "jz")
            or len(branch_operands) != 1
            or branch_target is None
            or after_mnemonic not in _FLAG_WRITING_MNEMONICS
        ):
            continue
        register = compare_operands[0]
        if register not in _PEEPHOLE_GPRS:
            continue
        # Only neutral MOVs may sit between the flag-setting update and the
        # jump; any other instruction could observe or replace the flags.
        update_index = None
        for candidate in range(jump_index - 1, max(jump_index - 5, label_index), -1):
            parsed = _split_assembly(lines[candidate])
            if parsed is None:
                break
            mnemonic, operands = parsed
            if mnemonic == "mov":
                if len(operands) != 2 or register in operands[0]:
                    break
                continue
            if mnemonic == "lea" and operands == [register, f"[{register} - 1]"]:
                update_index = candidate
                break
            if mnemonic in ("dec", "sub") and operands and operands[0] == register:
                update_index = candidate
                break
            break
        if update_index is None:
            continue
        pending.append(
            (
                update_index,
                jump_index,
                label_index,
                register,
                branch_target.group(1),
                match.group(1),
            )
        )

    if not pending:
        return text

    # Replacements first: they do not change line numbers. Then insert the
    # skip labels bottom-up, which leaves the earlier indices valid.
    insertions: dict[int, str] = {}
    for update_index, jump_index, label_index, register, target, body_target in pending:
        # Local labels keep NASM's `enclosing_function.label` scoping. Naming it
        # after the body label makes every back edge to the same body share one
        # skip label, and keeps different bodies in the same function distinct.
        after_label = f"{body_target}_after_test"
        lines[update_index] = f"    sub {register}, 1"
        lines[jump_index] = f"    je {target}\n    jmp {after_label}"
        insertions[label_index + 3] = f"{after_label}:"
    for position, label_line in sorted(insertions.items(), reverse=True):
        lines.insert(position, label_line)
    return "\n".join(lines) + "\n"


def _reads_register(operand: str, register: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){register}(?![a-z0-9])", operand) is not None


_HIGH_XMM_RE = re.compile(r"\b(?:x|y)mm(?:8|9|1[0-5])\b")


_FUNCTION_ENTRY_RE = re.compile(r"^[A-Za-z_][\w.$]*:\s*$")


_CALL_RE = re.compile(r"^\s*call\s+([\w.$]+)\s*$")


_TAIL_JUMP_RE = re.compile(r"^\s*jmp\s+([\w.$]+)\s*$")


_PARK_TO_GPR_RE = re.compile(r"^\s*movq\s+(r(?:bx|1[2-5])),\s*(xmm(?:8|9|1[0-5]))\s*$")


_PARK_TO_SLOT_RE = re.compile(r"^\s*movsd\s+(qword\s*\[rbp\s*-\s*\d+\]),\s*(xmm(?:8|9|1[0-5]))\s*$")


_RESTORE_FROM_GPR_RE = re.compile(r"^\s*movq\s+(xmm(?:8|9|1[0-5])),\s*(r(?:bx|1[2-5]))\s*$")


_RESTORE_FROM_SLOT_RE = re.compile(r"^\s*movsd\s+(xmm(?:8|9|1[0-5])),\s*(qword\s*\[rbp\s*-\s*\d+\])\s*$")


def eliminate_redundant_xmm_parking(assembly: str) -> str:
    """Drop park/restore pairs around calls that cannot touch XMM8-XMM15.

    Every XMM register is caller-saved, so a `f64` home writes itself to a
    preserved mirror before each call and reloads afterwards. A callee whose
    body never names XMM8-XMM15 -- and that calls nothing which does -- cannot
    disturb the value, so the round trip is dead work: in a loop that
    accumulates an `f64` across a call it costs two instructions and, worse,
    routes the loop-carried value through a GPR on every iteration.

    The clobber set is read from the finished assembly instead of being guessed
    from the IR, because whether a local earns an XMM home is a decision of that
    function's own home planner, and a call whose target is not defined here
    (an `extern`, a hand-written `.asm` routine, or an indirect `call reg`) is
    assumed to clobber. A pair is only removed when the restore mirrors the
    park exactly, in the same order, which is how `call()` emits them.
    """
    lines = assembly.splitlines()
    starts = [index for index, line in enumerate(lines) if _FUNCTION_ENTRY_RE.match(line)]
    if len(starts) < 2:
        return assembly
    bounds = [
        (lines[start].rstrip()[:-1], start, starts[position + 1] if position + 1 < len(starts) else len(lines))
        for position, start in enumerate(starts)
    ]
    clobbers: dict[str, bool] = {}
    callees: dict[str, list[str]] = {}
    for name, start, end in bounds:
        body = lines[start:end]
        clobbers[name] = any(_HIGH_XMM_RE.search(line) for line in body)
        callees[name] = [
            match.group(1) for match in (_CALL_RE.match(line) or _TAIL_JUMP_RE.match(line) for line in body) if match
        ]
    known = set(clobbers)
    for name, targets in callees.items():
        # Anything this file does not define may clobber, and an indirect call
        # (`call rax`) matches the same pattern with a register name.
        if not clobbers[name] and any(target not in known for target in targets):
            clobbers[name] = True
    changed = True
    while changed:
        changed = False
        for name, targets in callees.items():
            if clobbers[name] or not any(clobbers[target] for target in targets if target in known):
                continue
            clobbers[name] = True
            changed = True
    clean = {name for name, dirty in clobbers.items() if not dirty}
    if not clean:
        return assembly

    drop: set[int] = set()
    for _name, start, end in bounds:
        for index in range(start, end):
            call = _CALL_RE.match(lines[index])
            if call is None or call.group(1) not in clean:
                continue
            cursor = index - 1
            while cursor > start and lines[cursor].strip() == "sub rsp, 8":
                cursor -= 1
            parks: list[tuple[str, str]] = []
            park_lines: list[int] = []
            while cursor > start:
                park = _PARK_TO_GPR_RE.match(lines[cursor]) or _PARK_TO_SLOT_RE.match(lines[cursor])
                if park is None:
                    break
                parks.append((park.group(1), park.group(2)))
                park_lines.append(cursor)
                cursor -= 1
            if not parks:
                continue
            tail = index + 1
            while tail < end and lines[tail].strip() == "add rsp, 8":
                tail += 1
            restores: list[tuple[str, str]] = []
            restore_lines: list[int] = []
            while tail < end:
                restore = _RESTORE_FROM_GPR_RE.match(lines[tail])
                if restore is None:
                    restore = _RESTORE_FROM_SLOT_RE.match(lines[tail])
                    if restore is not None:
                        pair = (restore.group(2), restore.group(1))
                    else:
                        break
                else:
                    pair = (restore.group(2), restore.group(1))
                restores.append(pair)
                restore_lines.append(tail)
                tail += 1
            if restores != list(reversed(parks)):
                continue
            # The alignment padding stays: it belongs to the call, not the park.
            drop.update(park_lines)
            drop.update(restore_lines)
    if not drop:
        return assembly
    return "\n".join(line for index, line in enumerate(lines) if index not in drop)


_LEGACY_16_BIT_REGS = frozenset({"ax", "bx", "cx", "dx", "si", "di", "bp", "sp"})


_LEGACY_32_BIT_REGS = frozenset({"eax", "ebx", "ecx", "edx", "esi", "edi", "ebp", "esp"})


def _register_write_width(operand: str, family: str) -> int:
    """Bit width of the first alias of ``family`` written by ``operand``."""
    for token in re.findall(r"[a-z][a-z0-9]*", operand):
        if _GPR_ALIASES.get(token) != family:
            continue
        if token in _ALL_GPR_FAMILIES:
            return 64
        if token in _LEGACY_32_BIT_REGS or token.endswith("d"):
            return 32
        if token in _LEGACY_16_BIT_REGS or token.endswith("w"):
            return 16
        if token.endswith("d"):
            return 32
        return 8
    return 0


def _register_dead_after(source: list[str], start: int, register: str) -> bool:
    """True when ``register`` is rewritten before any later instruction reads it."""
    family = _GPR_ALIASES.get(register.lower(), register.lower())
    for line in source[start:]:
        split = _split_assembly(line)
        if split is None:
            # A label or a blank line ends the block: give up conservatively.
            return False
        mnemonic, operands = split
        if not operands:
            return False
        uses, defs = _instruction_registers(mnemonic, operands)
        # A read-modify-write such as `sub rbx, 2` both reads and writes the
        # register; it is a use, not a kill. Only a pure overwrite (MOV, LEA,
        # POP, ...) ends the live range.
        if family in uses:
            return False
        # `mov bl, ...` leaves the upper bits of RBX live; it is not a kill
        # of the family. A 32-bit write does clear them.
        if family in defs and _register_write_width(operands[0], family) >= 32:
            return True
    return False


_GPR_FAMILIES: dict[str, set[str]] = {
    "rax": {"rax", "eax", "ax", "al", "ah"},
    "rbx": {"rbx", "ebx", "bx", "bl", "bh"},
    "rcx": {"rcx", "ecx", "cx", "cl", "ch"},
    "rdx": {"rdx", "edx", "dx", "dl", "dh"},
    "rsi": {"rsi", "esi", "si", "sil"},
    "rdi": {"rdi", "edi", "di", "dil"},
    "rbp": {"rbp", "ebp", "bp", "bpl"},
    "rsp": {"rsp", "esp", "sp", "spl"},
}


_GPR_FAMILIES.update({f"r{index}": {f"r{index}", f"r{index}d", f"r{index}w", f"r{index}b"} for index in range(8, 16)})


_GPR_ALIASES: dict[str, str] = {alias: family for family, aliases in _GPR_FAMILIES.items() for alias in aliases}


_GPR_32: dict[str, str] = {
    "rax": "eax",
    "rbx": "ebx",
    "rcx": "ecx",
    "rdx": "edx",
    "rsi": "esi",
    "rdi": "edi",
    "rbp": "ebp",
    "rsp": "esp",
    **{f"r{index}": f"r{index}d" for index in range(8, 16)},
}

_GPR_64_FROM_32 = {value: key for key, value in _GPR_32.items()}

# System V integer argument registers. A copy back into one of them is not a
# scratch round trip: the next call or tail jump consumes it.
_PEEPHOLE_ARG_REGS = frozenset({"rdi", "rsi", "rdx", "rcx", "r8", "r9"})


_GPR_8: dict[str, str] = {
    "rax": "al",
    "rbx": "bl",
    "rcx": "cl",
    "rdx": "dl",
    "rsi": "sil",
    "rdi": "dil",
    "rbp": "bpl",
    "rsp": "spl",
    **{f"r{index}": f"r{index}b" for index in range(8, 16)},
}


_ALL_GPR_FAMILIES = frozenset(_GPR_FAMILIES)


_CALLER_SAVED_FAMILIES = frozenset({"rax", "rcx", "rdx", "rsi", "rdi", "r8", "r9", "r10", "r11"})


_REGISTER_OVERWRITES = {"mov", "movabs", "movzx", "movsx", "movsxd", "lea", "pop"}


@functools.lru_cache(maxsize=131072)
def _gpr_tokens(operand: str) -> frozenset[str]:
    """The 64-bit register families named by an operand."""
    families: set[str] = set()
    for token in re.findall(r"[a-z][a-z0-9]*", operand):
        family = _GPR_ALIASES.get(token)
        if family is not None:
            families.add(family)
    return frozenset(families)


def _instruction_registers(mnemonic: str, operands: list[str]) -> tuple[set[str], set[str]]:
    """Return the ``(uses, defs)`` register families of one instruction."""
    if mnemonic in ("lock", "rep", "repe", "repne", "repz", "repnz"):
        # Prefixes carry the real mnemonic in the first operand slot. The
        # string forms additionally read and write RCX as their counter, even
        # though no explicit operand names it.
        if not operands:
            return set(), set()
        parts = operands[0].split(None, 1)
        rest = [operand.strip() for operand in parts[1].split(",")] if len(parts) > 1 else []
        inner_operands = rest + operands[1:]
        uses, defs = _instruction_registers(parts[0], inner_operands)
        if mnemonic != "lock":
            uses.add("rcx")
            defs.add("rcx")
        return uses, defs
    if mnemonic in ("push", "pushf", "pushfq"):
        # PUSH reads its operand; the generic first-operand rule would mark it
        # as a write. Both forms update RSP.
        return set().union(*(_gpr_tokens(operand) for operand in operands)), {"rsp"}
    if mnemonic in ("pop", "popf", "popfq"):
        defs = {"rsp"}
        if operands and "[" in operands[0]:
            # The address registers are read, not overwritten.
            return _gpr_tokens(operands[0]), defs
        if operands:
            defs |= _gpr_tokens(operands[0])
        return {"rsp"}, defs
    if mnemonic == "leave":
        return {"rbp"}, {"rbp", "rsp"}
    if mnemonic == "enter":
        return {"rsp"}, {"rbp", "rsp"}
    if mnemonic == "xchg":
        uses = set().union(*(_gpr_tokens(operand) for operand in operands))
        defs = set()
        for operand in operands:
            if "[" in operand:
                continue
            defs |= {family for family in _gpr_tokens(operand) if _register_write_width(operand, family) >= 32}
        return uses, defs
    if mnemonic in ("xadd", "cmpxchg"):
        uses = set().union(*(_gpr_tokens(operand) for operand in operands))
        defs = set()
        if operands and "[" not in operands[0]:
            partial = {family for family in _gpr_tokens(operands[0]) if _register_write_width(operands[0], family) < 32}
            defs |= _gpr_tokens(operands[0]) - partial
        if mnemonic == "cmpxchg":
            uses.add("rax")
            # The accumulator takes part at the operation's width, which a
            # memory destination does not spell out.
            width = max(
                (
                    _register_write_width(operand, family)
                    for operand in operands
                    if "[" not in operand
                    for family in _gpr_tokens(operand)
                ),
                default=0,
            )
            if width >= 32:
                defs.add("rax")
        return uses, defs
    if mnemonic in ("cmpxchg8b", "cmpxchg16b"):
        return {"rax", "rdx", "rbx", "rcx"}, {"rax", "rdx"}
    if mnemonic in ("rdtsc", "rdtscp"):
        return set(), {"rax", "rdx", "rcx"} if mnemonic == "rdtscp" else {"rax", "rdx"}
    if mnemonic == "cpuid":
        return {"rax", "rcx"}, {"rax", "rbx", "rcx", "rdx"}
    if mnemonic in ("loop", "loope", "loopne", "loopz", "loopnz"):
        return {"rcx"}, {"rcx"}
    if not operands and mnemonic in ("movsb", "movsw", "movsd", "movsq"):
        return {"rsi", "rdi"}, {"rsi", "rdi"}
    if not operands and mnemonic in ("stosb", "stosw", "stosd", "stosq"):
        return {"rax", "rdi"}, {"rdi"}
    if not operands and mnemonic in ("lodsb", "lodsw"):
        # Loading AL/AX preserves the upper bits of RAX, so the family is
        # read, not fully overwritten.
        return {"rsi", "rax"}, {"rsi"}
    if not operands and mnemonic in ("lodsd", "lodsq"):
        return {"rsi"}, {"rsi", "rax"}
    if not operands and mnemonic in ("scasb", "scasw", "scasd", "scasq"):
        return {"rax", "rdi"}, {"rdi"}
    if not operands and mnemonic in ("cmpsb", "cmpsw", "cmpsd", "cmpsq"):
        return {"rsi", "rdi"}, {"rsi", "rdi"}
    if mnemonic == "int" and operands == ["0x80"]:
        return {"rax", "rbx", "rcx", "rdx", "rsi", "rdi", "rbp"}, set(_CALLER_SAVED_FAMILIES)
    if mnemonic == "syscall":
        # The generated code only issues exit and write: arguments in RAX/RDI/
        # RSI/RDX, clobbers in RAX/RCX/R11.
        return {"rax", "rdi", "rsi", "rdx"}, {"rax", "rcx", "r11"}
    if mnemonic == "call":
        return set(_CALLER_SAVED_FAMILIES), set(_CALLER_SAVED_FAMILIES)
    if mnemonic == "ret":
        # The function result leaves in RAX, and the multi-value ABI adds RDX.
        # Without this, a preceding `mov rax, r12` looks dead and is removed.
        return {"rax", "rdx"}, set()
    if mnemonic == "ud2":
        return set(), set()
    if mnemonic in ("mul", "imul") and len(operands) == 1:
        # One-operand forms multiply RAX by the operand and write RAX:RDX.
        return {"rax"} | _gpr_tokens(operands[0]), {"rax", "rdx"}
    if mnemonic in ("mul", "imul") and len(operands) == 3:
        # The three-operand form overwrites its destination from two sources;
        # unlike the two-operand form it does not read the old destination.
        uses = _gpr_tokens(operands[1]) | _gpr_tokens(operands[2])
        return uses, _gpr_tokens(operands[0])
    if mnemonic in ("mul", "imul") and len(operands) == 2:
        # The two-operand form also reads its destination. Treating it as an
        # implicit-RAX consumer dropped the source register from the use set,
        # so its load looked dead and was removed.
        uses = set().union(*(_gpr_tokens(operand) for operand in operands))
        return uses, _gpr_tokens(operands[0])
    if mnemonic in ("div", "idiv"):
        return {"rax", "rdx"} | _gpr_tokens(operands[0] if operands else ""), {"rax", "rdx"}
    if mnemonic in ("cdq", "cqo", "cdqe", "cbw", "cwd"):
        return {"rax"}, {"rdx"}
    if mnemonic in _IMPLICIT_RAX_CONSUMERS:
        # Unknown implicit RAX users are treated as clobbering the scratch set.
        return set(_CALLER_SAVED_FAMILIES), set(_CALLER_SAVED_FAMILIES)
    uses: set[str] = set()
    defs: set[str] = set()
    zeroing = mnemonic in ("xor", "sub") and len(operands) == 2 and operands[0] == operands[1]
    for position, operand in enumerate(operands):
        families = _gpr_tokens(operand)
        if position == 0 and "[" not in operand and families:
            # A write through an 8- or 16-bit alias leaves the upper bits of
            # the family untouched, so it reads the old value rather than
            # killing the live range. Treating `mov bl, ...` as a full RBX
            # def let dead-store removal drop an earlier full write.
            partial = {family for family in families if _register_write_width(operand, family) < 32}
            defs |= families - partial
            uses |= partial
            if mnemonic not in _REGISTER_OVERWRITES and not zeroing:
                uses |= families
        else:
            uses |= families
    return uses, defs


@functools.lru_cache(maxsize=131072)
def _line_registers(line: str) -> tuple[frozenset[str], frozenset[str]] | None:
    """Memoised ``(uses, defs)`` of one assembly line (None for non-instructions)."""
    split = _split_assembly(line)
    if split is None:
        return None
    uses, defs = _instruction_registers(split[0], split[1])
    return frozenset(uses), frozenset(defs)


def _live_after_lines(source: list[str]) -> list[set[str]]:
    """Registers live immediately after each line, from a CFG dataflow pass.

    Labels start basic blocks, jumps and returns end them, and a ``call``
    clobbers the caller-saved set. Lines that are not instructions get the full
    register set, so a query on a label or a directive stays conservative.
    """
    live_after: list[set[str]] = [set(_ALL_GPR_FAMILIES) for _ in source]
    blocks: list[list[int]] = []
    block_of_line: dict[int, int] = {}
    label_blocks: dict[str, int] = {}
    pending_labels: list[str] = []
    start_block = True
    for index, line in enumerate(source):
        body = line.strip()
        if not body or body.startswith(";"):
            continue
        if body.endswith(":"):
            # Operands from ``_split_assembly`` are lowercased, so jump targets
            # must be looked up in the same case. Generated labels are unique
            # apart from their ``.L`` prefix, which is the only case difference.
            pending_labels.append(body[:-1].lower())
            start_block = True
            continue
        if start_block:
            blocks.append([])
            for label in pending_labels:
                label_blocks[label] = len(blocks) - 1
            pending_labels.clear()
            start_block = False
        blocks[-1].append(index)
        block_of_line[index] = len(blocks) - 1
        mnemonic = body.split(None, 1)[0].lower()
        if mnemonic.startswith("j") or mnemonic in ("ret", "ud2"):
            start_block = True
    if not blocks:
        return live_after
    successors: list[list[int]] = []
    external_jump_blocks: set[int] = set()
    for position, block in enumerate(blocks):
        last = _split_assembly(source[block[-1]])
        targets: list[int] = []
        if last is not None:
            mnemonic, operands = last
            if mnemonic == "jmp" and operands and operands[0] in label_blocks:
                targets.append(label_blocks[operands[0]])
            elif mnemonic == "jmp":
                # A jump to a symbol outside this text is a tail call: the
                # callee reads the argument registers, so the block's live-out
                # is conservative instead of empty. Without this, a dead-store
                # peephole could drop the last argument move before `jmp f`.
                external_jump_blocks.add(position)
            elif mnemonic.startswith("j"):
                if operands and operands[0] in label_blocks:
                    targets.append(label_blocks[operands[0]])
                if position + 1 < len(blocks):
                    targets.append(position + 1)
            elif mnemonic not in ("ret", "ud2") and position + 1 < len(blocks):
                targets.append(position + 1)
        successors.append(targets)
    block_uses: list[set[str]] = []
    block_defs: list[set[str]] = []
    for block in blocks:
        uses: set[str] = set()
        defs: set[str] = set()
        for index in reversed(block):
            registers = _line_registers(source[index])
            if registers is None:
                continue
            line_uses, line_defs = registers
            uses = (uses - line_defs) | line_uses
            defs |= line_defs
        block_uses.append(uses)
        block_defs.append(defs)
    live_in = [set() for _ in blocks]
    live_out = [set() for _ in blocks]
    changed = True
    while changed:
        changed = False
        for position in reversed(range(len(blocks))):
            outgoing: set[str] = set(_ALL_GPR_FAMILIES) if position in external_jump_blocks else set()
            for target in successors[position]:
                outgoing |= live_in[target]
            incoming = block_uses[position] | (outgoing - block_defs[position])
            if incoming != live_in[position] or outgoing != live_out[position]:
                live_in[position] = incoming
                live_out[position] = outgoing
                changed = True
    for position, block in enumerate(blocks):
        running = set(live_out[position])
        for index in reversed(block):
            live_after[index] = set(running)
            registers = _line_registers(source[index])
            if registers is None:
                continue
            line_uses, line_defs = registers
            running = (running - line_defs) | line_uses
    return live_after


def _register_live_after(live_after: list[set[str]] | None, index: int, register: str) -> bool:
    """True when ``register`` may still be read after line ``index``."""
    if live_after is None or index < 0 or index >= len(live_after):
        return True
    family = _GPR_ALIASES.get(register.lower())
    if family is None:
        return True
    return family in live_after[index]


def _flags_replaced_before_read(source: list[str], start: int, labels: dict[str, int]) -> bool:
    """``labels`` maps lowercased label names to their line, as operands are."""
    """True when the flags left by line ``start - 1`` are never read.

    Used by peepholes that delete a flag-setting instruction: the flags must be
    overwritten (or the function must end) before any branch, ``SETcc``,
    ``CMOVcc`` or carry-chain operation reads them. Unconditional jumps are
    followed, since their target decides whether the flags survive. Anything
    the helper cannot classify - including a call, whose target is opaque -
    counts as a read, so the peephole simply does not apply.
    """
    index = start
    hops = 0
    while index < len(source):
        line = source[index]
        stripped = line.strip()
        if not stripped or stripped.startswith(";"):
            index += 1
            continue
        if stripped.endswith(":"):
            index += 1
            continue
        parsed = _split_assembly(line)
        if parsed is None:
            return False
        mnemonic, operands = parsed
        if mnemonic == "jmp" and len(operands) == 1 and operands[0] in labels and hops < 8:
            index = labels[operands[0]]
            hops += 1
            continue
        return mnemonic in _FLAG_WRITING_MNEMONICS
    return True


_RAX_OVERWRITE_MNEMONICS = {"mov", "movabs", "movzx", "movsx", "movsxd", "lea", "pop"}


_FOLDABLE_RAX_ALU = {"add", "sub", "and", "or", "xor", "shl", "shr", "sar", "imul"}


_IMPLICIT_RAX_CONSUMERS = {
    "mul",
    "imul",
    "div",
    "idiv",
    "cdq",
    "cqo",
    "cwd",
    "cdqe",
    "cwde",
    "cbw",
    "ret",
    "leave",
    "syscall",
    "stosb",
    "stosd",
    "stosq",
    "movsb",
    "movsd",
    "movsq",
    "scasb",
    "scasd",
    "scasq",
    "lodsb",
    "lodsd",
    "lodsq",
}


_IMPLICIT_EFFECT_MNEMONICS = _IMPLICIT_RAX_CONSUMERS | {
    "cwd",
    "cdqe",
    "cwde",
    "cbw",
    "popf",
    "popfq",
    "int",
    "leave",
    "loop",
    "loope",
    "loopne",
    "rep",
    "repe",
    "repne",
}

_FRAME_SLOT_RE = re.compile(r"(?:byte|word|dword|qword) \[rbp - \d+\]")


def _mentions_register(line: str, register: str) -> bool:
    """True when the line names that 64-bit register as a whole token."""
    return re.search(rf"(?<![a-z0-9]){register}(?![a-z0-9])", line) is not None


def _names_family_only_as(line: str, family: str, name: str) -> bool:
    """True when the line touches that register family only through ``name``.

    A rename replaces whole 64-bit tokens. A line that reads or writes the same
    family through another alias (`al`, `eax`) would keep pointing at the old
    register, so the rename cannot cover it.
    """
    for token in re.findall(r"[a-z][a-z0-9]*", line):
        if _GPR_ALIASES.get(token) == family and token != name:
            return False
    return True


def _rename_register(line: str, old: str, new: str) -> str:
    """Rename the whole-token occurrences of one register in a line."""
    return re.sub(rf"(?<![a-z0-9]){old}(?![a-z0-9])", new, line)


def _scratch_dead_after(source: list[str], start: int, register: str) -> bool:
    """True when the register is overwritten before any later instruction reads it.

    Unlike ``_register_dead_after``, a ``call`` kills the caller-saved
    registers instead of reading them: a value handed to a call is dead right
    after it, which is what lets the copy-out rule fire on a call argument.
    """
    family = _GPR_ALIASES.get(register.lower(), register.lower())
    for line in source[start:]:
        split = _split_assembly(line)
        if split is None:
            return False
        mnemonic, operands = split
        if mnemonic == "call":
            # An indirect call through the register reads it.
            if operands and family in _gpr_tokens(operands[0]):
                return False
            return family in _CALLER_SAVED_FAMILIES
        if not operands:
            return False
        uses, defs = _instruction_registers(mnemonic, operands)
        if family in uses:
            return False
        if family in defs and _register_write_width(operands[0], family) >= 32:
            return True
    return False


def _copy_out_window(source: list[str], start: int) -> tuple[list[str], int] | None:
    """Fold `mov R, S / <ops on R> / mov D, R` into `<ops on D>`.

    Returns the renamed lines and the index just past the final copy, or None.
    The block must be straight-line, every line between the two moves must use
    the built register, the destination must not appear before it receives the
    value, and the built register must be dead after the copy, so the rename
    cannot change what a later instruction sees.
    """
    head = _split_assembly(source[start])
    if head is None or head[0] != "mov" or len(head[1]) != 2:
        return None
    scratch, initial = head[1][0], head[1][1]
    if scratch not in _PEEPHOLE_GPRS or scratch in ("rsp", "rbp"):
        return None
    if initial not in _PEEPHOLE_GPRS or initial in ("rsp", "rbp") or initial == scratch:
        return None
    for end in range(start + 1, min(start + 9, len(source))):
        split = _split_assembly(source[end])
        if split is None:
            return None
        mnemonic, operands = split
        if mnemonic.startswith("j") or mnemonic in ("ret", "ud2", "call"):
            return None
        if mnemonic == "mov" and len(operands) == 2 and operands[1] == scratch:
            destination = operands[0]
            if destination not in _PEEPHOLE_GPRS or destination in ("rsp", "rbp", scratch):
                return None
            destination_family = _GPR_ALIASES.get(destination, destination)
            if any(destination_family in _gpr_tokens(source[index]) for index in range(start, end)):
                return None
            # Lines that leave the built register alone stay as they are. One
            # that names it must name the 64-bit spelling the rename covers,
            # and write it through that same spelling: `movzx eax, byte [rax]`
            # builds the value in RAX, so a rename would lose it.
            scratch_family = _GPR_ALIASES.get(scratch, scratch)
            for index in range(start + 1, end):
                hole = _split_assembly(source[index])
                if hole is None:
                    return None
                if scratch_family in _gpr_tokens(source[index]):
                    if not _mentions_register(source[index], scratch):
                        return None
                    # An address built from the value is not a value use: moving
                    # the address work to another register changes it.
                    if "[" in source[index]:
                        return None
                    if not _names_family_only_as(source[index], scratch_family, scratch):
                        return None
                    _, hole_defs = _instruction_registers(hole[0], hole[1])
                    if scratch_family in hole_defs and hole[1][0] != scratch:
                        return None
                    continue
                if not hole[1] or hole[0] in _IMPLICIT_EFFECT_MNEMONICS:
                    return None
            if not _scratch_dead_after(source, end + 1, scratch):
                return None
            renamed = [_rename_register(source[index], scratch, destination) for index in range(start, end)]
            return renamed, end + 1
    return None


def _forward_stored_slots(source: list[str], slot_mentions: dict[str, int]) -> list[str]:
    """Read a just-stored frame slot from the register that filled it.

    A value written to a frame slot only to be loaded into another register a
    few instructions later pays store-forwarding latency for nothing. The copy
    is cheaper, and when the slot has no other reader (the store and the reload
    are its only mentions) the store goes away too. Anything that rewrites the
    source register, names the destination or touches the slot in between
    leaves the pair alone, as does a branch, a label or a call.
    """
    replacements: dict[int, list[str]] = {}
    dropped: set[int] = set()
    # Count by frame address, not by spelling: the same slot can be written
    # with a different size prefix, and that reader must stop the fold.
    chunk_mentions: dict[str, int] = {}
    for line in source:
        for match in _RBP_SLOT_RE.findall(line):
            address = " ".join(match.split())
            chunk_mentions[address] = chunk_mentions.get(address, 0) + 1
    for start, line in enumerate(source):
        store = _split_assembly(line)
        if store is None or store[0] != "mov" or len(store[1]) != 2:
            continue
        slot, stored = store[1][0], store[1][1]
        if not _FRAME_SLOT_RE.fullmatch(slot):
            continue
        if stored not in _PEEPHOLE_GPRS or stored in ("rsp", "rbp"):
            continue
        for end in range(start + 1, min(start + 5, len(source))):
            split = _split_assembly(source[end])
            if split is None:
                break
            mnemonic, operands = split
            if mnemonic.startswith("j") or mnemonic in ("ret", "ud2", "call"):
                break
            if mnemonic != "mov" or len(operands) != 2 or operands[1] != slot:
                continue
            destination = operands[0]
            if destination not in _PEEPHOLE_GPRS or destination in ("rsp", "rbp", stored):
                break
            destination_family = _GPR_ALIASES.get(destination, destination)
            if any(destination_family in _gpr_tokens(source[index]) for index in range(start, end)):
                break
            address = " ".join(slot.split(" ", 1)[1].split())
            if any(
                stored in _line_registers(source[index])[1]
                or address in {" ".join(match.split()) for match in _RBP_SLOT_RE.findall(source[index])}
                for index in range(start + 1, end)
            ):
                break
            indent = line[: len(line) - len(line.lstrip())]
            replacements[start] = [f"{indent}mov {destination}, {stored}"]
            if chunk_mentions.get(address, 0) > 2:
                replacements[start].insert(0, line)
            dropped.add(end)
            break
    if not replacements and not dropped:
        return source
    rewritten: list[str] = []
    for index, line in enumerate(source):
        if index in dropped:
            continue
        rewritten.extend(replacements.get(index, [line]))
    return rewritten


def _rax_dead_after(source: list[str], start: int) -> bool:
    """True when RAX is provably rewritten before any later read.

    Unlike ``_register_dead_after``, this refuses to look through instructions
    that read RAX implicitly (``mul``/``div``/``imul`` with one operand write
    RDX:RAX, ``cdq``/``cdqe`` extend it, ``ret`` returns it). The magic-division
    lowering relies on those forms, and folding an explicit RAX write in front
    of one of them silently changes the result.
    """
    for line in source[start:]:
        split = _split_assembly(line)
        if split is None:
            # A label or blank line ends the block: give up conservatively.
            return False
        mnemonic, operands = split
        if not operands and mnemonic != "call":
            return False
        implicit_rax = mnemonic in _IMPLICIT_RAX_CONSUMERS
        if mnemonic in ("mul", "imul"):
            # Only the one-operand form multiplies RAX; the two- and
            # three-operand forms never read it unless an operand names it.
            implicit_rax = len(operands) == 1
        if implicit_rax and not any(_reads_register(operand, "rax") for operand in operands):
            return False
        if mnemonic == "call":
            # Every generated call follows the integer ABI, so the old RAX is
            # dead after it; the callee result replaces it. A call through RAX
            # (or through memory based on it) names the register explicitly
            # and is still a read.
            return not any(_reads_register(operand, "rax") for operand in operands)
        reads_rax = any(_reads_register(operand, "rax") for operand in operands)
        if mnemonic in _RAX_OVERWRITE_MNEMONICS and operands[0] == "rax":
            return True
        if (
            mnemonic in ("xor", "sub")
            and len(operands) == 2
            and operands[0] == operands[1]
            and operands[0] in ("rax", "eax")
        ):
            # Zeroing forms overwrite RAX without depending on its old value.
            return True
        if reads_rax:
            return False
    return False


def _fits_in_u32(operand: str) -> bool:
    """True when an assembly immediate is a plain integer that fits 32 bits."""
    try:
        value = int(operand, 0)
    except ValueError:
        return False
    return 0 <= value <= 0xFFFFFFFF


def fold_dead_copy_xor(text: str) -> str:
    """Fold ``mov rax, rX / xor rax, rY / add rZ, rax`` into two instructions.

    The copy exists because every expression is evaluated in RAX. When ``rX``
    is rewritten before anything reads it again, the XOR can update ``rX`` in
    place and the accumulator can add it directly. This removes one instruction
    per unrolled half of a reduction whose mixed term is consumed twice.
    """
    source = text.splitlines()
    # Each line is inspected again inside every three-line window, so split it
    # once instead of re-tokenizing the same text up to three times.
    parts = [_split_assembly(line) for line in source]
    output: list[str] = []
    i = 0
    while i < len(source):
        # `movq rax, xmm0` followed by `movq xmm0, rax` only re-copies the
        # value that the second instruction's destination already holds, so the
        # round trip back to XMM can go. It appears whenever an f64 expression
        # is canonicalised into RAX and then placed in an XMM argument or home.
        if i + 1 < len(source):
            first = parts[i]
            second = parts[i + 1]
            if (
                first is not None
                and second is not None
                and first[0] == "movq"
                and second[0] == "movq"
                and len(first[1]) == 2
                and len(second[1]) == 2
                and first[1][1] == second[1][0]
                and second[1][1] == first[1][0]
                and (first[1][0].startswith("xmm") != first[1][1].startswith("xmm"))
            ):
                output.append(source[i])
                i += 2
                continue
        window = source[i : i + 3]
        if len(window) == 3:
            first = parts[i]
            second = parts[i + 1]
            third = parts[i + 2]
            if (
                first is not None
                and second is not None
                and third is not None
                and first[0] == "mov"
                and len(first[1]) == 2
                and first[1][0] == "rax"
                and first[1][1] in _PEEPHOLE_GPRS
                and second[0] == "xor"
                and len(second[1]) == 2
                and second[1][0] == "rax"
                and second[1][1] in _PEEPHOLE_GPRS
                and third[0] in ("add", "sub")
                and len(third[1]) == 2
                and third[1][1] == "rax"
                and third[1][0] in _PEEPHOLE_GPRS
            ):
                register = first[1][1]
                operand = second[1][1]
                target = third[1][0]
                if (
                    target != register
                    and _register_dead_after(source, i + 3, register)
                    # The third instruction consumes RAX. If anything still
                    # reads it afterwards, dropping the copy leaves stale data
                    # there even though the copied register itself is dead.
                    and _rax_dead_after(source, i + 4)
                ):
                    output.append(f"    xor {register}, {operand}")
                    output.append(f"    {third[0]} {target}, {register}")
                    i += 3
                    continue
        output.append(source[i])
        i += 1
    return "\n".join(output)


_FRAME_LINE_RE = re.compile(r"(?:push rbp|mov rbp, rsp|sub rsp, \d+|lea rsp, \[rbp - \d+\]|leave)")


def drop_unused_frames(text: str) -> str:
    """Remove RBP frames from leaf functions whose body never touches the stack.

    A function whose f64 values all live in registers or XMM homes keeps its
    frame only because the allocator reserved one before the body was lowered,
    so `push rbp`, `sub rsp`, `lea rsp` and `leave` become pure overhead. The
    pass runs on finished text, after the peepholes that drop the last frame
    reference, and refuses any block with a call (needs an aligned stack) or
    any other mention of RBP/RSP.
    """
    output: list[str] = []
    block: list[str] = []

    def flush() -> None:
        if not block:
            return
        drop: list[int] = []
        for index, line in enumerate(block):
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(("call ", "syscall")):
                break
            if _FRAME_LINE_RE.fullmatch(stripped):
                drop.append(index)
                continue
            if "rbp" in stripped or "rsp" in stripped:
                break
        else:
            for index in reversed(drop):
                del block[index]
        output.extend(block)

    for line in text.splitlines():
        name = line.split(":", 1)[0] if line.endswith(":") and not line.startswith((" ", "\t")) else ""
        if name and not name.startswith(".") or line.startswith(("section ", "global ", "align ", "default ", "bits ")):
            flush()
            block = []
        block.append(line)
    flush()
    return "\n".join(output)


_FUNCTION_LABEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*:$")


_ASM_LABEL_LINE_RE = re.compile(r"^([A-Za-z_.$][A-Za-z0-9_.$]*):")
_ASM_TOKEN_RE = re.compile(r"[A-Za-z_.$][A-Za-z0-9_.$]*")
_RBP_SLOT_RE = re.compile(r"\[rbp\s*-\s*\d+\]")
# Only these .rodata labels are ever queried by _strip_unused_rodata, so count
# just their tokens instead of every identifier in the multi-megabyte text.
_RODATA_LABEL_RE = re.compile(r"__protea_(?:string|output)_[A-Za-z0-9_.$?@]*")


def _asm_label_counts(lines: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in lines:
        if "__protea_" not in line:
            continue
        for token in _RODATA_LABEL_RE.findall(line):
            counts[token] = counts.get(token, 0) + 1
    return counts


def _strip_unreachable_instructions(lines: list[str]) -> list[str]:
    """Drop code between a terminator and the next label.

    Labels stay in place even when nothing branches to them: they are cheap
    (zero bytes in the object file) and useful landmarks in the listing.
    """
    output: list[str] = []
    in_text = False
    dead = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("section "):
            in_text = stripped.startswith("section .text")
            dead = False
            output.append(line)
            continue
        if not in_text:
            output.append(line)
            continue
        # Declarations belong to the next function, not to the dead run after
        # the previous `ret`; dropping `global` here leaves an undefined
        # symbol for helpers emitted after a function body (such as the f16
        # conversion routines).
        if stripped.startswith(("global ", "extern ", "bits ", "default ")):
            dead = False
            output.append(line)
            continue
        if _ASM_LABEL_LINE_RE.match(line) is not None:
            dead = False
            output.append(line)
            continue
        if dead:
            if not stripped or stripped.startswith(";"):
                output.append(line)
                continue
            # Directives can define data addressed by an earlier label; keep
            # them and let the next label decide reachability.
            if stripped.startswith(("db ", "dw ", "dd ", "dq ", "align ")):
                dead = False
                output.append(line)
                continue
            continue
        output.append(line)
        if stripped == "ret" or stripped == "ud2" or stripped.startswith("jmp "):
            dead = True
    return output


def _strip_unused_rodata(lines: list[str], counts: dict[str, int]) -> list[str]:
    """Remove string blobs that no instruction references."""
    output: list[str] = []
    for line in lines:
        match = _ASM_LABEL_LINE_RE.match(line)
        if match is not None:
            name = match.group(1)
            removable = name.startswith(("__protea_string_", "__protea_output_"))
            if removable and counts.get(name, 0) <= 1:
                continue
        output.append(line)
    return output


def strip_dead_assembly(text: str) -> str:
    """Remove unreachable instructions, dead labels and unused .rodata strings.

    Peepholes work on one instruction window at a time, so a function can keep
    an unused `*_ret` label or a run of instructions after its final `ret`.
    The linker discards those bytes, but the textual assembly stays large and
    misleading. Removing a label can make the instruction that targeted it
    unreachable in turn, so the two passes run to a fixed point.
    """
    lines = text.splitlines()
    for _ in range(4):
        trimmed = _strip_unreachable_instructions(lines)
        counts = _asm_label_counts(trimmed)
        cleaned = _strip_unused_rodata(trimmed, counts)
        if cleaned == lines:
            break
        lines = cleaned
    return "\n".join(lines)


def align_function_entries(text: str) -> str:
    """Start every generated function on a 16-byte boundary.

    Hot loops already carry an `align 16`, but function entries did not, so
    every function after the first started wherever the previous body ended.
    That makes per-function timings depend on how many bytes an unrelated edit
    added earlier in the file: 4 bytes of padding anywhere in `math::cbrt` moved
    it between 14.7M and 15.1M cycles for 200k calls, and the same 4 bytes
    recovered the regression a code change had produced. Padding the entries
    costs at most 15 bytes per function and removes that source of noise.
    """
    output: list[str] = []
    in_text = False
    for line in text.splitlines():
        if line.startswith("section "):
            in_text = line.strip() == "section .text"
        elif (
            in_text
            and (":" in line or line.endswith(" "))
            and _FUNCTION_LABEL_RE.match(line)
            # The compiler already aligns every function entry; do not stack a
            # second directive on top of an existing one.
            and (not output or output[-1].strip() != "align 16")
        ):
            output.append("align 16")
        output.append(line)
    return "\n".join(output)


def _peephole_jobs() -> int:
    """Worker processes for the peephole pass; 1 keeps the serial path.

    The pass is a pure function of each function chunk, so splitting it keeps
    the output byte-for-byte identical. Small inputs stay serial: process
    startup would cost more than the work.
    """
    raw = os.environ.get("PROTEA_PEEPHOLE_JOBS")
    if raw is not None:
        try:
            return max(1, int(raw))
        except ValueError:
            return 1
    return min(8, os.cpu_count() or 1)


# Reuse the peephole worker processes across the fixed-point passes (and
# across compilations in the same process) instead of paying fork/import cost
# on every pass.
_PEEPHOLE_POOL: ProcessPoolExecutor | None = None
_PEEPHOLE_POOL_WORKERS = 0


def _shutdown_peephole_pool() -> None:
    global _PEEPHOLE_POOL, _PEEPHOLE_POOL_WORKERS
    pool = _PEEPHOLE_POOL
    _PEEPHOLE_POOL = None
    _PEEPHOLE_POOL_WORKERS = 0
    if pool is not None:
        with contextlib.suppress(Exception):
            pool.shutdown(wait=True, cancel_futures=True)


def _get_peephole_pool(workers: int) -> ProcessPoolExecutor:
    global _PEEPHOLE_POOL, _PEEPHOLE_POOL_WORKERS
    if _PEEPHOLE_POOL is not None and workers <= _PEEPHOLE_POOL_WORKERS:
        return _PEEPHOLE_POOL
    if _PEEPHOLE_POOL is not None:
        _shutdown_peephole_pool()
    # Python 3.14 defaults to forkserver, which re-imports the caller's
    # `__main__` in every worker and fails when Protea is embedded in a REPL or
    # a script without a main guard. `fork` also starts faster.
    try:
        context = get_context("fork")
    except ValueError:
        context = None
    _PEEPHOLE_POOL = ProcessPoolExecutor(max_workers=workers, mp_context=context)
    _PEEPHOLE_POOL_WORKERS = workers
    atexit.register(_shutdown_peephole_pool)
    return _PEEPHOLE_POOL


def _split_function_chunks(source: list[str]) -> list[list[str]]:
    """Split the assembly into sequence-ordered function chunks.

    The merge is a plain concatenation, so directives, data and section
    switches stay in their original order. Only global labels at the left
    margin start a new chunk; local labels and data labels with a value on the
    same line stay with their function.
    """
    chunks: list[list[str]] = []
    start = 0
    in_text = False
    for index, line in enumerate(source):
        if line.startswith("section "):
            in_text = line.strip() == "section .text"
            continue
        if in_text and index > start and (":" in line or line.endswith(" ")) and _FUNCTION_LABEL_RE.match(line):
            chunks.append(source[start:index])
            start = index
    chunks.append(source[start:])
    return [chunk for chunk in chunks if chunk]


def _peephole_chunk(source: list[str], slot_mentions: dict[str, int]) -> str:
    """Run the peephole loop over one independent function chunk."""
    source = _forward_stored_slots(source, slot_mentions)
    live_after = _live_after_lines(source)
    labels: dict[str, int] = {}
    ambiguous: set[str] = set()
    for label_index, candidate in enumerate(source):
        label = candidate.strip()
        if label.endswith(":") and not label.startswith(";"):
            name = label[:-1].lower()
            if name in labels:
                # Only reachable from a case-sensitive duplicate; refuse to
                # guess which one a jump means.
                ambiguous.add(name)
            labels.setdefault(name, label_index)
    for name in ambiguous:
        labels.pop(name, None)
    # Every label a jump can reach. A local label that no instruction targets
    # is not a landing pad: when it follows an unconditional terminator the
    # instructions after it are unreachable too, so the dead run continues past
    # it instead of restarting at its colon. Public function labels are entry
    # points of their own and always restart the run.
    referenced: set[str] = set()
    for candidate in source:
        operand = _split_assembly(candidate)
        if operand is None:
            continue
        if operand[0] == "call" or operand[0].startswith("j"):
            operands = operand[1]
            if operands:
                target = operands[0].strip()
                if "+" in target:
                    target = target.split("+", 1)[0].strip()
                referenced.add(target.lower())
        elif operand[0] in ("db", "dw", "dd", "dq"):
            # A jump table holds label offsets as data, so a symbol named here
            # is a landing pad even though no jump instruction spells it out.
            for field in ",".join(operand[1]).split(","):
                for token in field.replace("-", " ").replace("+", " ").split():
                    referenced.add(token.strip().lower())
    output: list[str] = []
    i = 0
    discard_until_label = False
    dword_gprs = {
        "eax",
        "ebx",
        "ecx",
        "edx",
        "esi",
        "edi",
        "ebp",
        "esp",
        "r8d",
        "r9d",
        "r10d",
        "r11d",
        "r12d",
        "r13d",
        "r14d",
        "r15d",
    }
    word_gprs = {"ax", "bx", "cx", "dx", "si", "di", "bp", "sp"} | {f"r{index}w" for index in range(8, 16)}
    byte_gprs = {"al", "bl", "cl", "dl", "sil", "dil", "bpl", "spl"} | {f"r{index}b" for index in range(8, 16)}
    while i < len(source):
        line = source[i]
        stripped = line.strip()

        if not stripped:
            if not discard_until_label:
                output.append(line)
            i += 1
            continue

        # Preserve labels as possible branch targets, even after a terminator.
        if stripped.endswith(":"):
            name = stripped[:-1].strip().lower()
            if not discard_until_label or not name.startswith(".l_") or name in referenced:
                discard_until_label = False
            if not discard_until_label:
                output.append(line)
            i += 1
            continue

        if discard_until_label:
            if stripped.startswith("section ") or stripped.startswith("global ") or stripped.startswith("extern "):
                discard_until_label = False
                output.append(line)
            i += 1
            continue

        # `sub rsp, N` immediately followed by `add rsp, N` only reserves the
        # call-alignment slack around a tail jump and gives it straight back.
        # Nothing runs in between, so both instructions can go.
        if stripped.lower().startswith("sub rsp, ") and i + 1 < len(source):
            size = stripped[9:].strip()
            if source[i + 1].strip().lower() == f"add rsp, {size}".lower():
                i += 2
                continue

        # Two consecutive identical zeroing XORs have identical register and
        # flags results; the later one is redundant (common after void calls).
        if output and stripped.lower().startswith("xor ") and output[-1].strip().lower() == stripped.lower():
            i += 1
            continue

        # Remove redundant self-moves, retaining dword writes that zero-extend.
        if stripped.lower().startswith("mov "):
            operands = stripped[4:].split(",", 1)
            if len(operands) == 2:
                destination = operands[0].strip().lower()
                source_operand = operands[1].strip().lower()
                # A 32-bit self-move is not redundant in 64-bit mode: writing
                # EAX/EBX/etc. clears the upper half of the corresponding GPR.
                # The compiler deliberately uses this for u32/char normalization.
                if destination == source_operand:
                    if destination not in dword_gprs:
                        i += 1
                        continue
                    # ...but it is redundant when the instruction right before
                    # it already wrote that 32-bit register: that write cleared
                    # the upper half too. Two normalization layers meeting at a
                    # return emit the duplicate (`mov eax, eax` twice).
                    previous = _split_assembly(output[-1]) if output else None
                    if (
                        previous is not None
                        and previous[0] == "mov"
                        and len(previous[1]) == 2
                        and previous[1][0] == destination
                    ):
                        i += 1
                        continue

        # A result check can separate `mov A, rax` from the reload that follows
        # it. `test`/`cmp` and the conditional branch do not modify RAX, so the
        # reload is redundant on the fall-through path. This is the shape of a
        # successful `let value, err = call()` immediately used in an `if`.
        if i + 3 < len(source):
            first = _split_assembly(source[i])
            check = _split_assembly(source[i + 1])
            branch = _split_assembly(source[i + 2])
            reload = _split_assembly(source[i + 3])
            if (
                first is not None
                and check is not None
                and branch is not None
                and reload is not None
                and first[0] == "mov"
                and len(first[1]) == 2
                and first[1][1] == "rax"
                and first[1][0] in _PEEPHOLE_GPRS
                and first[1][0] not in ("rax", "rsp", "rbp")
                and check[0] in ("test", "cmp")
                and branch[0].startswith("j")
                and branch[0] != "jmp"
                and reload[0] == "mov"
                and len(reload[1]) == 2
                and reload[1][0] == "rax"
                and reload[1][1] == first[1][0]
            ):
                output.extend(source[i : i + 3])
                i += 4
                continue

        # A copy back into a register that just received the value is
        # redundant (`mov rbx, rax` followed by `mov rax, rbx`). Storing a
        # register-local result and then reading it back is common after a
        # scalar assignment, and the second MOV costs a slot in every loop
        # iteration.
        if stripped.lower().startswith("mov ") and output:
            operands = stripped[4:].split(",", 1)
            previous = output[-1].strip().lower()
            if len(operands) == 2 and previous.startswith("mov "):
                destination = operands[0].strip()
                source_operand = operands[1].strip()
                previous_operands = previous[4:].split(",", 1)
                if (
                    len(previous_operands) == 2
                    and previous_operands[0].strip() == source_operand
                    and previous_operands[1].strip() == destination
                    and destination not in dword_gprs
                    and source_operand not in dword_gprs
                    # The value in an argument register is consumed by a later
                    # call or tail jump; the pair can also be a tail re-entry
                    # that restores it. Keep those copies.
                    and destination not in _PEEPHOLE_ARG_REGS
                ):
                    i += 1
                    continue

        # `mov R, S` followed by `mov R, [R]` copies a value into R only to
        # dereference it: the load can read through S directly. A method body
        # re-reads a `&mut` receiver this way before every append.
        if stripped.lower().startswith("mov ") and i + 1 < len(source):
            copy = _split_assembly(line)
            load = _split_assembly(source[i + 1])
            if (
                copy is not None
                and load is not None
                and len(copy[1]) == 2
                and len(load[1]) == 2
                and copy[1][1] in _PEEPHOLE_GPRS
                and copy[1][1] not in ("rsp", "rbp")
                and load[0] == "mov"
                and copy[1][0] == load[1][0]
                and copy[1][1] != copy[1][0]
                and load[1][1].split()[-1] == f"[{copy[1][0]}]"
            ):
                indent = line[: len(line) - len(line.lstrip())]
                size = " ".join(load[1][1].split()[:-1])
                size = f"{size} " if size else ""
                output.append(f"{indent}mov {copy[1][0]}, {size}[{copy[1][1]}]")
                i += 2
                continue

        # `push A` / `push B` / `pop C` / `pop D` stages two arguments through
        # the stack; two copies put the same values in C and D, halve the
        # instruction count and leave RSP untouched. When C is A the pops have
        # to be reordered so D reads A before C overwrites it, and the case
        # where both destinations are the sources needs a temporary, so it is
        # left alone.
        if i + 3 < len(source):
            window = [_split_assembly(source[i + offset]) for offset in range(4)]
            if all(item is not None for item in window):
                staged, copied = window[:2], window[2:]
                if all(item[0] == "push" and len(item[1]) == 1 for item in staged) and all(
                    item[0] == "pop" and len(item[1]) == 1 for item in copied
                ):
                    pushed_a, pushed_b = staged[0][1][0], staged[1][1][0]
                    popped_c, popped_d = copied[0][1][0], copied[1][1][0]
                    registers = (pushed_a, pushed_b, popped_c, popped_d)
                    if (
                        all(item in _PEEPHOLE_GPRS for item in registers)
                        and not any(item in ("rsp", "rbp") for item in registers)
                        and not (popped_c == pushed_a and popped_d == pushed_b)
                    ):
                        indent = line[: len(line) - len(line.lstrip())]
                        if popped_c == pushed_a:
                            output.append(f"{indent}mov {popped_d}, {pushed_a}")
                            output.append(f"{indent}mov {popped_c}, {pushed_b}")
                        else:
                            output.append(f"{indent}mov {popped_c}, {pushed_b}")
                            output.append(f"{indent}mov {popped_d}, {pushed_a}")
                        i += 4
                        continue

        # `test X, X` / `js L` / `test X, X` / `jz L` asks the same register for
        # two flags in a row. `test` clears OF, so SF and ZF over that same
        # result are exactly the signed `<= 0` test: one `jle` replaces the
        # second `test` and its jump.
        if i + 3 < len(source):
            guard = _split_assembly(line)
            repeat = _split_assembly(source[i + 2])
            if (
                guard is not None
                and repeat is not None
                and guard[0] == "test"
                and repeat[0] == "test"
                and len(guard[1]) == 2
                and guard[1][0] == guard[1][1]
                and repeat[1] == guard[1]
            ):
                negative = _split_assembly(source[i + 1])
                zero = _split_assembly(source[i + 3])
                if (
                    negative is not None
                    and zero is not None
                    and negative[0] == "js"
                    and zero[0] == "jz"
                    and negative[1] == zero[1]
                ):
                    indent = line[: len(line) - len(line.lstrip())]
                    # Keep the label's original spelling: lowercasing it would
                    # break the jump.
                    target = source[i + 1].strip().split(None, 1)[1]
                    output.append(f"{indent}test {guard[1][0]}, {guard[1][0]}")
                    output.append(f"{indent}jle {target}")
                    i += 4
                    continue

        # `lea rax, [address]` followed by `mov DST, rax` only parks the address
        # of a destination element in a callee-saved register so that it
        # survives a branch. Forming the address straight in DST removes the
        # copy from every iteration of an array-writing loop.
        if stripped.lower().startswith("lea rax, [") and i + 1 < len(source):
            current = _split_assembly(line)
            following = _split_assembly(source[i + 1])
            if (
                current is not None
                and following is not None
                and len(current[1]) == 2
                and following[0] == "mov"
                and len(following[1]) == 2
                and following[1][1] == "rax"
                and following[1][0] in _PEEPHOLE_GPRS
                and following[1][0] not in ("rax", "rsp", "rbp")
                and _rax_dead_after(source, i + 2)
            ):
                # Emit the address from the original line: lowercasing it would
                # corrupt symbol names such as `[rel __Protea_table]`.
                address = line.strip()[4:].split(",", 1)[1].strip()
                destination = source[i + 1].strip()[4:].split(",", 1)[0].strip()
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}lea {destination}, {address}")
                i += 2
                continue

        # A 64-bit copy followed by the 32-bit self-move of the same register
        # is that copy zero-extended (`mov r12, rdi` / `mov r12d, r12d`, the
        # normalisation of a `u32`/`i32` parameter after it arrives). Writing
        # the source's 32-bit name clears the upper half just the same, so the
        # pair collapses into one instruction.
        if stripped.lower().startswith("mov ") and i + 1 < len(source):
            wide = _split_assembly(line)
            narrow = _split_assembly(source[i + 1])
            if (
                wide is not None
                and narrow is not None
                and len(wide[1]) == 2
                and len(narrow[1]) == 2
                and narrow[0] == "mov"
                and narrow[1][0] == narrow[1][1]
                and _GPR_32.get(wide[1][0]) == narrow[1][0]
                and wide[1][0] not in ("rsp", "rbp")
                and (wide[1][1] in _GPR_32 or _fits_in_u32(wide[1][1]))
                and wide[1][1] not in ("rsp", "rbp")
            ):
                indent = line[: len(line) - len(line.lstrip())]
                source_operand = _GPR_32.get(wide[1][1], wide[1][1])
                output.append(f"{indent}mov {narrow[1][0]}, {source_operand}")
                i += 2
                continue

        # `mov rax, SRC` followed by `mov DST, rax` only stages an argument in
        # RAX. When RAX is dead afterwards, write SRC straight into DST: one
        # instruction and a few bytes less per constant or register argument.
        if stripped.lower().startswith("mov rax, ") and i + 1 < len(source):
            first = _split_assembly(line)
            second = _split_assembly(source[i + 1])
            if (
                first is not None
                and second is not None
                and len(first[1]) == 2
                and len(second[1]) == 2
                and second[0] == "mov"
                and second[1][1] == "rax"
                and second[1][0] in _PEEPHOLE_GPRS
                and second[1][0] not in ("rax", "rsp", "rbp")
                and (
                    first[1][1] in _PEEPHOLE_GPRS
                    or first[1][1].startswith("qword [")
                    or re.fullmatch(r"-?(?:0x[0-9a-fA-F]+|\d+)", first[1][1])
                )
                and _rax_dead_after(source, i + 2)
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}mov {second[1][0]}, {first[1][1]}")
                i += 2
                continue

        # The same staging in 32 bits: a zero-extending write such as
        # `mov eax, 1` (or `mov eax, ebx`) followed by `mov rdi, rax` or
        # `mov r13d, eax` copies an already-32-bit value. Write the final
        # register's 32-bit name instead: it zero-extends the value and saves
        # one instruction (and, for an immediate, a few bytes).
        if i + 1 < len(source):
            first = _split_assembly(line)
            second = _split_assembly(source[i + 1])
            if (
                first is not None
                and second is not None
                and first[0] == "mov"
                and len(first[1]) == 2
                and first[1][0] in _GPR_64_FROM_32
                and second[0] == "mov"
                and len(second[1]) == 2
            ):
                accumulator64 = _GPR_64_FROM_32[first[1][0]]
                target64 = _GPR_64_FROM_32.get(second[1][0], second[1][0])
                target32 = _GPR_32.get(target64)
                if (
                    target32 is not None
                    and second[1][1] in (accumulator64, first[1][0])
                    and target32 not in ("esp", "ebp")
                    and first[1][1] != target32
                    and (first[1][1] in _GPR_64_FROM_32 or re.fullmatch(r"0x[0-9a-fA-F]+|\d+", first[1][1]))
                    and first[1][1] not in ("rsp", "rbp", "esp", "ebp")
                    and (
                        _register_dead_after(source, i + 2, accumulator64)
                        # A call overwrites EAX without reading it, which is
                        # how the fold applies right before the `call` that
                        # consumes the argument.
                        or (first[1][0] == "eax" and _rax_dead_after(source, i + 2))
                    )
                ):
                    indent = line[: len(line) - len(line.lstrip())]
                    output.append(f"{indent}mov {target32}, {first[1][1]}")
                    i += 2
                    continue

        # A zeroing XOR whose only result is the old RAX is dead when RAX is
        # rewritten before any later read. The adjacent instruction must not
        # consume the flags the XOR sets; a conditional branch, SETcc, CMOVcc or
        # carry-chain operation would still observe them.
        if stripped.lower() in ("xor eax, eax", "xor rax, rax") and i + 1 < len(source):
            following = _split_assembly(source[i + 1])
            flags_consumer = following is not None and (
                following[0].startswith(("j", "set", "cmov"))
                or following[0] in ("adc", "sbb", "rcl", "rcr", "loop", "pushf", "pushfq")
            )
            if following is not None and not flags_consumer and _rax_dead_after(source, i + 1):
                i += 1
                continue

        # `mov rax, SRC / cmp rax, 0 / set<cc> al / movzx rax, al / mov DST, rax`
        # materializes a boolean in RAX and then copies it to the argument
        # register. Compare SRC directly and set the byte in DST instead.
        if stripped.lower().startswith("mov rax, ") and i + 4 < len(source):
            load = _split_assembly(line)
            compare = _split_assembly(source[i + 1])
            setcc = _split_assembly(source[i + 2])
            extend = _split_assembly(source[i + 3])
            result = _split_assembly(source[i + 4])
            if (
                load is not None
                and compare is not None
                and setcc is not None
                and extend is not None
                and result is not None
                and len(load[1]) == 2
                and (load[1][1] in _PEEPHOLE_GPRS or load[1][1].startswith("qword "))
                and compare[0] in ("cmp", "test")
                and len(compare[1]) == 2
                and compare[1][0] == "rax"
                and (
                    (compare[0] == "cmp" and compare[1][1] in ("0", "0x0"))
                    or (compare[0] == "test" and compare[1][1] == "rax")
                )
                and setcc[0].startswith("set")
                and setcc[1] == ["al"]
                and extend[0] == "movzx"
                and extend[1] == ["rax", "al"]
                and result[0] == "mov"
                and len(result[1]) == 2
                and result[1][1] == "rax"
                and result[1][0] in _GPR_8
                and result[1][0] not in ("rax", "rsp", "rbp")
                and _rax_dead_after(source, i + 5)
            ):
                indent = line[: len(line) - len(line.lstrip())]
                destination = result[1][0]
                operand = load[1][1]
                if compare[0] == "test":
                    if operand in _PEEPHOLE_GPRS:
                        output.append(f"{indent}test {operand}, {operand}")
                    else:
                        output.append(f"{indent}cmp {operand}, 0")
                else:
                    output.append(f"{indent}cmp {operand}, {compare[1][1]}")
                output.append(f"{indent}{setcc[0]} {_GPR_8[destination]}")
                output.append(f"{indent}movzx {_GPR_32[destination]}, {_GPR_8[destination]}")
                i += 5
                continue

        # A load whose only consumer is the immediately following compare or
        # zero test can feed it directly. The liveness pass understands branches,
        # so a value still needed on either path is left alone.
        if stripped.lower().startswith("mov rax, ") and i + 1 < len(source):
            load = _split_assembly(line)
            compare = _split_assembly(source[i + 1])
            if (
                load is not None
                and compare is not None
                and len(load[1]) == 2
                and (load[1][1] in _PEEPHOLE_GPRS or load[1][1].startswith("qword "))
                and len(compare[1]) == 2
                and compare[1][0] == "rax"
                and not _register_live_after(live_after, i + 1, "rax")
            ):
                operand = load[1][1]
                if compare[0] == "cmp" and compare[1][1] in ("0", "0x0"):
                    indent = line[: len(line) - len(line.lstrip())]
                    output.append(f"{indent}cmp {operand}, {compare[1][1]}")
                    i += 2
                    continue
                if compare[0] == "test" and compare[1][1] == "rax":
                    indent = line[: len(line) - len(line.lstrip())]
                    if operand in _PEEPHOLE_GPRS:
                        output.append(f"{indent}test {operand}, {operand}")
                    else:
                        output.append(f"{indent}cmp {operand}, 0")
                    i += 2
                    continue

        # `mov rax, A / <alu> rax, B / mov DST, rax` computes into RAX only to
        # copy the result out. Start the operation in DST instead, saving the
        # copy. B must not name DST: DST has already been changed to A by the
        # time the operation runs. The operation still computes the same value
        # and the same flags.
        if stripped.lower().startswith("mov rax, ") and i + 2 < len(source):
            first = _split_assembly(line)
            operation = _split_assembly(source[i + 1])
            result = _split_assembly(source[i + 2])
            if (
                first is not None
                and operation is not None
                and result is not None
                and len(first[1]) == 2
                and first[1][1] in _PEEPHOLE_GPRS
                and operation[0] in _FOLDABLE_RAX_ALU
                and len(operation[1]) == 2
                and operation[1][0] == "rax"
                and result[0] == "mov"
                and len(result[1]) == 2
                and result[1][1] == "rax"
                and result[1][0] in _PEEPHOLE_GPRS
                and result[1][0] not in ("rax", "rsp", "rbp")
                and not (_gpr_tokens(operation[1][1]) & _gpr_tokens(result[1][0]))
                # The operation must not read RAX itself: after removing the
                # first MOV, RAX no longer holds the copied source value.
                and not (_gpr_tokens(operation[1][1]) & {"rax"})
                and _rax_dead_after(source, i + 3)
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}mov {result[1][0]}, {first[1][1]}")
                output.append(f"{indent}{operation[0]} {result[1][0]}, {operation[1][1]}")
                i += 3
                continue

        # `mov rax, SRC` followed by `mov DST, rax` is a single copy: the value
        # is loaded into RAX only to be moved straight into a local register.
        # Every expression is evaluated in RAX, so this pattern appears once per
        # reloaded pointer or accumulator per loop iteration; folding it into
        # `mov DST, SRC` removes that instruction when RAX is dead afterwards.
        if stripped.lower().startswith("mov rax, ") and i + 1 < len(source):
            current = _split_assembly(line)
            following = _split_assembly(source[i + 1])
            if current is not None and following is not None and len(current[1]) == 2:
                source_operand = current[1][1]
                if (
                    (source_operand in _PEEPHOLE_GPRS or source_operand.startswith("qword "))
                    and following[0] == "mov"
                    and len(following[1]) == 2
                    and following[1][1] == "rax"
                    and following[1][0] in _PEEPHOLE_GPRS
                    and following[1][0] != "rax"
                    and _rax_dead_after(source, i + 2)
                ):
                    indent = line[: len(line) - len(line.lstrip())]
                    output.append(f"{indent}mov {following[1][0]}, {source_operand}")
                    i += 2
                    continue
        # `add REG, [rbp - N]` followed by storing REG back to that slot is an
        # accumulator update: add straight into the slot when REG is dead
        # afterwards. This is what `total += value` emits once the sum is
        # frame-resident, and it removes the store plus its store-forwarding
        # latency from every loop iteration.
        if stripped.lower().startswith("add ") and i + 1 < len(source):
            current = _split_assembly(line)
            following = _split_assembly(source[i + 1])
            if (
                current is not None
                and following is not None
                and len(current[1]) == 2
                and len(following[1]) == 2
                and current[1][0] in _PEEPHOLE_GPRS
                and current[1][0] not in ("rsp", "rbp")
                and current[1][1].startswith("qword [rbp - ")
                and following[0] == "mov"
                and following[1][0].replace("qword ", "").strip() == current[1][1].replace("qword ", "").strip()
                and following[1][1] == current[1][0]
                and not _register_live_after(live_after, i + 1, current[1][0])
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}add {current[1][1]}, {current[1][0]}")
                i += 2
                continue

        # A load whose only consumer is the next ALU instruction can stay in
        # memory: `mov r12, qword [addr] / xor rax, r12` becomes
        # `xor rax, [addr]`, removing a register copy from the hot loop. The
        # ALU sets the same flags, and the load must not fault at a different
        # point than the operation that consumes it.
        if stripped.lower().startswith("mov ") and live_after is not None:
            load = _split_assembly(line)
            if (
                load is not None
                and len(load[1]) == 2
                and load[1][0] in _PEEPHOLE_GPRS
                and load[1][0] not in ("rsp", "rbp")
                and "[" in load[1][1]
                and not _reads_register(load[1][1], load[1][0])
            ):
                register = load[1][0]
                consumed: tuple[int, str, list[str]] | None = None
                for offset in range(1, 5):
                    index = i + offset
                    if index >= len(source):
                        break
                    candidate = _split_assembly(source[index])
                    if candidate is None:
                        break
                    mnemonic, operands = candidate
                    if (
                        mnemonic in ("add", "sub", "xor", "or", "and", "cmp", "test")
                        and len(operands) == 2
                        and operands[0] in _PEEPHOLE_GPRS
                        and operands[0] not in ("rsp", "rbp")
                        and operands[0] != register
                        and operands[1] == register
                        and not _register_live_after(live_after, index, register)
                    ):
                        consumed = (index, mnemonic, operands)
                        break
                    # The load may move past register-only work that neither
                    # reads nor rewrites the loaded register or the address
                    # registers: rewriting a base would change what the folded
                    # operation reads. LEA's bracketed operand is arithmetic,
                    # not a memory access.
                    filler_defs = _instruction_registers(mnemonic, operands)[1]
                    safe_filler = (
                        mnemonic
                        in (
                            "mov",
                            "lea",
                            "add",
                            "sub",
                            "xor",
                            "or",
                            "and",
                            "shl",
                            "shr",
                            "sar",
                            "sal",
                            "inc",
                            "dec",
                            "neg",
                            "not",
                            "cmp",
                            "test",
                        )
                        and (mnemonic == "lea" or "[" not in " ".join(operands))
                        and not _reads_register(" ".join(operands), register)
                        and register not in filler_defs
                        and not (filler_defs & _gpr_tokens(load[1][1]))
                    )
                    if not safe_filler:
                        break
                if consumed is not None:
                    index, mnemonic, operands = consumed
                    indent = line[: len(line) - len(line.lstrip())]
                    output.extend(source[i + 1 : index])
                    output.append(f"{indent}{mnemonic} {operands[0]}, {load[1][1]}")
                    i = index + 1
                    continue

        # A `mov` into a register that is never read again is dead code. A
        # discarded result (`let _value, err = f()`) is otherwise parked in a
        # preserved register on every iteration. Only fault-free sources are
        # accepted, so removing the load cannot suppress a trap.
        if stripped.lower().startswith("mov ") and live_after is not None:
            current = _split_assembly(line)
            if current is not None and len(current[1]) == 2:
                destination, origin = current[1]
                safe_origin = (
                    origin in _PEEPHOLE_GPRS
                    or origin.startswith("[rbp - ")
                    or re.fullmatch(r"-?(?:0x[0-9a-f]+|[0-9]+)", origin) is not None
                )
                if (
                    destination in _PEEPHOLE_GPRS
                    and destination not in ("rsp", "rbp")
                    and destination != origin
                    and safe_origin
                    and not _register_live_after(live_after, i, destination)
                ):
                    i += 1
                    continue

        # `movapd A, B` immediately followed by `movapd B, A` is a no-op: after
        # the first copy both registers hold the same value. The XMM home plan
        # emits that pair at every step of a Horner chain, because a statement
        # stores the accumulator back to its home and the next one reloads it.
        # Restrict the fold to the same mnemonic: `movsd A, B` keeps A's upper
        # half, so mixing widths would make the second copy observable.
        if stripped.lower().startswith(("movapd ", "movsd ")) and output:
            current = _split_assembly(line)
            previous = _split_assembly(output[-1])
            if (
                current is not None
                and previous is not None
                and previous[0] == current[0]
                and len(current[1]) == 2
                and len(previous[1]) == 2
                and previous[1][0] == current[1][1]
                and previous[1][1] == current[1][0]
            ):
                i += 1
                continue

        # `set<cc> al / movzx R, al` leaves 0 or 1 in R, so a following
        # `test R, R / setne al / movzx R, al` is an identity. The pair shows up
        # whenever `&&` combines a comparison with a negation: the negation
        # already canonicalised the value and the logical operator canonicalises
        # it again. Drop the second normalisation, which costs three
        # instructions inside every short-circuited condition.
        if i + 4 < len(source):
            setcc = _split_assembly(line)
            extend = _split_assembly(source[i + 1])
            test = _split_assembly(source[i + 2])
            normalize = _split_assembly(source[i + 3])
            extend_again = _split_assembly(source[i + 4])
            if (
                setcc is not None
                and extend is not None
                and test is not None
                and normalize is not None
                and extend_again is not None
                and setcc[0].startswith("set")
                and setcc[1] == ["al"]
                and extend[0] == "movzx"
                and len(extend[1]) == 2
                and extend[1][1] == "al"
                and extend[1][0] in _PEEPHOLE_GPRS
                and extend[1][0] not in ("al", "rsp", "rbp")
                and test[0] == "test"
                and test[1] == [extend[1][0], extend[1][0]]
                and normalize[0] == "setne"
                and normalize[1] == ["al"]
                and extend_again[0] == "movzx"
                and extend_again[1] == extend[1]
                and _flags_replaced_before_read(source, i + 5, labels)
            ):
                output.extend(source[i : i + 3])
                i += 5
                continue

        # `lea rax, [rbp - N]` starts the address of a frame field, and the
        # field load follows as `add rax, K` plus a fetch through the address.
        # Fold the displacement into the base and read the slot directly:
        # `mov rax, qword [rbp - (N - K)]`. Accessing `canvas.pixels`, a struct
        # field or a slice header inside a loop otherwise costs three
        # instructions and an extra register round trip per access.
        if stripped.lower().startswith("lea rax, [rbp"):
            base = re.fullmatch(r"\s*lea\s+rax,\s*\[rbp\s*-\s*(\d+)\]\s*", line)
            if base is not None:
                offset = int(base.group(1))
                consumed = 1
                if i + 1 < len(source):
                    add = _split_assembly(source[i + 1])
                    if (
                        add is not None
                        and add[0] == "add"
                        and len(add[1]) == 2
                        and add[1][0] == "rax"
                        and re.fullmatch(r"\d+", add[1][1])
                    ):
                        offset -= int(add[1][1])
                        consumed = 2
                address = f"[rbp - {offset}]" if offset >= 0 else f"[rbp + {-offset}]"
                if i + consumed < len(source):
                    fetch = _split_assembly(source[i + consumed])
                    if fetch is not None and fetch[0] == "mov" and len(fetch[1]) == 2:
                        direct = None
                        width = r"(?:byte|word|dword|qword)"
                        if fetch[1][0] == "rax" and re.fullmatch(width + r" \[rax\]", fetch[1][1]):
                            # A load into the address register itself: the
                            # address is consumed here, so nothing else changes.
                            direct = source[i + consumed].replace("[rax]", address)
                        elif (
                            re.fullmatch(width + r" \[rax\]", fetch[1][1])
                            and fetch[1][0] in _PEEPHOLE_GPRS
                            and fetch[1][0] not in ("rax", "rsp", "rbp")
                            and _rax_dead_after(source, i + consumed + 1)
                        ):
                            # A load into another register.
                            direct = source[i + consumed].replace("[rax]", address)
                        elif (
                            re.fullmatch(width + r" \[rax\]", fetch[1][0])
                            and fetch[1][1] in _PEEPHOLE_GPRS
                            and _rax_dead_after(source, i + consumed + 1)
                        ):
                            # A store through the address.
                            direct = source[i + consumed].replace("[rax]", address)
                        if direct is not None:
                            indent = line[: len(line) - len(line.lstrip())]
                            output.append(f"{indent}{direct.strip()}")
                            i += consumed + 1
                            continue
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}lea rax, {address}")
                i += consumed
                continue

        # `mov rax, SRC / cmp DST, rax` loads a value only to hand it to the
        # compare. Compare SRC directly when RAX is dead afterwards; the
        # comparison sets the same flags. Every `while a < b` guard spills both
        # operands, so this removes one instruction from each iteration.
        if stripped.lower().startswith("mov rax, ") and i + 1 < len(source):
            load = _split_assembly(line)
            compare = _split_assembly(source[i + 1])
            if (
                load is not None
                and compare is not None
                and len(load[1]) == 2
                and len(compare[1]) == 2
                and compare[0] == "cmp"
                and compare[1][1] == "rax"
                and compare[1][0] in _PEEPHOLE_GPRS
                and compare[1][0] not in ("rax", "rsp", "rbp")
                and (
                    load[1][1] in _PEEPHOLE_GPRS
                    or load[1][1].startswith("qword [")
                    or re.fullmatch(r"-?(?:0x[0-9a-f]+|[0-9]+)", load[1][1])
                )
                and load[1][1] != "rax"
                and not _register_live_after(live_after, i + 1, "rax")
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}cmp {compare[1][0]}, {load[1][1]}")
                i += 2
                continue

        # `mov <width> [rbp - N], rX` immediately followed by a comparison of
        # that same slot against zero is the shape of `let v, err = f(); if err
        # == null` and of a bool local consumed right after its assignment.
        # When the slot is mentioned nowhere else in the function it is a pure
        # temporary: test the register and skip the frame round trip. When the
        # slot has other readers the store must stay, but the comparison can
        # still read the register the value came from: same flags, no load in
        # the loop that just stored it.
        store = _split_assembly(line)
        if (
            store is not None
            and store[0] == "mov"
            and len(store[1]) == 2
            and re.fullmatch(r"(?:byte|word|dword|qword) \[rbp - \d+\]", store[1][0])
            and i + 1 < len(source)
        ):
            following = _split_assembly(source[i + 1])
            width = store[1][0].split(" ", 1)[0]
            register = store[1][1]
            width_registers = {
                "byte": byte_gprs,
                "word": word_gprs,
                "dword": dword_gprs,
                "qword": _PEEPHOLE_GPRS,
            }[width]
            mentions = slot_mentions.get(store[1][0].split(" ", 1)[1].strip(), 0)
            if (
                following is not None
                and following[0] == "cmp"
                and len(following[1]) == 2
                and following[1][0] == store[1][0]
                and following[1][1] in ("0", "0x0")
                and register in width_registers
                and mentions >= 2
            ):
                indent = line[: len(line) - len(line.lstrip())]
                if mentions == 2:
                    output.append(f"{indent}test {register}, {register}")
                else:
                    output.append(line)
                    output.append(f"{indent}test {register}, {register}")
                i += 2
                continue

        # `j<cc> L1 / jmp L2 / L1: / L2:` jumps to the next instruction when the
        # condition holds, so the branch is dead: invert the condition to target
        # L2 and drop both jumps. This is the shape of `if x != null { }` with an
        # empty body, which appears once per iteration in error-checked loops.
        if stripped.lower().startswith("j") and i + 3 < len(source):
            # Labels are case-sensitive in NASM, so keep the original spelling.
            head = stripped.split(None, 1)
            following_jump = source[i + 1].strip().split(None, 1)
            inverted = _INVERTED_JCC.get(head[0].lower()) if len(head) == 2 else None
            if (
                inverted is not None
                and len(following_jump) == 2
                and following_jump[0].lower() == "jmp"
                and source[i + 2].strip() == head[1].strip() + ":"
                and source[i + 3].strip() == following_jump[1].strip() + ":"
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}{inverted} {following_jump[1].strip()}")
                i += 2
                continue

        # A 64-bit LEA with no displacement and the same base/destination is
        # just a self-move. It has no flag effects and is safe to drop. Keep
        # 32-bit forms because they zero-extend the destination.
        if stripped.lower().startswith("lea "):
            operands = stripped[4:].split(",", 1)
            if len(operands) == 2:
                destination = operands[0].strip().lower()
                source_operand = operands[1].strip().lower().replace(" ", "")
                if destination in _PEEPHOLE_GPRS and source_operand in (f"[{destination}]", f"[{destination}+0]"):
                    i += 1
                    continue

        # Lower the very common push-RAX/pop-argument sequence to one MOV.
        if i + 1 < len(source):
            nxt = source[i + 1].strip().lower()
            if stripped.lower() == "push rax" and nxt.startswith("pop "):
                destination = nxt[4:].strip()
                if destination in {"rax", "rdi", "rsi", "rdx", "rcx", "r8", "r9"}:
                    if destination != "rax":
                        output.append("    mov " + destination + ", rax")
                    i += 2
                    continue
            if stripped.lower().startswith("push ") and nxt.startswith("pop "):
                pushed = stripped[5:].strip().lower()
                popped = nxt[4:].strip().lower()
                if pushed == popped:
                    i += 2
                    continue

        # A block that builds a value in one register and copies it to another
        # only to hand it over costs that last copy. When the built register
        # dies after the copy and the destination is untouched until then, do
        # the work in the destination: `mov r9, rbx / shr r9, 54 / mov rdi, r9`
        # becomes `mov rdi, rbx / shr rdi, 54`.
        if stripped.lower().startswith("mov ") and i + 1 < len(source):
            copied = _copy_out_window(source, i)
            if copied is not None:
                renamed, next_index = copied
                output.extend(renamed)
                i = next_index
                continue

        # A jump to a bare `ret` block is that `ret`. Branch-chain arms all
        # jump to one shared return label; when the function has no epilogue to
        # undo, each arm can return on its own and lose a branch per call.
        if stripped.lower().startswith("jmp "):
            landing_name = stripped[4:].strip().lower().split("+", 1)[0].strip()
            landing = labels.get(landing_name)
            if (
                landing is not None
                and landing + 1 < len(source)
                and source[landing + 1].strip().lower() == "ret"
            ):
                indent = line[: len(line) - len(line.lstrip())]
                output.append(f"{indent}ret")
                i += 1
                continue

        # A jump to the very next label is redundant. For other unconditional
        # terminators, remove fall-through instructions up to the next label.
        if stripped.lower().startswith("jmp "):
            target = stripped[4:].strip()
            next_index = i + 1
            while next_index < len(source) and not source[next_index].strip():
                next_index += 1
            if next_index < len(source) and source[next_index].strip() == target + ":":
                i += 1
                continue
            output.append(line)
            discard_until_label = True
            i += 1
            continue

        if stripped.lower() in ("ret", "ud2"):
            output.append(line)
            discard_until_label = True
            i += 1
            continue

        output.append(line)
        i += 1

    return "\n".join(output)


def _fold_chunk(source: list[str]) -> list[str]:
    return fold_dead_copy_xor("\n".join(source)).splitlines()


# Both chunk passes are pure functions of their input, and `compiler.py` re-runs
# the whole peephole until the text stops changing. Remembering each chunk's
# result lets a later pass re-check only the functions the previous pass really
# rewrote, instead of folding and rewriting all of them again.
_PEPPHOLE_CACHE_LIMIT = 4096
_FOLD_CACHE: dict[str, list[str]] = {}
_REWRITE_CACHE: dict[tuple[tuple[tuple[str, int], ...], str], str] = {}
# The merged text is large, so only the last few fused results are kept.
_FUSE_CACHE: dict[str, str] = {}


def _cache_store(cache: dict[Any, Any], key: Any, value: Any) -> None:
    if len(cache) >= _PEPPHOLE_CACHE_LIMIT:
        cache.clear()
    cache[key] = value


def _run_chunks(
    job: Any, payloads: list[Any], pool: ProcessPoolExecutor | None
) -> tuple[list[Any], ProcessPoolExecutor | None]:
    """Run ``job`` over independent chunks, in the pool when one is available."""
    # Sending only a handful of chunks through the pool costs more in pickling
    # and IPC than the serial calls take; the fixed-point passes usually touch
    # just a few functions, so keep those serial.
    if pool is not None and len(payloads) > 8:
        try:
            workers = max(1, int(getattr(pool, "_max_workers", 8)))
            chunksize = max(1, len(payloads) // (workers * 4))
            return list(pool.map(job, payloads, chunksize=chunksize)), pool
        except (BrokenProcessPool, OSError, RuntimeError):
            _shutdown_peephole_pool()
    return [job(payload) for payload in payloads], None


def _rewrite_chunks(
    chunks: list[list[str]],
    pending: list[int],
    slot_mentions: dict[str, int],
    pool: ProcessPoolExecutor | None,
) -> tuple[list[str], ProcessPoolExecutor | None]:
    """Rewrite the given chunks, in the native backend when it is available."""
    payloads = ["\n".join(chunks[index]) for index in pending]
    native = accel.peephole_chunks(payloads, slot_mentions)
    if native is not None and len(native) == len(payloads):
        return native, pool
    job = functools.partial(_peephole_chunk, slot_mentions=slot_mentions)
    return _run_chunks(job, [chunks[index] for index in pending], pool)


def peephole_assembly(text: str) -> str:
    """Apply small, semantics-preserving NASM peepholes to generated blocks."""
    chunks = _split_function_chunks(text.splitlines())
    jobs = _peephole_jobs()
    use_pool = jobs > 1 and len(chunks) > 1 and len(text) >= 20000
    pool = None
    if use_pool:
        try:
            pool = _get_peephole_pool(min(jobs, len(chunks)))
        except (OSError, RuntimeError):
            pool = None
    raw_keys = ["\n".join(chunk) for chunk in chunks]
    folded: list[list[str] | None] = [_FOLD_CACHE.get(key) for key in raw_keys]
    pending = [index for index, value in enumerate(folded) if value is None]
    if pending:
        results, pool = _run_chunks(_fold_chunk, [chunks[index] for index in pending], pool)
        for index, value in zip(pending, results, strict=True):
            _cache_store(_FOLD_CACHE, raw_keys[index], value)
            folded[index] = value
    chunks = [chunk for chunk in folded if chunk is not None]
    # How often each frame slot is mentioned in the whole function. A slot that
    # appears exactly twice is the exclusive temporary of one store and one
    # read, which lets the store be replaced by a register test. A chunk only
    # reads the counts of the slots it names itself, so its cache key carries
    # just those: an edit in another function does not invalidate it.
    slot_mentions: dict[str, int] = {}
    chunk_slots: list[list[str]] = []
    for chunk in chunks:
        named: list[str] = []
        for candidate in chunk:
            if "[rbp" not in candidate:
                continue
            for slot in _RBP_SLOT_RE.findall(candidate):
                normalized = " ".join(slot.split())
                slot_mentions[normalized] = slot_mentions.get(normalized, 0) + 1
                named.append(normalized)
        chunk_slots.append(named)
    keys = [
        (tuple(sorted((slot, slot_mentions[slot]) for slot in named)), "\n".join(chunk))
        for chunk, named in zip(chunks, chunk_slots, strict=True)
    ]
    processed: list[str | None] = [_REWRITE_CACHE.get(key) for key in keys]
    pending = [index for index, value in enumerate(processed) if value is None]
    if pending:
        results, pool = _rewrite_chunks(chunks, pending, slot_mentions, pool)
        for index, value in zip(pending, results, strict=True):
            _cache_store(_REWRITE_CACHE, keys[index], value)
            processed[index] = value
    merged = "\n".join(part for part in processed if part).rstrip() + "\n"
    fused = _FUSE_CACHE.get(merged)
    if fused is None:
        fused = _fuse_tail_loop_backedges(merged)
        if len(_FUSE_CACHE) >= 4:
            _FUSE_CACHE.clear()
        _FUSE_CACHE[merged] = fused
    return fused
