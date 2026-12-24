//! Compile-time verifier for imported NASM modules.
//!
//! The compiler cannot inspect a foreign body, so an imported `.asm` module is
//! the one place where a Protea program can corrupt its own frame, clobber a
//! register that the caller owns, or return a value that does not fit the type
//! the Protea declaration promises. This module reads the NASM source before
//! the assembler runs and reports the faults that can be proven from the text.
//! It runs at compile time only: it adds no check and no code at run time.

use pyo3::prelude::*;
use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};

type Diag = (String, &'static str, usize, String);

fn diag(severity: &str, code: &'static str, line: usize, message: String) -> Diag {
    (severity.to_string(), code, line, message)
}

#[derive(Clone)]
struct Insn {
    line: usize,
    op: String,
    ops: Vec<String>,
    scope: usize,
}

#[derive(Default)]
struct Module {
    insns: Vec<Insn>,
    labels: HashMap<String, usize>,
    local: HashMap<(usize, String), usize>,
    externs: HashSet<String>,
    globals: HashSet<String>,
    funcs: Vec<(usize, usize, String)>,
    func_of: Vec<Option<usize>>,
    label_targets: HashSet<usize>,
}

fn strip_size(op: &str) -> &str {
    for prefix in [
        "qword ", "dword ", "word ", "byte ", "oword ", "xmmword ", "ymmword ", "zmmword ",
        "tword ", "near ", "short ",
    ] {
        if let Some(rest) = op.strip_prefix(prefix) {
            return rest.trim();
        }
    }
    op.trim()
}

fn canon_reg(name: &str) -> Option<&'static str> {
    match name {
        "rax" | "eax" | "ax" | "al" | "ah" => Some("rax"),
        "rbx" | "ebx" | "bx" | "bl" | "bh" => Some("rbx"),
        "rcx" | "ecx" | "cx" | "cl" | "ch" => Some("rcx"),
        "rdx" | "edx" | "dx" | "dl" | "dh" => Some("rdx"),
        "rsi" | "esi" | "si" | "sil" => Some("rsi"),
        "rdi" | "edi" | "di" | "dil" => Some("rdi"),
        "rbp" | "ebp" | "bp" | "bpl" => Some("rbp"),
        "rsp" | "esp" | "sp" | "spl" => Some("rsp"),
        "r8" | "r8d" | "r8w" | "r8b" => Some("r8"),
        "r9" | "r9d" | "r9w" | "r9b" => Some("r9"),
        "r10" | "r10d" | "r10w" | "r10b" => Some("r10"),
        "r11" | "r11d" | "r11w" | "r11b" => Some("r11"),
        "r12" | "r12d" | "r12w" | "r12b" => Some("r12"),
        "r13" | "r13d" | "r13w" | "r13b" => Some("r13"),
        "r14" | "r14d" | "r14w" | "r14b" => Some("r14"),
        "r15" | "r15d" | "r15w" | "r15b" => Some("r15"),
        _ => None,
    }
}

fn callee_saved(name: &str) -> Option<&'static str> {
    match canon_reg(name)? {
        "rbx" | "rbp" | "r12" | "r13" | "r14" | "r15" => canon_reg(name),
        _ => None,
    }
}

fn reg_bits(name: &str) -> Option<u32> {
    let canon = canon_reg(name)?;
    if canon.len() == 3 && canon.starts_with('r') && canon[1..].chars().all(|c| c.is_ascii_digit())
    {
        return Some(64);
    }
    if name.starts_with('r') && name.len() > 2 && name.as_bytes()[1].is_ascii_digit() {
        return match name.chars().last()? {
            'b' => Some(8),
            'w' => Some(16),
            'd' => Some(32),
            _ => None,
        };
    }
    match name {
        "ax" | "bx" | "cx" | "dx" | "si" | "di" | "bp" | "sp" => Some(16),
        "eax" | "ebx" | "ecx" | "edx" | "esi" | "edi" | "ebp" | "esp" => Some(32),
        "al" | "ah" | "bl" | "bh" | "cl" | "ch" | "dl" | "dh" | "sil" | "dil" | "bpl" | "spl" => {
            Some(8)
        }
        _ => Some(64),
    }
}

fn parse_imm(op: &str) -> Option<i128> {
    let text = strip_size(op);
    let (negative, body) = if let Some(rest) = text.strip_prefix('-') {
        (true, rest.trim())
    } else if let Some(rest) = text.strip_prefix('+') {
        (false, rest.trim())
    } else {
        (false, text)
    };
    if body.is_empty() {
        return None;
    }
    let (radix, digits) =
        if let Some(rest) = body.strip_prefix("0x").or_else(|| body.strip_prefix("0X")) {
            (16u32, rest)
        } else if let Some(rest) = body.strip_prefix("0b").or_else(|| body.strip_prefix("0B")) {
            (2u32, rest)
        } else if let Some(rest) = body.strip_prefix("0o").or_else(|| body.strip_prefix("0O")) {
            (8u32, rest)
        } else if body.chars().all(|c| c.is_ascii_digit()) {
            (10u32, body)
        } else if body.len() > 1
            && (body.ends_with('h') || body.ends_with('H'))
            && body[..body.len() - 1]
                .chars()
                .all(|c| c.is_ascii_hexdigit())
        {
            (16u32, &body[..body.len() - 1])
        } else {
            return None;
        };
    if digits.is_empty() {
        return None;
    }
    let mut value: i128 = 0;
    for ch in digits.chars() {
        let digit = ch.to_digit(radix)? as i128;
        value = value.checked_mul(radix as i128)?.checked_add(digit)?;
    }
    Some(if negative { -value } else { value })
}

fn split_label(body: &str) -> Option<(&str, &str)> {
    let mut end = 0usize;
    for (index, ch) in body.char_indices() {
        let valid = ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '$' | '@' | '?' | '#');
        if valid {
            end = index + ch.len_utf8();
        } else {
            break;
        }
    }
    if end == 0 {
        return None;
    }
    let rest = &body[end..];
    rest.strip_prefix(':')
        .map(|after| (&body[..end], after.trim()))
}

fn split_ops(text: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut current = String::new();
    let mut depth = 0i32;
    let mut quoted: Option<char> = None;
    for ch in text.chars() {
        if let Some(quote) = quoted {
            current.push(ch);
            if ch == quote {
                quoted = None;
            }
            continue;
        }
        match ch {
            '"' | '\'' => {
                quoted = Some(ch);
                current.push(ch);
            }
            '[' => {
                depth += 1;
                current.push(ch);
            }
            ']' => {
                depth -= 1;
                current.push(ch);
            }
            ',' if depth == 0 => {
                let item = current.trim().to_ascii_lowercase();
                if !item.is_empty() {
                    out.push(item);
                }
                current.clear();
            }
            _ => current.push(ch),
        }
    }
    let item = current.trim().to_ascii_lowercase();
    if !item.is_empty() {
        out.push(item);
    }
    out
}

const DATA_DIRECTIVES: [&str; 30] = [
    "db", "dw", "dd", "dq", "dt", "do", "dy", "dz", "resb", "resw", "resd", "resq", "rest", "equ",
    "times", "incbin", "align", "alignb", "struc", "endstruc", "istruc", "iend", "at", "bits",
    "default", "cpu", "org", "use16", "use32", "use64",
];

fn parse(text: &str) -> Module {
    let mut module = Module::default();
    let mut top_labels: Vec<(String, usize)> = Vec::new();
    let mut scope = usize::MAX;
    let mut macro_depth = 0i32;
    let mut data_section = false;

    for (index, raw) in text.lines().enumerate() {
        let line = index + 1;
        let code = raw.split(';').next().unwrap_or("").trim();
        if code.is_empty() {
            continue;
        }
        if let Some(rest) = code.strip_prefix('%') {
            let directive = rest
                .split_whitespace()
                .next()
                .unwrap_or("")
                .to_ascii_lowercase();
            if directive.starts_with("macro") {
                macro_depth += 1;
            } else if directive.starts_with("endmacro") {
                macro_depth = (macro_depth - 1).max(0);
            }
            continue;
        }
        if macro_depth > 0 || code.starts_with('[') {
            continue;
        }
        let mut body = code;
        loop {
            let Some((name, rest)) = split_label(body) else {
                break;
            };
            let lowered = name.to_ascii_lowercase();
            let target = module.insns.len();
            module.label_targets.insert(target);
            if lowered.starts_with('.') {
                let owner = if scope == usize::MAX { 0 } else { scope };
                module.local.insert((owner, lowered), target);
            } else {
                module.labels.insert(lowered.clone(), target);
                scope = top_labels.len();
                top_labels.push((lowered, target));
            }
            body = rest;
            if body.is_empty() {
                break;
            }
        }
        if body.is_empty() {
            continue;
        }
        let mut split = body.splitn(2, char::is_whitespace);
        let mut op = split.next().unwrap_or("").trim().to_ascii_lowercase();
        let mut rest = split.next().unwrap_or("").trim();
        if matches!(
            op.as_str(),
            "lock" | "rep" | "repe" | "repne" | "repz" | "repnz"
        ) {
            let mut inner = rest.splitn(2, char::is_whitespace);
            op = inner.next().unwrap_or("").trim().to_ascii_lowercase();
            rest = inner.next().unwrap_or("").trim();
        }
        match op.as_str() {
            "global" | "extern" => {
                for item in rest.split(',') {
                    let symbol = item
                        .trim()
                        .split(':')
                        .next()
                        .unwrap_or("")
                        .trim()
                        .to_ascii_lowercase();
                    if symbol.is_empty() {
                        continue;
                    }
                    if op == "global" {
                        module.globals.insert(symbol);
                    } else {
                        module.externs.insert(symbol);
                    }
                }
                continue;
            }
            "section" | "segment" => {
                let name = rest
                    .split_whitespace()
                    .next()
                    .unwrap_or("")
                    .to_ascii_lowercase();
                data_section =
                    !(name.is_empty() || name.starts_with(".text") || name.starts_with("text."));
                continue;
            }
            _ => {}
        }
        if DATA_DIRECTIVES.contains(&op.as_str()) || data_section {
            continue;
        }
        module.insns.push(Insn {
            line,
            op,
            ops: split_ops(rest),
            scope: if scope == usize::MAX { 0 } else { scope },
        });
    }

    for index in 0..top_labels.len() {
        let start = top_labels[index].1;
        let end = top_labels
            .get(index + 1)
            .map(|item| item.1)
            .unwrap_or(module.insns.len());
        module.funcs.push((start, end, top_labels[index].0.clone()));
    }
    module.func_of = vec![None; module.insns.len()];
    for (position, (start, end, _)) in module.funcs.iter().enumerate() {
        for slot in module.func_of.iter_mut().take(*end).skip(*start) {
            *slot = Some(position);
        }
    }
    module
}

fn target_of(module: &Module, insn: &Insn) -> Option<usize> {
    let raw = insn.ops.first()?;
    let name = strip_size(raw);
    if name.starts_with('[') || canon_reg(name).is_some() || name.contains('[') {
        return None;
    }
    if name.starts_with('.') {
        return module.local.get(&(insn.scope, name.to_string())).copied();
    }
    module.labels.get(name).copied()
}

fn is_unconditional_jump(op: &str) -> bool {
    matches!(op, "jmp" | "jmpq" | "jmpf")
}

fn is_conditional_jump(op: &str) -> bool {
    if matches!(op, "jmp" | "jmpq" | "jmpf" | "call") {
        return false;
    }
    op.starts_with('j') || op.starts_with("loop")
}

fn writes_first_operand(op: &str) -> bool {
    matches!(
        op,
        "mov"
            | "movzx"
            | "movsx"
            | "movsxd"
            | "lea"
            | "add"
            | "sub"
            | "xor"
            | "and"
            | "or"
            | "adc"
            | "sbb"
            | "imul"
            | "inc"
            | "dec"
            | "not"
            | "neg"
            | "shl"
            | "shr"
            | "sar"
            | "sal"
            | "rol"
            | "ror"
            | "rcl"
            | "rcr"
            | "shld"
            | "shrd"
            | "bswap"
            | "popcnt"
            | "lzcnt"
            | "tzcnt"
            | "xchg"
            | "xadd"
            | "bts"
            | "btr"
            | "btc"
            | "cmpxchg"
            | "movbe"
            | "cvtsi2sd"
            | "cvtsi2ss"
            | "cvtss2si"
            | "cvtsd2si"
    ) || op.starts_with("cmov")
        || op.starts_with("set")
        || op.starts_with("mov")
        || op.starts_with("psll")
        || op.starts_with("psrl")
}

fn implicit_writes(op: &str, operand_count: usize) -> Vec<&'static str> {
    match op {
        "mul" | "div" | "idiv" => vec!["rax", "rdx"],
        "imul" if operand_count <= 1 => vec!["rax", "rdx"],
        "cwd" | "cdq" | "cqo" => vec!["rdx"],
        "cpuid" => vec!["rax", "rbx", "rcx", "rdx"],
        "syscall" => vec!["rcx", "r11"],
        "rdtsc" | "rdtscp" => vec!["rax", "rdx"],
        _ => Vec::new(),
    }
}

#[derive(Clone, PartialEq, Eq, Default)]
struct StackState {
    delta: i64,
    pushed: Vec<String>,
    saved_mem: BTreeMap<String, String>,
}

impl StackState {
    fn signature(&self) -> (i64, Vec<String>) {
        let mut pushed = self.pushed.clone();
        pushed.sort();
        (self.delta, pushed)
    }
}

fn dest_register(insn: &Insn) -> Option<&'static str> {
    if !writes_first_operand(&insn.op) {
        return None;
    }
    canon_reg(strip_size(insn.ops.first()?))
}

fn describe_pushes(pushed: &[String]) -> String {
    if pushed.is_empty() {
        return "the stack pointer is not restored".to_string();
    }
    let mut counts: BTreeMap<&str, usize> = BTreeMap::new();
    for item in pushed {
        *counts.entry(item.as_str()).or_insert(0) += 1;
    }
    counts
        .iter()
        .map(|(reg, count)| {
            if *count == 1 {
                format!("`{reg}` is not restored")
            } else {
                format!("`{reg}` is saved {count} times and not restored")
            }
        })
        .collect::<Vec<_>>()
        .join(", ")
}

fn apply_stack_effect(insn: &Insn, state: &mut StackState, diags: &mut Vec<Diag>) {
    let first = insn.ops.first().map(|item| strip_size(item));
    match insn.op.as_str() {
        "push" => {
            state.delta -= 8;
            match first.and_then(canon_reg) {
                Some(reg) => state.pushed.push(reg.to_string()),
                None => state.pushed.push("<memory>".to_string()),
            }
        }
        "pop" => {
            state.delta += 8;
            if let Some(reg) = first.and_then(canon_reg) {
                if let Some(position) = state.pushed.iter().rposition(|item| item == reg) {
                    state.pushed.remove(position);
                } else if let Some(position) =
                    state.pushed.iter().position(|item| item == "<memory>")
                {
                    state.pushed.remove(position);
                } else {
                    diags.push(diag(
                        "error",
                        "E0706",
                        insn.line,
                        format!(
                            "`pop {reg}` has no matching `push` on this path, so the function returns with a corrupt stack"
                        ),
                    ));
                    state.delta += 8;
                }
            } else if !state.pushed.is_empty() {
                state.pushed.pop();
            }
        }
        "sub" | "add" => {
            if first.and_then(canon_reg) != Some("rsp") {
                return;
            }
            let Some(amount) = insn.ops.get(1).and_then(|item| parse_imm(item)) else {
                return;
            };
            if amount < 0 {
                return;
            }
            let amount = amount as i64;
            if insn.op == "sub" {
                state.delta -= amount;
                state.pushed.push(format!("#{amount}"));
            } else {
                state.delta += amount;
                let mut remaining = amount;
                while remaining > 0 {
                    let Some(top) = state.pushed.last().cloned() else {
                        break;
                    };
                    if let Some(value) = top.strip_prefix('#') {
                        let value: i64 = value.parse().unwrap_or(0);
                        if value > remaining {
                            break;
                        }
                        remaining -= value;
                        state.pushed.pop();
                    } else {
                        remaining -= 8;
                        state.pushed.pop();
                    }
                }
                if remaining != 0 {
                    diags.push(diag(
                        "error",
                        "E0706",
                        insn.line,
                        format!(
                            "`add rsp, {amount}` releases more stack than the function reserved, so the caller's frame is corrupted"
                        ),
                    ));
                }
            }
        }
        "leave" => {
            state.delta = 0;
            state.pushed.clear();
        }
        "mov" => {
            let (Some(destination), Some(source)) = (insn.ops.first(), insn.ops.get(1)) else {
                return;
            };
            if destination.starts_with('[') {
                if let Some(reg) = callee_saved(strip_size(source)) {
                    state.saved_mem.insert(destination.clone(), reg.to_string());
                }
            } else if source.starts_with('[') {
                if let Some(reg) = callee_saved(strip_size(destination)) {
                    if state.saved_mem.get(source).map(String::as_str) == Some(reg) {
                        state.saved_mem.remove(source);
                    }
                }
            }
        }
        _ => {}
    }
}

fn fits_imm(imm: i128, width: u32) -> bool {
    if width == 0 || width > 64 {
        return true;
    }
    let min = -(1i128 << (width - 1));
    let max = (1i128 << width) - 1;
    imm >= min && imm <= max
}

fn int_bounds(typ: &str) -> Option<(i128, i128)> {
    let lowered = typ.trim().to_ascii_lowercase();
    match lowered.as_str() {
        "usize" => return int_bounds("u64"),
        "isize" => return int_bounds("i64"),
        _ => {}
    }
    let signed = match lowered.chars().next()? {
        'u' => false,
        'i' => true,
        _ => return None,
    };
    let bits: u32 = lowered[1..].parse().ok()?;
    if !(8..=128).contains(&bits) {
        return None;
    }
    if signed {
        let half = 1i128 << (bits - 1);
        Some((-half, half - 1))
    } else if bits == 128 {
        Some((0, i128::MAX))
    } else {
        Some((0, (1i128 << bits) - 1))
    }
}

fn writes_register(insn: &Insn, reg: &str) -> bool {
    if dest_register(insn) == Some(reg) {
        return true;
    }
    implicit_writes(&insn.op, insn.ops.len())
        .iter()
        .any(|item| *item == reg)
}

/// Return the constant in `reg` just before `index`, when the text proves it.
fn constant_in_register(
    module: &Module,
    index: usize,
    start: usize,
    reg: &str,
) -> Option<(i128, u32)> {
    let mut cursor = index;
    let mut steps = 0;
    while cursor > start && steps < 48 {
        cursor -= 1;
        steps += 1;
        let insn = &module.insns[cursor];
        if (cursor > start && module.label_targets.contains(&cursor))
            || insn.op == "call"
            || insn.op == "syscall"
        {
            return None;
        }
        if !writes_register(insn, reg) {
            continue;
        }
        let destination = insn.ops.first().map(|item| strip_size(item)).unwrap_or("");
        let width = reg_bits(destination)?;
        match insn.op.as_str() {
            "mov" => {
                let source = insn.ops.get(1)?;
                if source.starts_with('[') || canon_reg(strip_size(source)).is_some() {
                    return None;
                }
                return Some((parse_imm(source)?, width));
            }
            "xor" | "sub" => {
                let source = insn.ops.get(1)?;
                if canon_reg(strip_size(source)) == Some(reg) {
                    return Some((0, width));
                }
                return None;
            }
            _ => return None,
        }
    }
    None
}

fn is_exit_syscall(module: &Module, index: usize, start: usize) -> bool {
    if module.insns[index].op != "syscall" {
        return false;
    }
    matches!(
        constant_in_register(module, index, start, "rax"),
        Some((60 | 231, _))
    )
}

fn check_function(
    module: &Module,
    position: usize,
    noreturn: &HashSet<usize>,
    expected: &HashMap<String, String>,
    mut diags: &mut Vec<Diag>,
) {
    let (start, end, name) = &module.funcs[position];
    let (start, end) = (*start, *end);
    if start >= end {
        return;
    }

    // Callee-saved registers: any write must be paired with a save somewhere in
    // the function, otherwise the caller sees a clobbered register.
    let mut saved: HashSet<&'static str> = HashSet::new();
    let mut written: Vec<(&'static str, usize)> = Vec::new();
    for index in start..end {
        let insn = &module.insns[index];
        if insn.op == "push" {
            if let Some(reg) = insn
                .ops
                .first()
                .and_then(|item| callee_saved(strip_size(item)))
            {
                saved.insert(reg);
            }
        }
        if insn.op == "mov" {
            if let (Some(destination), Some(source)) = (insn.ops.first(), insn.ops.get(1)) {
                if destination.starts_with('[') {
                    if let Some(reg) = callee_saved(strip_size(source)) {
                        saved.insert(reg);
                    }
                }
            }
        }
        if let Some(reg) = dest_register(insn) {
            if let Some(reg) = callee_saved(reg) {
                written.push((reg, insn.line));
            }
        }
        for reg in implicit_writes(&insn.op, insn.ops.len()) {
            if let Some(reg) = callee_saved(reg) {
                written.push((reg, insn.line));
            }
        }
    }
    let mut reported: HashSet<&'static str> = HashSet::new();
    for (reg, line) in written {
        if saved.contains(reg) || !reported.insert(reg) {
            continue;
        }
        diags.push(diag(
            "error",
            "E0707",
            line,
            format!(
                "`{name}` writes `{reg}` but never saves it; the System V ABI requires every callee-saved register to be preserved"
            ),
        ));
    }

    // Stack balance, per control-flow path.
    let mut states: Vec<Option<StackState>> = vec![None; end - start];
    let mut queue: VecDeque<usize> = VecDeque::new();
    states[0] = Some(StackState::default());
    queue.push_back(start);
    let mut steps = 0usize;
    let budget = (end - start) * 24 + 128;
    let mut settled = true;
    while let Some(index) = queue.pop_front() {
        steps += 1;
        if steps > budget {
            settled = false;
            break;
        }
        let Some(state) = states[index - start].clone() else {
            continue;
        };
        let insn = &module.insns[index];
        let line = insn.line;

        if matches!(insn.op.as_str(), "ret" | "retn" | "retf" | "iret" | "iretq") {
            if state.delta != 0 || !state.pushed.is_empty() {
                diags.push(diag(
                    "error",
                    "E0706",
                    line,
                    format!(
                        "`ret` in `{name}` leaves the stack unbalanced ({} byte(s), {}); the caller's frame is corrupted",
                        state.delta,
                        describe_pushes(&state.pushed)
                    ),
                ));
            }
            if let Some(ret_type) = expected.get(name).map(String::as_str) {
                if let Some((value, width)) = constant_in_register(module, index, start, "rax") {
                    if let Some((low, high)) = int_bounds(ret_type) {
                        let mask = if width >= 128 {
                            i128::MAX
                        } else {
                            (1i128 << width) - 1
                        };
                        let raw = value & mask;
                        let effective = if low < 0 && raw & (1i128 << (width - 1)) != 0 {
                            raw - (1i128 << width)
                        } else {
                            raw
                        };
                        if effective < low || effective > high {
                            diags.push(diag(
                                "error",
                                "E0708",
                                line,
                                format!(
                                    "`{name}` returns the constant {effective} but its declaration says `{ret_type}` ({low}..={high}); the caller reads the wrapped value"
                                ),
                            ));
                        }
                    }
                }
            }
            continue;
        }

        if matches!(insn.op.as_str(), "ud2" | "hlt" | "int3" | "iret") {
            continue;
        }
        if is_exit_syscall(module, index, start) {
            continue;
        }

        let mut next_state = state.clone();
        apply_stack_effect(insn, &mut next_state, &mut diags);

        // Frame-pointer arithmetic sets rsp to a computed value; the rest of
        // the path is not provable from the text, so stop instead of guessing.
        if insn.op == "lea"
            && canon_reg(strip_size(
                insn.ops.first().map_or("", |item| item.as_str()),
            )) == Some("rsp")
        {
            continue;
        }
        if insn.op == "mov"
            && canon_reg(strip_size(
                insn.ops.first().map_or("", |item| item.as_str()),
            )) == Some("rsp")
        {
            continue;
        }

        if is_unconditional_jump(&insn.op) {
            match target_of(module, insn) {
                Some(target) => {
                    let inside = target > start && target < end;
                    if !inside {
                        let target_function = module.func_of.get(target).copied().flatten();
                        let balancer = target_function
                            .map(|item| noreturn.contains(&item))
                            .unwrap_or(false);
                        if !balancer && (next_state.delta != 0 || !next_state.pushed.is_empty()) {
                            diags.push(diag(
                                "error",
                                "E0706",
                                line,
                                format!(
                                    "the tail `jmp` in `{name}` leaves the stack unbalanced ({} byte(s)); the target returns to the wrong address",
                                    next_state.delta
                                ),
                            ));
                        }
                        continue;
                    }
                    push_state(
                        &mut states,
                        &mut queue,
                        start,
                        target,
                        next_state,
                        module,
                        &mut diags,
                    );
                }
                None => {
                    diags.push(diag(
                        "warning",
                        "W0505",
                        line,
                        format!(
                            "`jmp` in `{name}` targets an expression the verifier cannot follow; the stack balance of that path is unproven"
                        ),
                    ));
                }
            }
            continue;
        }

        if is_conditional_jump(&insn.op) {
            if let Some(target) = target_of(module, insn) {
                if target > start && target < end {
                    let branch = next_state.clone();
                    push_state(
                        &mut states,
                        &mut queue,
                        start,
                        target,
                        branch,
                        module,
                        &mut diags,
                    );
                }
            }
        }

        if index + 1 < end {
            push_state(
                &mut states,
                &mut queue,
                start,
                index + 1,
                next_state,
                module,
                &mut diags,
            );
        } else if module.globals.contains(name) {
            // A shared internal label (not exported) may continue below this
            // region; falling into another exported function is a bug.
            let next_exported = module
                .funcs
                .get(position + 1)
                .map(|(_, _, next)| module.globals.contains(next))
                .unwrap_or(true);
            if next_exported {
                diags.push(diag(
                    "error",
                    "E0706",
                    line,
                    format!("execution falls through the end of the exported function `{name}` instead of returning"),
                ));
            }
        }
    }
    if !settled {
        diags.push(diag(
            "warning",
            "W0501",
            0,
            format!("the stack analysis of `{name}` did not settle: a loop changes rsp or an indirect jump hides the exit"),
        ));
    }

    // Overflow hazards in immediate and constant arithmetic: an immediate that
    // does not fit its destination register, or a division whose quotient does
    // not fit, traps or silently truncates at run time even though the Protea
    // declaration promises a value of the declared type.
    for index in start..end {
        let insn = &module.insns[index];
        if insn.op == "mov" {
            if let (Some(destination), Some(source)) = (insn.ops.first(), insn.ops.get(1)) {
                if let Some(imm) = parse_imm(source) {
                    if let Some(width) = reg_bits(strip_size(destination)) {
                        if width <= 64 && !fits_imm(imm, width) {
                            diags.push(diag(
                                "error",
                                "E0710",
                                insn.line,
                                format!(
                                    "`mov {destination}, {imm}` in `{name}`: the constant does not fit in a {width}-bit register and overflows"
                                ),
                            ));
                        }
                    }
                }
            }
        }
        if matches!(insn.op.as_str(), "add" | "sub" | "imul") {
            if let Some(imm) = insn.ops.get(1).and_then(|item| parse_imm(item)) {
                if let Some(reg) = insn.ops.first().map(|item| strip_size(item)).and_then(canon_reg) {
                    if let Some((value, width)) = constant_in_register(module, index, start, reg) {
                        let result = match insn.op.as_str() {
                            "add" => value.wrapping_add(imm),
                            "sub" => value.wrapping_sub(imm),
                            "imul" => value.wrapping_mul(imm),
                            _ => value,
                        };
                        let _ = result;
                        // Compute the exact (non-wrapping) result to detect overflow.
                        let exact: Option<i128> = match insn.op.as_str() {
                            "add" => value.checked_add(imm),
                            "sub" => value.checked_sub(imm),
                            "imul" => value.checked_mul(imm),
                            _ => Some(value),
                        };
                        if let Some(exact) = exact {
                            if width <= 64 && !fits_imm(exact, width) {
                                diags.push(diag(
                                    "warning",
                                    "W0506",
                                    insn.line,
                                    format!(
                                        "`{} {}, {}` in `{name}` overflows a {width}-bit value and wraps",
                                        insn.op, reg, imm
                                    ),
                                ));
                            }
                        } else {
                            diags.push(diag(
                                "warning",
                                "W0506",
                                insn.line,
                                format!(
                                    "`{} {}, {}` in `{name}` overflows a {width}-bit value and wraps",
                                    insn.op, reg, imm
                                ),
                            ));
                        }
                    }
                }
            }
        }
        if insn.op == "idiv" {
            let divisor_imm = insn.ops.first().and_then(|item| parse_imm(item));
            let divisor_is_minus_one = match divisor_imm {
                Some(-1) => true,
                None => insn
                    .ops
                    .first()
                    .map(|item| strip_size(item))
                    .and_then(canon_reg)
                    .map(|reg| {
                        matches!(constant_in_register(module, index, start, reg), Some((-1, _)))
                    })
                    .unwrap_or(false),
                _ => false,
            };
            if divisor_is_minus_one {
                if let Some((dividend, width)) = constant_in_register(module, index, start, "rax") {
                    if width <= 64 && dividend == -(1i128 << (width - 1)) {
                        diags.push(diag(
                            "error",
                            "E0711",
                            insn.line,
                            format!(
                                "`idiv` in `{name}` divides the minimum {width}-bit value by -1 and overflows"
                            ),
                        ));
                    }
                }
            }
        }
    }

    // Division by a literal zero and oversized shifts (kept as a separate pass).
    for index in start..end {
        let insn = &module.insns[index];
        match insn.op.as_str() {
            "div" | "idiv" => {
                let Some(divisor) = insn.ops.first() else {
                    continue;
                };
                let zero = parse_imm(divisor) == Some(0)
                    || canon_reg(strip_size(divisor))
                        .map(|reg| {
                            matches!(
                                constant_in_register(module, index, start, reg),
                                Some((0, _))
                            )
                        })
                        .unwrap_or(false);
                if zero {
                    diags.push(diag(
                        "error",
                        "E0709",
                        insn.line,
                        format!(
                            "`{}` in `{name}` divides by the literal zero and traps (#DE)",
                            insn.op
                        ),
                    ));
                }
            }
            "shl" | "shr" | "sar" | "sal" | "rol" | "ror" | "rcl" | "rcr" | "shld" | "shrd" => {
                let Some(destination) = insn.ops.first().map(|item| strip_size(item)) else {
                    continue;
                };
                let Some(width) = reg_bits(destination) else {
                    continue;
                };
                let Some(count) = insn.ops.get(1).and_then(|item| parse_imm(item)) else {
                    continue;
                };
                if count >= 0 && count >= width as i128 {
                    diags.push(diag(
                        "warning",
                        "W0504",
                        insn.line,
                        format!(
                            "`{} {destination}, {count}` in `{name}` shifts by at least the {width}-bit width, so the result wraps instead of overflowing",
                            insn.op
                        ),
                    ));
                }
            }
            _ => {}
        }
    }
}

fn push_state(
    states: &mut [Option<StackState>],
    queue: &mut VecDeque<usize>,
    start: usize,
    target: usize,
    candidate: StackState,
    module: &Module,
    diags: &mut Vec<Diag>,
) {
    match &mut states[target - start] {
        None => {
            states[target - start] = Some(candidate);
            queue.push_back(target);
        }
        Some(existing) => {
            if existing.signature() != candidate.signature() {
                diags.push(diag(
                    "error",
                    "E0706",
                    module.insns[target].line,
                    format!(
                        "two paths reach this point with different stack depths ({} byte(s) and {} byte(s)); the frame is not consistent",
                        existing.delta, candidate.delta
                    ),
                ));
            } else if existing.saved_mem != candidate.saved_mem {
                existing.saved_mem.extend(candidate.saved_mem.clone());
                queue.push_back(target);
            }
        }
    }
}

const FORBIDDEN_CALLS: [&str; 3] = ["sys_mmap", "sys_munmap", "sys_mremap"];

fn check_mapping(text: &str) -> Vec<Diag> {
    let mut diags = Vec::new();
    let lowered = text.to_ascii_lowercase();
    for needle in FORBIDDEN_CALLS {
        if let Some(position) = lowered.find(needle) {
            let line = lowered[..position].lines().count().max(1);
            diags.push(diag(
                "error",
                "E0704",
                line,
                "the module requests a memory mapping syscall; imported assembly must not map memory".to_string(),
            ));
        }
    }
    if let Some(line) = mapping_syscall_number(&lowered) {
        diags.push(diag(
            "error",
            "E0704",
            line,
            "the module sets eax to a mapping syscall number (9, 11 or 25); imported assembly must not map memory".to_string(),
        ));
    }
    diags
}

fn mapping_syscall_number(text: &str) -> Option<usize> {
    for (index, line) in text.lines().enumerate() {
        let code = line.split(';').next().unwrap_or("").trim();
        let Some(rest) = code.strip_prefix("mov") else {
            continue;
        };
        let mut parts = rest.splitn(2, ',');
        let destination = parts.next().unwrap_or("").trim();
        let source = parts.next().unwrap_or("").trim();
        if destination == "eax" && matches!(source, "9" | "11" | "25") {
            return Some(index + 1);
        }
    }
    None
}

fn noreturn_functions(module: &Module) -> HashSet<usize> {
    let mut noreturn: HashSet<usize> = HashSet::new();
    loop {
        let mut changed = false;
        for (position, (start, end, _)) in module.funcs.iter().enumerate() {
            if *start >= *end || noreturn.contains(&position) {
                continue;
            }
            let last = end - 1;
            let insn = &module.insns[last];
            let terminal = matches!(insn.op.as_str(), "ud2" | "hlt" | "int3" | "iret" | "iretq")
                || is_exit_syscall(module, last, *start)
                || (is_unconditional_jump(&insn.op)
                    && target_of(module, insn)
                        .and_then(|target| module.func_of.get(target).copied().flatten())
                        .map(|target| noreturn.contains(&target))
                        .unwrap_or(false))
                || (insn.op == "call"
                    && target_of(module, insn)
                        .and_then(|target| module.func_of.get(target).copied().flatten())
                        .map(|target| noreturn.contains(&target))
                        .unwrap_or(false));
            if terminal {
                noreturn.insert(position);
                changed = true;
            }
        }
        if !changed {
            break;
        }
    }
    noreturn
}

#[pyfunction]
pub fn verify_asm_module(
    text: String,
    exports: Vec<(String, String)>,
) -> Vec<(String, String, usize, String)> {
    let module = parse(&text);
    let mut diags = check_mapping(&text);
    let mut expected: HashMap<String, String> = HashMap::new();
    for (symbol, ret) in &exports {
        let lowered = symbol.to_ascii_lowercase();
        expected.insert(lowered.clone(), ret.clone());
        if !module.labels.contains_key(&lowered) && !module.globals.contains(&lowered) {
            diags.push(diag(
                "error",
                "E0705",
                1,
                format!("the module does not define the exported symbol `{symbol}` declared by the import"),
            ));
        }
    }
    let noreturn = noreturn_functions(&module);
    for position in 0..module.funcs.len() {
        check_function(&module, position, &noreturn, &expected, &mut diags);
    }
    let mut seen: HashSet<(String, &'static str, usize, String)> = HashSet::new();
    diags.retain(|item| seen.insert(item.clone()));
    diags.sort_by_key(|item| item.2);
    diags
        .into_iter()
        .map(|(severity, code, line, message)| (severity, code.to_string(), line, message))
        .collect()
}
