//! Batched port of the NASM peephole chunk rewrite.
//!
//! `protea/codegen/assembly.py` rewrites each function chunk independently and
//! re-runs the pass until the text stops changing. The rewrite is a long chain
//! of local patterns over a small instruction grammar, so it ports to Rust as a
//! pure function of the chunk text. The Python implementation stays as the
//! reference; callers select this one and tests compare the two outputs.

use pyo3::prelude::*;
use rayon::prelude::*;
use std::collections::{HashMap, HashSet};

/// One bit per 64-bit register family.
type Regs = u16;

const RAX: Regs = 1 << 0;
const RBX: Regs = 1 << 1;
const RCX: Regs = 1 << 2;
const RDX: Regs = 1 << 3;
const RSI: Regs = 1 << 4;
const RDI: Regs = 1 << 5;
const RBP: Regs = 1 << 6;
const RSP: Regs = 1 << 7;
const R8: Regs = 1 << 8;
const R9: Regs = 1 << 9;
const R10: Regs = 1 << 10;
const R11: Regs = 1 << 11;
const R12: Regs = 1 << 12;
const R13: Regs = 1 << 13;
const R14: Regs = 1 << 14;
const R15: Regs = 1 << 15;

const ALL_GPRS: Regs = 0xFFFF;
const CALLER_SAVED: Regs = RAX | RCX | RDX | RSI | RDI | R8 | R9 | R10 | R11;

fn alias_family(token: &str) -> Option<Regs> {
    Some(match token {
        "rax" | "eax" | "ax" | "al" | "ah" => RAX,
        "rbx" | "ebx" | "bx" | "bl" | "bh" => RBX,
        "rcx" | "ecx" | "cx" | "cl" | "ch" => RCX,
        "rdx" | "edx" | "dx" | "dl" | "dh" => RDX,
        "rsi" | "esi" | "si" | "sil" => RSI,
        "rdi" | "edi" | "di" | "dil" => RDI,
        "rbp" | "ebp" | "bp" | "bpl" => RBP,
        "rsp" | "esp" | "sp" | "spl" => RSP,
        "r8" | "r8d" | "r8w" | "r8b" => R8,
        "r9" | "r9d" | "r9w" | "r9b" => R9,
        "r10" | "r10d" | "r10w" | "r10b" => R10,
        "r11" | "r11d" | "r11w" | "r11b" => R11,
        "r12" | "r12d" | "r12w" | "r12b" => R12,
        "r13" | "r13d" | "r13w" | "r13b" => R13,
        "r14" | "r14d" | "r14w" | "r14b" => R14,
        "r15" | "r15d" | "r15w" | "r15b" => R15,
        _ => return None,
    })
}

/// True for the 64-bit spelling of a family (`rax`, `r10`, ...).
fn is_64_name(token: &str) -> bool {
    matches!(
        token,
        "rax" | "rbx" | "rcx" | "rdx" | "rsi" | "rdi" | "rbp" | "rsp" | "r8" | "r9" | "r10" | "r11" | "r12" | "r13" | "r14" | "r15"
    )
}

fn is_legacy32(token: &str) -> bool {
    matches!(token, "eax" | "ebx" | "ecx" | "edx" | "esi" | "edi" | "ebp" | "esp")
}

fn is_legacy16(token: &str) -> bool {
    matches!(token, "ax" | "bx" | "cx" | "dx" | "si" | "di" | "bp" | "sp")
}

/// The `[a-z][a-z0-9]*` tokens of an operand.
fn tokens(operand: &str) -> Vec<&str> {
    let bytes = operand.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_lowercase() {
            let start = i;
            while i < bytes.len() && (bytes[i].is_ascii_lowercase() || bytes[i].is_ascii_digit()) {
                i += 1;
            }
            out.push(&operand[start..i]);
        } else {
            i += 1;
        }
    }
    out
}

/// The 64-bit register families named by an operand.
fn gpr_tokens(operand: &str) -> Regs {
    let mut mask = 0;
    for token in tokens(operand) {
        if let Some(family) = alias_family(token) {
            mask |= family;
        }
    }
    mask
}

/// Bit width of the first alias of `family` written by `operand`.
fn register_write_width(operand: &str, family: Regs) -> u32 {
    for token in tokens(operand) {
        if alias_family(token) != Some(family) {
            continue;
        }
        if is_64_name(token) {
            return 64;
        }
        if is_legacy32(token) || token.ends_with('d') {
            return 32;
        }
        if is_legacy16(token) || token.ends_with('w') {
            return 16;
        }
        return 8;
    }
    0
}

fn is_alnum_lower(byte: u8) -> bool {
    byte.is_ascii_lowercase() || byte.is_ascii_digit()
}

/// `re.search(r"(?<![a-z0-9])REGISTER(?![a-z0-9])", operand)`.
fn reads_register(operand: &str, register: &str) -> bool {
    let hay = operand.as_bytes();
    let needle = register.as_bytes();
    if needle.is_empty() || needle.len() > hay.len() {
        return false;
    }
    let mut i = 0;
    while i + needle.len() <= hay.len() {
        if &hay[i..i + needle.len()] == needle {
            let before_ok = i == 0 || !is_alnum_lower(hay[i - 1]);
            let end = i + needle.len();
            let after_ok = end >= hay.len() || !is_alnum_lower(hay[end]);
            if before_ok && after_ok {
                return true;
            }
        }
        i += 1;
    }
    false
}

/// Split one NASM line into its mnemonic and comma-separated operands.
fn split_assembly(line: &str) -> Option<(String, Vec<String>)> {
    let body = line.trim();
    if body.is_empty() || body.ends_with(':') || body.starts_with(';') {
        return None;
    }
    let mut parts = body.splitn(2, char::is_whitespace);
    let mnemonic = parts.next().unwrap_or("").to_lowercase();
    let operands = match parts.next() {
        Some(rest) => rest.split(',').map(|o| o.trim().to_lowercase()).collect(),
        None => Vec::new(),
    };
    Some((mnemonic, operands))
}

const FLAG_WRITING_MNEMONICS: &[&str] = &[
    "add", "sub", "cmp", "test", "and", "or", "xor", "inc", "dec", "neg", "imul", "mul", "idiv", "div", "shl",
    "shr", "sar", "sal", "adc", "sbb", "rol", "ror", "rcl", "rcr", "bt", "bts", "btr", "btc", "popcnt", "lzcnt",
    "tzcnt",
];

const REGISTER_OVERWRITES: &[&str] = &["mov", "movabs", "movzx", "movsx", "movsxd", "lea", "pop"];

const FOLDABLE_RAX_ALU: &[&str] = &["add", "sub", "and", "or", "xor", "shl", "shr", "sar", "imul"];

const IMPLICIT_RAX_CONSUMERS: &[&str] = &[
    "mul", "imul", "div", "idiv", "cdq", "cqo", "cwd", "cdqe", "cwde", "cbw", "ret", "leave", "syscall", "stosb",
    "stosd", "stosq", "movsb", "movsd", "movsq", "scasb", "scasd", "scasq", "lodsb", "lodsd", "lodsq",
];

const RAX_OVERWRITE_MNEMONICS: &[&str] = &["mov", "movabs", "movzx", "movsx", "movsxd", "lea", "pop"];

fn in_list(list: &[&str], value: &str) -> bool {
    list.contains(&value)
}

fn gpr32(name: &str) -> Option<&'static str> {
    Some(match name {
        "rax" => "eax",
        "rbx" => "ebx",
        "rcx" => "ecx",
        "rdx" => "edx",
        "rsi" => "esi",
        "rdi" => "edi",
        "rbp" => "ebp",
        "rsp" => "esp",
        "r8" => "r8d",
        "r9" => "r9d",
        "r10" => "r10d",
        "r11" => "r11d",
        "r12" => "r12d",
        "r13" => "r13d",
        "r14" => "r14d",
        "r15" => "r15d",
        _ => return None,
    })
}

fn gpr64_from_32(name: &str) -> Option<&'static str> {
    Some(match name {
        "eax" => "rax",
        "ebx" => "rbx",
        "ecx" => "rcx",
        "edx" => "rdx",
        "esi" => "rsi",
        "edi" => "rdi",
        "ebp" => "rbp",
        "esp" => "rsp",
        "r8d" => "r8",
        "r9d" => "r9",
        "r10d" => "r10",
        "r11d" => "r11",
        "r12d" => "r12",
        "r13d" => "r13",
        "r14d" => "r14",
        "r15d" => "r15",
        _ => return None,
    })
}

fn gpr8(name: &str) -> Option<&'static str> {
    Some(match name {
        "rax" => "al",
        "rbx" => "bl",
        "rcx" => "cl",
        "rdx" => "dl",
        "rsi" => "sil",
        "rdi" => "dil",
        "rbp" => "bpl",
        "rsp" => "spl",
        "r8" => "r8b",
        "r9" => "r9b",
        "r10" => "r10b",
        "r11" => "r11b",
        "r12" => "r12b",
        "r13" => "r13b",
        "r14" => "r14b",
        "r15" => "r15b",
        _ => return None,
    })
}

fn is_peephole_gpr(name: &str) -> bool {
    is_64_name(name)
}

fn numbered_alias(name: &str, suffix: char) -> bool {
    let Some(stem) = name.strip_suffix(suffix) else {
        return false;
    };
    let digits = stem.strip_prefix('r').unwrap_or("");
    !digits.is_empty()
        && digits.chars().all(|c| c.is_ascii_digit())
        && (8..=15).contains(&digits.parse::<u32>().unwrap_or(0))
}

fn is_dword_gpr(name: &str) -> bool {
    is_legacy32(name) || numbered_alias(name, 'd')
}

fn is_word_gpr(name: &str) -> bool {
    is_legacy16(name) || numbered_alias(name, 'w')
}

fn is_byte_gpr(name: &str) -> bool {
    matches!(name, "al" | "bl" | "cl" | "dl" | "sil" | "dil" | "bpl" | "spl")
        || numbered_alias(name, 'b')
}

fn is_arg_register(name: &str) -> bool {
    matches!(name, "rdi" | "rsi" | "rdx" | "rcx" | "r8" | "r9")
}

fn inverted_jcc(mnemonic: &str) -> Option<&'static str> {
    Some(match mnemonic {
        "je" => "jne",
        "jz" => "jnz",
        "jne" => "je",
        "jnz" => "jz",
        "jl" => "jge",
        "jle" => "jg",
        "jg" => "jle",
        "jge" => "jl",
        "jb" => "jae",
        "jbe" => "ja",
        "ja" => "jbe",
        "jae" => "jb",
        "js" => "jns",
        "jns" => "js",
        _ => return None,
    })
}

/// Return the `(uses, defs)` register families of one instruction.
fn instruction_registers(mnemonic: &str, operands: &[String]) -> (Regs, Regs) {
    if matches!(mnemonic, "lock" | "rep" | "repe" | "repne" | "repz" | "repnz") {
        if operands.is_empty() {
            return (0, 0);
        }
        let first = operands[0].as_str();
        let mut inner: Vec<String> = Vec::new();
        let mut split = first.splitn(2, char::is_whitespace);
        let inner_mnemonic = split.next().unwrap_or("").to_string();
        if let Some(rest) = split.next() {
            inner.extend(rest.split(',').map(|o| o.trim().to_string()));
        }
        inner.extend(operands[1..].iter().cloned());
        let (mut uses, mut defs) = instruction_registers(&inner_mnemonic, &inner);
        if mnemonic != "lock" {
            uses |= RCX;
            defs |= RCX;
        }
        return (uses, defs);
    }
    if matches!(mnemonic, "push" | "pushf" | "pushfq") {
        let mut uses = 0;
        for operand in operands {
            uses |= gpr_tokens(operand);
        }
        return (uses, RSP);
    }
    if matches!(mnemonic, "pop" | "popf" | "popfq") {
        let defs = RSP;
        if let Some(first) = operands.first() {
            if first.contains('[') {
                return (gpr_tokens(first), defs);
            }
            return (RSP, defs | gpr_tokens(first));
        }
        return (RSP, defs);
    }
    if mnemonic == "leave" {
        return (RBP, RBP | RSP);
    }
    if mnemonic == "enter" {
        return (RSP, RBP | RSP);
    }
    if mnemonic == "xchg" {
        let mut uses = 0;
        for operand in operands {
            uses |= gpr_tokens(operand);
        }
        let mut defs = 0;
        for operand in operands {
            if operand.contains('[') {
                continue;
            }
            for token in tokens(operand) {
                if let Some(family) = alias_family(token) {
                    if register_write_width(operand, family) >= 32 {
                        defs |= family;
                    }
                }
            }
        }
        return (uses, defs);
    }
    if matches!(mnemonic, "xadd" | "cmpxchg") {
        let mut uses = 0;
        for operand in operands {
            uses |= gpr_tokens(operand);
        }
        let mut defs = 0;
        if let Some(first) = operands.first() {
            if !first.contains('[') {
                let families = gpr_tokens(first);
                let mut partial = 0;
                for token in tokens(first) {
                    if let Some(family) = alias_family(token) {
                        if register_write_width(first, family) < 32 {
                            partial |= family;
                        }
                    }
                }
                defs |= families & !partial;
            }
        }
        if mnemonic == "cmpxchg" {
            uses |= RAX;
            let mut width = 0;
            for operand in operands {
                if operand.contains('[') {
                    continue;
                }
                for token in tokens(operand) {
                    if let Some(family) = alias_family(token) {
                        width = width.max(register_write_width(operand, family));
                    }
                }
            }
            if width >= 32 {
                defs |= RAX;
            }
        }
        return (uses, defs);
    }
    if matches!(mnemonic, "cmpxchg8b" | "cmpxchg16b") {
        return (RAX | RDX | RBX | RCX, RAX | RDX);
    }
    if matches!(mnemonic, "rdtsc" | "rdtscp") {
        let defs = if mnemonic == "rdtscp" { RAX | RDX | RCX } else { RAX | RDX };
        return (0, defs);
    }
    if mnemonic == "cpuid" {
        return (RAX | RCX, RAX | RBX | RCX | RDX);
    }
    if matches!(mnemonic, "loop" | "loope" | "loopne" | "loopz" | "loopnz") {
        return (RCX, RCX);
    }
    if operands.is_empty() && matches!(mnemonic, "movsb" | "movsw" | "movsd" | "movsq") {
        return (RSI | RDI, RSI | RDI);
    }
    if operands.is_empty() && matches!(mnemonic, "stosb" | "stosw" | "stosd" | "stosq") {
        return (RAX | RDI, RDI);
    }
    if operands.is_empty() && matches!(mnemonic, "lodsb" | "lodsw") {
        return (RSI | RAX, RSI);
    }
    if operands.is_empty() && matches!(mnemonic, "lodsd" | "lodsq") {
        return (RSI, RSI | RAX);
    }
    if operands.is_empty() && matches!(mnemonic, "scasb" | "scasw" | "scasd" | "scasq") {
        return (RAX | RDI, RDI);
    }
    if operands.is_empty() && matches!(mnemonic, "cmpsb" | "cmpsw" | "cmpsd" | "cmpsq") {
        return (RSI | RDI, RSI | RDI);
    }
    if mnemonic == "int" && operands.len() == 1 && operands[0] == "0x80" {
        return (RAX | RBX | RCX | RDX | RSI | RDI | RBP, CALLER_SAVED);
    }
    if mnemonic == "syscall" {
        return (RAX | RDI | RSI | RDX, RAX | RCX | R11);
    }
    if mnemonic == "call" {
        return (CALLER_SAVED, CALLER_SAVED);
    }
    if mnemonic == "ret" {
        return (RAX | RDX, 0);
    }
    if mnemonic == "ud2" {
        return (0, 0);
    }
    if matches!(mnemonic, "mul" | "imul") && operands.len() == 1 {
        return (RAX | gpr_tokens(&operands[0]), RAX | RDX);
    }
    if matches!(mnemonic, "mul" | "imul") && operands.len() == 3 {
        let uses = gpr_tokens(&operands[1]) | gpr_tokens(&operands[2]);
        return (uses, gpr_tokens(&operands[0]));
    }
    if matches!(mnemonic, "mul" | "imul") && operands.len() == 2 {
        let mut uses = 0;
        for operand in operands {
            uses |= gpr_tokens(operand);
        }
        return (uses, gpr_tokens(&operands[0]));
    }
    if matches!(mnemonic, "div" | "idiv") {
        let rhs = operands.first().map(|o| gpr_tokens(o)).unwrap_or(0);
        return (RAX | RDX | rhs, RAX | RDX);
    }
    if matches!(mnemonic, "cdq" | "cqo" | "cdqe" | "cbw" | "cwd") {
        return (RAX, RDX);
    }
    if in_list(IMPLICIT_RAX_CONSUMERS, mnemonic) {
        return (CALLER_SAVED, CALLER_SAVED);
    }
    let mut uses = 0;
    let mut defs = 0;
    let zeroing = matches!(mnemonic, "xor" | "sub")
        && operands.len() == 2
        && operands[0] == operands[1];
    for (position, operand) in operands.iter().enumerate() {
        let families = gpr_tokens(operand);
        if position == 0 && !operand.contains('[') && families != 0 {
            let mut partial = 0;
            for token in tokens(operand) {
                if let Some(family) = alias_family(token) {
                    if register_write_width(operand, family) < 32 {
                        partial |= family;
                    }
                }
            }
            defs |= families & !partial;
            uses |= partial;
            if !in_list(REGISTER_OVERWRITES, mnemonic) && !zeroing {
                uses |= families;
            }
        } else {
            uses |= families;
        }
    }
    (uses, defs)
}

fn line_registers(line: &str) -> Option<(Regs, Regs)> {
    let (mnemonic, operands) = split_assembly(line)?;
    Some(instruction_registers(&mnemonic, &operands))
}

/// Registers live immediately after each line, from a CFG dataflow pass.
fn live_after_lines(source: &[&str]) -> Vec<Regs> {
    let mut live_after = vec![ALL_GPRS; source.len()];
    let mut blocks: Vec<Vec<usize>> = Vec::new();
    let mut label_blocks: HashMap<String, usize> = HashMap::new();
    let mut pending_labels: Vec<String> = Vec::new();
    let mut start_block = true;
    for (index, line) in source.iter().enumerate() {
        let body = line.trim();
        if body.is_empty() || body.starts_with(';') {
            continue;
        }
        if body.ends_with(':') {
            pending_labels.push(body[..body.len() - 1].to_lowercase());
            start_block = true;
            continue;
        }
        if start_block {
            blocks.push(Vec::new());
            for label in &pending_labels {
                label_blocks.insert(label.clone(), blocks.len() - 1);
            }
            pending_labels.clear();
            start_block = false;
        }
        blocks.last_mut().expect("a block exists").push(index);
        let mnemonic = body.split_whitespace().next().unwrap_or("").to_lowercase();
        if mnemonic.starts_with('j') || mnemonic == "ret" || mnemonic == "ud2" {
            start_block = true;
        }
    }
    if blocks.is_empty() {
        return live_after;
    }
    let mut successors: Vec<Vec<usize>> = Vec::new();
    let mut external_jump_blocks: HashSet<usize> = HashSet::new();
    for (position, block) in blocks.iter().enumerate() {
        let mut targets: Vec<usize> = Vec::new();
        if let Some(last_line) = block.last() {
            if let Some((mnemonic, operands)) = split_assembly(source[*last_line]) {
                if mnemonic == "jmp" && operands.len() == 1 && label_blocks.contains_key(&operands[0]) {
                    targets.push(label_blocks[&operands[0]]);
                } else if mnemonic == "jmp" {
                    external_jump_blocks.insert(position);
                } else if mnemonic.starts_with('j') {
                    if let Some(first) = operands.first() {
                        if let Some(target) = label_blocks.get(first) {
                            targets.push(*target);
                        }
                    }
                    if position + 1 < blocks.len() {
                        targets.push(position + 1);
                    }
                } else if mnemonic != "ret" && mnemonic != "ud2" && position + 1 < blocks.len() {
                    targets.push(position + 1);
                }
            }
        }
        successors.push(targets);
    }
    let mut block_uses: Vec<Regs> = Vec::new();
    let mut block_defs: Vec<Regs> = Vec::new();
    for block in &blocks {
        let mut uses = 0;
        let mut defs = 0;
        for index in block.iter().rev() {
            if let Some((line_uses, line_defs)) = line_registers(source[*index]) {
                uses = (uses & !line_defs) | line_uses;
                defs |= line_defs;
            }
        }
        block_uses.push(uses);
        block_defs.push(defs);
    }
    let mut live_in = vec![0; blocks.len()];
    let mut live_out = vec![0; blocks.len()];
    let mut changed = true;
    while changed {
        changed = false;
        for position in (0..blocks.len()).rev() {
            let mut outgoing = if external_jump_blocks.contains(&position) { ALL_GPRS } else { 0 };
            for target in &successors[position] {
                outgoing |= live_in[*target];
            }
            let incoming = block_uses[position] | (outgoing & !block_defs[position]);
            if incoming != live_in[position] || outgoing != live_out[position] {
                live_in[position] = incoming;
                live_out[position] = outgoing;
                changed = true;
            }
        }
    }
    for (position, block) in blocks.iter().enumerate() {
        let mut running = live_out[position];
        for index in block.iter().rev() {
            live_after[*index] = running;
            if let Some((line_uses, line_defs)) = line_registers(source[*index]) {
                running = (running & !line_defs) | line_uses;
            }
        }
    }
    live_after
}

fn register_live_after(live_after: &[Regs], index: usize, register: &str) -> bool {
    if index >= live_after.len() {
        return true;
    }
    match alias_family(register) {
        Some(family) => live_after[index] & family != 0,
        None => true,
    }
}

/// True when the flags left by line `start - 1` are replaced before any read.
fn flags_replaced_before_read(source: &[&str], start: usize, labels: &HashMap<String, usize>) -> bool {
    let mut index = start;
    let mut hops = 0;
    while index < source.len() {
        let line = source[index];
        let stripped = line.trim();
        if stripped.is_empty() || stripped.starts_with(';') {
            index += 1;
            continue;
        }
        if stripped.ends_with(':') {
            index += 1;
            continue;
        }
        let (mnemonic, operands) = match split_assembly(line) {
            Some(parsed) => parsed,
            None => return false,
        };
        if mnemonic == "jmp" && operands.len() == 1 && hops < 8 {
            if let Some(target) = labels.get(&operands[0]) {
                index = *target;
                hops += 1;
                continue;
            }
        }
        return in_list(FLAG_WRITING_MNEMONICS, &mnemonic);
    }
    true
}

/// True when RAX is provably rewritten before any later read.
fn rax_dead_after(source: &[&str], start: usize) -> bool {
    for line in &source[start.min(source.len())..] {
        let (mnemonic, operands) = match split_assembly(line) {
            Some(parsed) => parsed,
            None => return false,
        };
        if operands.is_empty() && mnemonic != "call" {
            return false;
        }
        let mut implicit_rax = in_list(IMPLICIT_RAX_CONSUMERS, &mnemonic);
        if mnemonic == "mul" || mnemonic == "imul" {
            implicit_rax = operands.len() == 1;
        }
        if implicit_rax && !operands.iter().any(|operand| reads_register(operand, "rax")) {
            return false;
        }
        if mnemonic == "call" {
            return !operands.iter().any(|operand| reads_register(operand, "rax"));
        }
        let reads_rax = operands.iter().any(|operand| reads_register(operand, "rax"));
        if in_list(RAX_OVERWRITE_MNEMONICS, &mnemonic) && operands[0] == "rax" {
            return true;
        }
        if matches!(mnemonic.as_str(), "xor" | "sub")
            && operands.len() == 2
            && operands[0] == operands[1]
            && (operands[0] == "rax" || operands[0] == "eax")
        {
            return true;
        }
        if reads_rax {
            return false;
        }
    }
    false
}

/// True when `register` is rewritten before any later instruction reads it.
fn register_dead_after(source: &[&str], start: usize, register: &str) -> bool {
    let family = match alias_family(register) {
        Some(family) => family,
        None => return false,
    };
    for line in &source[start.min(source.len())..] {
        let (mnemonic, operands) = match split_assembly(line) {
            Some(parsed) => parsed,
            None => return false,
        };
        if operands.is_empty() {
            return false;
        }
        let (uses, defs) = instruction_registers(&mnemonic, &operands);
        if uses & family != 0 {
            return false;
        }
        if defs & family != 0 && register_write_width(&operands[0], family) >= 32 {
            return true;
        }
    }
    false
}

/// Parse a NASM-style integer the way Python's `int(text, 0)` does.
fn parse_int_auto(text: &str) -> Option<i128> {
    let text = text.trim();
    if text.is_empty() {
        return None;
    }
    let (negative, rest) = match text.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => match text.strip_prefix('+') {
            Some(rest) => (false, rest),
            None => (false, text),
        },
    };
    let (radix, digits) = if let Some(rest) = rest.strip_prefix("0x").or_else(|| rest.strip_prefix("0X")) {
        (16, rest)
    } else if let Some(rest) = rest.strip_prefix("0o").or_else(|| rest.strip_prefix("0O")) {
        (8, rest)
    } else if let Some(rest) = rest.strip_prefix("0b").or_else(|| rest.strip_prefix("0B")) {
        (2, rest)
    } else {
        (10, rest)
    };
    if digits.is_empty() || digits.starts_with('_') || digits.ends_with('_') {
        return None;
    }
    let cleaned: String = digits.chars().filter(|c| *c != '_').collect();
    if radix == 10 && cleaned.len() > 1 && cleaned.starts_with('0') && !cleaned.chars().all(|c| c == '0') {
        return None;
    }
    let mut value: i128 = 0;
    for ch in cleaned.chars() {
        let digit = ch.to_digit(radix)?;
        value = value.checked_mul(i128::from(radix))?.checked_add(i128::from(digit))?;
    }
    Some(if negative { -value } else { value })
}

/// True when an assembly immediate is a plain integer that fits 32 bits.
fn fits_in_u32(operand: &str) -> bool {
    match parse_int_auto(operand) {
        Some(value) => (0..=0xFFFF_FFFFi128).contains(&value),
        None => false,
    }
}

/// `re.fullmatch(r"-?(?:0x[0-9a-fA-F]+|\d+)", text)`.
fn is_signed_integer(text: &str) -> bool {
    let body = text.strip_prefix('-').unwrap_or(text);
    if body.is_empty() {
        return false;
    }
    if let Some(rest) = body.strip_prefix("0x").or_else(|| body.strip_prefix("0X")) {
        return !rest.is_empty() && rest.chars().all(|c| c.is_ascii_hexdigit());
    }
    body.chars().all(|c| c.is_ascii_digit())
}

/// `re.fullmatch(r"0x[0-9a-fA-F]+|\d+", text)`.
fn is_plain_integer(text: &str) -> bool {
    if let Some(rest) = text.strip_prefix("0x").or_else(|| text.strip_prefix("0X")) {
        return !rest.is_empty() && rest.chars().all(|c| c.is_ascii_hexdigit());
    }
    !text.is_empty() && text.chars().all(|c| c.is_ascii_digit())
}

/// `re.fullmatch(r"(?:byte|word|dword|qword) \[rbp - \d+\]", text)`.
fn is_width_slot(text: &str) -> bool {
    for width in ["byte", "word", "dword", "qword"] {
        if let Some(rest) = text.strip_prefix(width) {
            if let Some(rest) = rest.strip_prefix(" [rbp - ") {
                if let Some(digits) = rest.strip_suffix(']') {
                    return !digits.is_empty() && digits.chars().all(|c| c.is_ascii_digit());
                }
            }
        }
    }
    false
}

/// `re.fullmatch(r"(?:byte|word|dword|qword) \[rax\]", text)`.
fn width_deref_rax(text: &str) -> bool {
    ["byte [rax]", "word [rax]", "dword [rax]", "qword [rax]"].contains(&text)
}

/// `re.fullmatch(r"\s*lea\s+rax,\s*\[rbp\s*-\s*(\d+)\]\s*", line)`.
fn lea_rax_rbp_offset(line: &str) -> Option<i64> {
    let body = line.trim();
    let rest = body.strip_prefix("lea")?;
    if !rest.starts_with(char::is_whitespace) {
        return None;
    }
    let rest = rest.trim_start();
    let rest = rest.strip_prefix("rax")?;
    let rest = rest.strip_prefix(',')?;
    let rest = rest.trim_start();
    let rest = rest.strip_prefix('[')?;
    let rest = rest.strip_prefix("rbp")?;
    let rest = rest.trim_start();
    let rest = rest.strip_prefix('-')?;
    let rest = rest.trim_start();
    let digits: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
    if digits.is_empty() {
        return None;
    }
    let rest = &rest[digits.len()..];
    let rest = rest.trim_start();
    let rest = rest.strip_prefix(']')?;
    if !rest.trim().is_empty() {
        return None;
    }
    digits.parse::<i64>().ok()
}

fn indent_of(line: &str) -> &str {
    &line[..line.len() - line.trim_start().len()]
}

const IMPLICIT_EFFECT_MNEMONICS: &[&str] = &[
    "mul", "imul", "div", "idiv", "cdq", "cqo", "cwd", "cdqe", "cwde", "cbw", "ret", "leave", "syscall", "stosb",
    "stosd", "stosq", "movsb", "movsd", "movsq", "scasb", "scasd", "scasq", "lodsb", "lodsd", "lodsq", "popf",
    "popfq", "int", "loop", "loope", "loopne", "rep", "repe", "repne",
];

/// Every `[rbp - N]` address a line names.
fn slot_addresses(line: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut rest = line;
    while let Some(start) = rest.find("[rbp - ") {
        match rest[start..].find(']') {
            Some(offset) => {
                out.push(rest[start..start + offset + 1].to_string());
                rest = &rest[start + offset + 1..];
            }
            None => break,
        }
    }
    out
}

/// True when the operand spells a `qword [rbp - N]` frame slot.
fn frame_slot(operand: &str) -> bool {
    for prefix in ["byte [rbp - ", "word [rbp - ", "dword [rbp - ", "qword [rbp - "] {
        if let Some(rest) = operand.strip_prefix(prefix) {
            if let Some(digits) = rest.strip_suffix(']') {
                if !digits.is_empty() && digits.bytes().all(|byte| byte.is_ascii_digit()) {
                    return true;
                }
            }
        }
    }
    false
}

/// True when the line touches that register family only through `name`.
///
/// A rename replaces whole 64-bit tokens; a line that reads or writes the same
/// family through another alias (`al`, `eax`) would keep pointing at the old
/// register.
fn names_family_only_as(line: &str, family: Regs, name: &str) -> bool {
    for token in tokens(line) {
        if alias_family(token) == Some(family) && token != name {
            return false;
        }
    }
    true
}

/// Rename the whole-token occurrences of one register in a line.
fn rename_register(line: &str, old: &str, new: &str) -> String {
    let bytes = line.as_bytes();
    let needle = old.as_bytes();
    let mut out = String::with_capacity(line.len());
    let mut i = 0;
    while i < bytes.len() {
        if i + needle.len() <= bytes.len()
            && &bytes[i..i + needle.len()] == needle
            && (i == 0 || !is_alnum_lower(bytes[i - 1]))
            && (i + needle.len() >= bytes.len() || !is_alnum_lower(bytes[i + needle.len()]))
        {
            out.push_str(new);
            i += needle.len();
        } else {
            out.push(bytes[i] as char);
            i += 1;
        }
    }
    out
}

/// True when the register is overwritten before any later instruction reads it.
///
/// Unlike `register_dead_after`, a `call` kills the caller-saved registers
/// instead of reading them: a value handed to a call dies right after it, which
/// is what lets the copy-out rule fire on a call argument.
fn scratch_dead_after(source: &[&str], start: usize, register: &str) -> bool {
    let family = match alias_family(register) {
        Some(family) => family,
        None => return false,
    };
    for line in source.iter().skip(start) {
        let (mnemonic, operands) = match split_assembly(line) {
            Some(parsed) => parsed,
            None => return false,
        };
        if mnemonic == "call" {
            // An indirect call through the register reads it.
            if operands.first().is_some_and(|target| gpr_tokens(target) & family != 0) {
                return false;
            }
            return CALLER_SAVED & family != 0;
        }
        if operands.is_empty() {
            return false;
        }
        let (uses, defs) = instruction_registers(&mnemonic, &operands);
        if uses & family != 0 {
            return false;
        }
        if defs & family != 0 && register_write_width(&operands[0], family) >= 32 {
            return true;
        }
    }
    false
}

/// Fold `mov R, S / <ops on R> / mov D, R` into `<ops on D>`.
///
/// Returns the renamed lines and the index just past the final copy. The block
/// must be straight-line, the destination must not appear before it receives
/// the value, and the built register must be dead after the copy, so the rename
/// cannot change what a later instruction sees.
fn copy_out_window(source: &[&str], start: usize) -> Option<(Vec<String>, usize)> {
    let (mnemonic, operands) = split_assembly(source[start])?;
    if mnemonic != "mov" || operands.len() != 2 {
        return None;
    }
    let scratch = operands[0].as_str();
    let initial = operands[1].as_str();
    if !is_64_name(scratch) || scratch == "rsp" || scratch == "rbp" {
        return None;
    }
    if !is_64_name(initial) || initial == "rsp" || initial == "rbp" || initial == scratch {
        return None;
    }
    for end in start + 1..(start + 9).min(source.len()) {
        let (line_mnemonic, line_operands) = split_assembly(source[end])?;
        if line_mnemonic.starts_with('j') || matches!(line_mnemonic.as_str(), "ret" | "ud2" | "call") {
            return None;
        }
        if line_mnemonic != "mov" || line_operands.len() != 2 || line_operands[1] != scratch {
            continue;
        }
        let destination = line_operands[0].as_str();
        if !is_64_name(destination) || destination == "rsp" || destination == "rbp" || destination == scratch {
            return None;
        }
        let destination_family = alias_family(destination).unwrap_or(0);
        if (start..end).any(|index| gpr_tokens(source[index]) & destination_family != 0) {
            return None;
        }
        // Lines that leave the built register alone stay as they are. One that
        // names it must name the 64-bit spelling the rename covers, and write
        // it through that same spelling: `movzx eax, byte [rax]` builds the
        // value in RAX, so a rename would lose it.
        let scratch_family = alias_family(scratch).unwrap_or(0);
        for hole_line in &source[start + 1..end] {
            let (hole_mnemonic, hole_operands) = split_assembly(hole_line)?;
            if gpr_tokens(hole_line) & scratch_family != 0 {
                if !reads_register(hole_line, scratch) {
                    return None;
                }
                if !names_family_only_as(hole_line, scratch_family, scratch) {
                    return None;
                }
                // An address built from the value is not a value use: moving the
                // address work to another register changes it.
                if hole_line.contains('[') {
                    return None;
                }
                let defs = instruction_registers(&hole_mnemonic, &hole_operands).1;
                if defs & scratch_family != 0 && hole_operands[0] != scratch {
                    return None;
                }
                continue;
            }
            if hole_operands.is_empty() || in_list(IMPLICIT_EFFECT_MNEMONICS, &hole_mnemonic) {
                return None;
            }
        }
        if !scratch_dead_after(source, end + 1, scratch) {
            return None;
        }
        let renamed = (start..end)
            .map(|index| rename_register(source[index], scratch, destination))
            .collect();
        return Some((renamed, end + 1));
    }
    None
}

/// Read a just-stored frame slot from the register that filled it.
fn forward_stored_slots(source: &[&str]) -> Vec<String> {
    // Count by frame address, not by spelling: the same slot can be written
    // with a different size prefix, and that reader must stop the fold.
    let mut chunk_mentions: HashMap<String, u32> = HashMap::new();
    for line in source {
        for address in slot_addresses(line) {
            *chunk_mentions.entry(address).or_insert(0) += 1;
        }
    }

    let mut replacements: HashMap<usize, Vec<String>> = HashMap::new();
    let mut dropped: HashSet<usize> = HashSet::new();
    for (start, line) in source.iter().enumerate() {
        let (mnemonic, operands) = match split_assembly(line) {
            Some(parsed) => parsed,
            None => continue,
        };
        if mnemonic != "mov" || operands.len() != 2 {
            continue;
        }
        let slot = operands[0].as_str();
        let stored = operands[1].as_str();
        if !frame_slot(slot) || !is_64_name(stored) || stored == "rsp" || stored == "rbp" {
            continue;
        }
        for end in start + 1..(start + 5).min(source.len()) {
            let (line_mnemonic, line_operands) = match split_assembly(source[end]) {
                Some(parsed) => parsed,
                None => break,
            };
            if line_mnemonic.starts_with('j') || matches!(line_mnemonic.as_str(), "ret" | "ud2" | "call") {
                break;
            }
            if line_mnemonic != "mov" || line_operands.len() != 2 || line_operands[1] != slot {
                continue;
            }
            let destination = line_operands[0].as_str();
            if !is_64_name(destination) || destination == "rsp" || destination == "rbp" || destination == stored {
                break;
            }
            let destination_family = alias_family(destination).unwrap_or(0);
            if (start..end).any(|index| gpr_tokens(source[index]) & destination_family != 0) {
                break;
            }
            let stored_family = alias_family(stored).unwrap_or(0);
            let address = slot.split_once(' ').map(|(_, rest)| rest.trim()).unwrap_or(slot);
            if (start + 1..end).any(|index| {
                slot_addresses(source[index]).iter().any(|found| found == address)
                    || defs_of(source[index]) & stored_family != 0
            }) {
                break;
            }
            let mut replacement = Vec::new();
            if chunk_mentions.get(address).copied().unwrap_or(0) > 2 {
                replacement.push((*line).to_string());
            }
            replacement.push(format!("{indent}mov {destination}, {stored}", indent = indent_of(line)));
            replacements.insert(start, replacement);
            dropped.insert(end);
            break;
        }
    }

    if replacements.is_empty() && dropped.is_empty() {
        return source.iter().map(|line| (*line).to_string()).collect();
    }
    let mut rewritten: Vec<String> = Vec::with_capacity(source.len());
    for (index, line) in source.iter().enumerate() {
        if dropped.contains(&index) {
            continue;
        }
        match replacements.get(&index) {
            Some(lines) => rewritten.extend(lines.iter().cloned()),
            None => rewritten.push((*line).to_string()),
        }
    }
    rewritten
}

/// The 64-bit register families a single line fully overwrites.
fn defs_of(line: &str) -> Regs {
    match split_assembly(line) {
        Some((mnemonic, operands)) => instruction_registers(&mnemonic, &operands).1,
        None => 0,
    }
}

/// Run the peephole rewrite over one independent function chunk.
pub fn peephole_chunk(source: &[&str], slot_mentions: &HashMap<String, u32>) -> String {
    let forwarded = forward_stored_slots(source);
    let owned: Vec<&str> = forwarded.iter().map(String::as_str).collect();
    let source: &[&str] = &owned;
    let live_after = live_after_lines(source);

    let mut labels: HashMap<String, usize> = HashMap::new();
    let mut ambiguous: HashSet<String> = HashSet::new();
    for (label_index, candidate) in source.iter().enumerate() {
        let label = candidate.trim();
        if label.ends_with(':') && !label.starts_with(';') {
            let name = label[..label.len() - 1].to_lowercase();
            if labels.contains_key(&name) {
                ambiguous.insert(name.clone());
            }
            labels.entry(name).or_insert(label_index);
        }
    }
    for name in &ambiguous {
        labels.remove(name);
    }

    let mut referenced: HashSet<String> = HashSet::new();
    for candidate in source {
        let (mnemonic, operands) = match split_assembly(candidate) {
            Some(parsed) => parsed,
            None => continue,
        };
        if mnemonic == "call" || mnemonic.starts_with('j') {
            if let Some(first) = operands.first() {
                let mut target = first.trim();
                if let Some(position) = target.find('+') {
                    target = target[..position].trim();
                }
                referenced.insert(target.to_lowercase());
            }
        } else if matches!(mnemonic.as_str(), "db" | "dw" | "dd" | "dq") {
            for field in operands {
                let replaced = field.replace('-', " ").replace('+', " ");
                for token in replaced.split_whitespace() {
                    referenced.insert(token.trim().to_lowercase());
                }
            }
        }
    }

    let mut output: Vec<String> = Vec::new();
    let mut i = 0usize;
    let mut discard_until_label = false;
    while i < source.len() {
        let line = source[i];
        let stripped = line.trim();
        let lower = stripped.to_lowercase();

        if stripped.is_empty() {
            if !discard_until_label {
                output.push(line.to_string());
            }
            i += 1;
            continue;
        }

        if stripped.ends_with(':') {
            let name = stripped[..stripped.len() - 1].trim().to_lowercase();
            if !discard_until_label || !name.starts_with(".l_") || referenced.contains(&name) {
                discard_until_label = false;
            }
            if !discard_until_label {
                output.push(line.to_string());
            }
            i += 1;
            continue;
        }

        if discard_until_label {
            if stripped.starts_with("section ") || stripped.starts_with("global ") || stripped.starts_with("extern ")
            {
                discard_until_label = false;
                output.push(line.to_string());
            }
            i += 1;
            continue;
        }

        // `sub rsp, N` immediately followed by `add rsp, N`.
        if lower.starts_with("sub rsp, ") && i + 1 < source.len() {
            let size = stripped[9..].trim();
            let next = source[i + 1].trim().to_lowercase();
            let expected = format!("add rsp, {size}").to_lowercase();
            if next == expected {
                i += 2;
                continue;
            }
        }

        // Two consecutive identical zeroing XORs.
        if !output.is_empty() && lower.starts_with("xor ") && output.last().unwrap().trim().to_lowercase() == lower {
            i += 1;
            continue;
        }

        // Redundant self-moves, retaining dword writes that zero-extend.
        if lower.starts_with("mov ") {
            let operands: Vec<&str> = stripped[4..].splitn(2, ',').collect();
            if operands.len() == 2 {
                let destination = operands[0].trim().to_lowercase();
                let source_operand = operands[1].trim().to_lowercase();
                if destination == source_operand {
                    if !is_dword_gpr(&destination) {
                        i += 1;
                        continue;
                    }
                    let previous = output.last().and_then(|line| split_assembly(line));
                    if let Some((previous_mnemonic, previous_operands)) = previous {
                        if previous_mnemonic == "mov"
                            && previous_operands.len() == 2
                            && previous_operands[0] == destination
                        {
                            i += 1;
                            continue;
                        }
                    }
                }
            }
        }

        // A result check between `mov A, rax` and the reload that follows it.
        if i + 3 < source.len() {
            let first = split_assembly(source[i]);
            let check = split_assembly(source[i + 1]);
            let branch = split_assembly(source[i + 2]);
            let reload = split_assembly(source[i + 3]);
            if let (Some(first), Some(check), Some(branch), Some(reload)) = (first, check, branch, reload) {
                if first.0 == "mov"
                    && first.1.len() == 2
                    && first.1[1] == "rax"
                    && is_peephole_gpr(&first.1[0])
                    && first.1[0] != "rax"
                    && first.1[0] != "rsp"
                    && first.1[0] != "rbp"
                    && (check.0 == "test" || check.0 == "cmp")
                    && branch.0.starts_with('j')
                    && branch.0 != "jmp"
                    && reload.0 == "mov"
                    && reload.1.len() == 2
                    && reload.1[0] == "rax"
                    && reload.1[1] == first.1[0]
                {
                    for offset in 0..3 {
                        output.push(source[i + offset].to_string());
                    }
                    i += 4;
                    continue;
                }
            }
        }

        // A copy back into a register that just received the value.
        if lower.starts_with("mov ") && !output.is_empty() {
            let operands: Vec<&str> = stripped[4..].splitn(2, ',').collect();
            let previous = output.last().unwrap().trim().to_lowercase();
            if operands.len() == 2 && previous.starts_with("mov ") {
                let destination = operands[0].trim();
                let source_operand = operands[1].trim();
                let previous_operands: Vec<&str> = previous[4..].splitn(2, ',').collect();
                if previous_operands.len() == 2
                    && previous_operands[0].trim() == source_operand
                    && previous_operands[1].trim() == destination
                    && !is_dword_gpr(destination)
                    && !is_dword_gpr(source_operand)
                    && !is_arg_register(destination)
                {
                    i += 1;
                    continue;
                }
            }
        }

        // `mov R, S` followed by `mov R, [R]`.
        if lower.starts_with("mov ") && i + 1 < source.len() {
            let copy = split_assembly(line);
            let load = split_assembly(source[i + 1]);
            if let (Some(copy), Some(load)) = (copy, load) {
                if copy.1.len() == 2
                    && load.1.len() == 2
                    && is_peephole_gpr(&copy.1[1])
                    && copy.1[1] != "rsp"
                    && copy.1[1] != "rbp"
                    && load.0 == "mov"
                    && copy.1[0] == load.1[0]
                    && copy.1[1] != copy.1[0]
                    && load.1[1].split_whitespace().last().map(|last| last.to_string())
                        == Some(format!("[{}]", copy.1[0]))
                {
                    let indent = indent_of(line);
                    let words: Vec<&str> = load.1[1].split_whitespace().collect();
                    let size = if words.len() > 1 {
                        format!("{} ", words[..words.len() - 1].join(" "))
                    } else {
                        String::new()
                    };
                    output.push(format!("{indent}mov {}, {size}[{}]", copy.1[0], copy.1[1]));
                    i += 2;
                    continue;
                }
            }
        }

        // `push A` / `push B` / `pop C` / `pop D`.
        if i + 3 < source.len() {
            let window: Vec<Option<(String, Vec<String>)>> =
                (0..4).map(|offset| split_assembly(source[i + offset])).collect();
            if window.iter().all(|item| item.is_some()) {
                let mut items: Vec<(String, Vec<String>)> = window.into_iter().flatten().collect();
                let staged: Vec<(String, Vec<String>)> = items.drain(..2).collect();
                let copied: Vec<(String, Vec<String>)> = items;
                if staged.iter().all(|item| item.0 == "push" && item.1.len() == 1)
                    && copied.iter().all(|item| item.0 == "pop" && item.1.len() == 1)
                {
                    let pushed_a = staged[0].1[0].clone();
                    let pushed_b = staged[1].1[0].clone();
                    let popped_c = copied[0].1[0].clone();
                    let popped_d = copied[1].1[0].clone();
                    let registers = [&pushed_a, &pushed_b, &popped_c, &popped_d];
                    let bad = registers.iter().any(|item| !is_peephole_gpr(item));
                    let stack = registers.iter().any(|item| *item == "rsp" || *item == "rbp");
                    if !bad && !stack && !(popped_c == pushed_a && popped_d == pushed_b) {
                        let indent = indent_of(line);
                        if popped_c == pushed_a {
                            output.push(format!("{indent}mov {popped_d}, {pushed_a}"));
                            output.push(format!("{indent}mov {popped_c}, {pushed_b}"));
                        } else {
                            output.push(format!("{indent}mov {popped_c}, {pushed_b}"));
                            output.push(format!("{indent}mov {popped_d}, {pushed_a}"));
                        }
                        i += 4;
                        continue;
                    }
                }
            }
        }

        // `test X, X` / `js L` / `test X, X` / `jz L`.
        if i + 3 < source.len() {
            let guard = split_assembly(line);
            let repeat = split_assembly(source[i + 2]);
            if let (Some(guard), Some(repeat)) = (guard, repeat) {
                if guard.0 == "test"
                    && repeat.0 == "test"
                    && guard.1.len() == 2
                    && guard.1[0] == guard.1[1]
                    && repeat.1 == guard.1
                {
                    let negative = split_assembly(source[i + 1]);
                    let zero = split_assembly(source[i + 3]);
                    if let (Some(negative), Some(zero)) = (negative, zero) {
                        if negative.0 == "js" && zero.0 == "jz" && negative.1 == zero.1 {
                            let indent = indent_of(line);
                            let target = source[i + 1].trim().splitn(2, char::is_whitespace).nth(1).unwrap_or("");
                            output.push(format!("{indent}test {}, {}", guard.1[0], guard.1[0]));
                            output.push(format!("{indent}jle {target}"));
                            i += 4;
                            continue;
                        }
                    }
                }
            }
        }

        // `lea rax, [address]` followed by `mov DST, rax`.
        if lower.starts_with("lea rax, [") && i + 1 < source.len() {
            let current = split_assembly(line);
            let following = split_assembly(source[i + 1]);
            if let (Some(current), Some(following)) = (current, following) {
                if current.1.len() == 2
                    && following.0 == "mov"
                    && following.1.len() == 2
                    && following.1[1] == "rax"
                    && is_peephole_gpr(&following.1[0])
                    && following.1[0] != "rax"
                    && following.1[0] != "rsp"
                    && following.1[0] != "rbp"
                    && rax_dead_after(source, i + 2)
                {
                    let address = line.trim()[4..].splitn(2, ',').nth(1).unwrap_or("").trim();
                    let destination = source[i + 1].trim()[4..].splitn(2, ',').next().unwrap_or("").trim();
                    let indent = indent_of(line);
                    output.push(format!("{indent}lea {destination}, {address}"));
                    i += 2;
                    continue;
                }
            }
        }

        // A 64-bit copy followed by the 32-bit self-move of the same register.
        if lower.starts_with("mov ") && i + 1 < source.len() {
            let wide = split_assembly(line);
            let narrow = split_assembly(source[i + 1]);
            if let (Some(wide), Some(narrow)) = (wide, narrow) {
                if wide.1.len() == 2
                    && narrow.1.len() == 2
                    && narrow.0 == "mov"
                    && narrow.1[0] == narrow.1[1]
                    && gpr32(&wide.1[0]) == Some(narrow.1[0].as_str())
                    && wide.1[0] != "rsp"
                    && wide.1[0] != "rbp"
                    && (gpr32(&wide.1[1]).is_some() || fits_in_u32(&wide.1[1]))
                    && wide.1[1] != "rsp"
                    && wide.1[1] != "rbp"
                {
                    let indent = indent_of(line);
                    let source_operand = gpr32(&wide.1[1]).map(|name| name.to_string()).unwrap_or_else(|| wide.1[1].clone());
                    output.push(format!("{indent}mov {}, {source_operand}", narrow.1[0]));
                    i += 2;
                    continue;
                }
            }
        }

        // `mov rax, SRC` followed by `mov DST, rax`.
        if lower.starts_with("mov rax, ") && i + 1 < source.len() {
            let first = split_assembly(line);
            let second = split_assembly(source[i + 1]);
            if let (Some(first), Some(second)) = (first, second) {
                if first.1.len() == 2
                    && second.1.len() == 2
                    && second.0 == "mov"
                    && second.1[1] == "rax"
                    && is_peephole_gpr(&second.1[0])
                    && second.1[0] != "rax"
                    && second.1[0] != "rsp"
                    && second.1[0] != "rbp"
                    && (is_peephole_gpr(&first.1[1])
                        || first.1[1].starts_with("qword [")
                        || is_signed_integer(&first.1[1]))
                    && rax_dead_after(source, i + 2)
                {
                    let indent = indent_of(line);
                    output.push(format!("{indent}mov {}, {}", second.1[0], first.1[1]));
                    i += 2;
                    continue;
                }
            }
        }

        // The same staging in 32 bits.
        if i + 1 < source.len() {
            let first = split_assembly(line);
            let second = split_assembly(source[i + 1]);
            if let (Some(first), Some(second)) = (first, second) {
                if first.0 == "mov" && first.1.len() == 2 && gpr64_from_32(&first.1[0]).is_some() && second.0 == "mov" && second.1.len() == 2
                {
                    let accumulator64 = gpr64_from_32(&first.1[0]).expect("checked above").to_string();
                    let target64 = gpr64_from_32(&second.1[0]).map(|name| name.to_string()).unwrap_or_else(|| second.1[0].clone());
                    let target32 = gpr32(&target64).map(|name| name.to_string());
                    if let Some(target32) = target32 {
                        if (second.1[1] == accumulator64 || second.1[1] == first.1[0])
                            && target32 != "esp"
                            && target32 != "ebp"
                            && first.1[1] != target32
                            && (gpr64_from_32(&first.1[1]).is_some() || is_plain_integer(&first.1[1]))
                            && first.1[1] != "rsp"
                            && first.1[1] != "rbp"
                            && first.1[1] != "esp"
                            && first.1[1] != "ebp"
                            && (register_dead_after(source, i + 2, &accumulator64)
                                || (first.1[0] == "eax" && rax_dead_after(source, i + 2)))
                        {
                            let indent = indent_of(line);
                            output.push(format!("{indent}mov {target32}, {}", first.1[1]));
                            i += 2;
                            continue;
                        }
                    }
                }
            }
        }

        // A zeroing XOR whose only result is the old RAX is dead.
        if (lower == "xor eax, eax" || lower == "xor rax, rax") && i + 1 < source.len() {
            let following = split_assembly(source[i + 1]);
            if let Some((mnemonic, _operands)) = &following {
                let flags_consumer = mnemonic.starts_with('j')
                    || mnemonic.starts_with("set")
                    || mnemonic.starts_with("cmov")
                    || matches!(
                        mnemonic.as_str(),
                        "adc" | "sbb" | "rcl" | "rcr" | "loop" | "pushf" | "pushfq"
                    );
                if !flags_consumer && rax_dead_after(source, i + 1) {
                    i += 1;
                    continue;
                }
            }
        }

        // `mov rax, SRC / cmp rax, 0 / set<cc> al / movzx rax, al / mov DST, rax`.
        if lower.starts_with("mov rax, ") && i + 4 < source.len() {
            let load = split_assembly(line);
            let compare = split_assembly(source[i + 1]);
            let setcc = split_assembly(source[i + 2]);
            let extend = split_assembly(source[i + 3]);
            let result = split_assembly(source[i + 4]);
            if let (Some(load), Some(compare), Some(setcc), Some(extend), Some(result)) =
                (load, compare, setcc, extend, result)
            {
                if load.1.len() == 2
                    && (is_peephole_gpr(&load.1[1]) || load.1[1].starts_with("qword "))
                    && (compare.0 == "cmp" || compare.0 == "test")
                    && compare.1.len() == 2
                    && compare.1[0] == "rax"
                    && ((compare.0 == "cmp" && (compare.1[1] == "0" || compare.1[1] == "0x0"))
                        || (compare.0 == "test" && compare.1[1] == "rax"))
                    && setcc.0.starts_with("set")
                    && setcc.1.len() == 1
                    && setcc.1[0] == "al"
                    && extend.0 == "movzx"
                    && extend.1.len() == 2
                    && extend.1[0] == "rax"
                    && extend.1[1] == "al"
                    && result.0 == "mov"
                    && result.1.len() == 2
                    && result.1[1] == "rax"
                    && gpr8(&result.1[0]).is_some()
                    && result.1[0] != "rax"
                    && result.1[0] != "rsp"
                    && result.1[0] != "rbp"
                    && rax_dead_after(source, i + 5)
                {
                    let indent = indent_of(line);
                    let destination = result.1[0].clone();
                    let operand = load.1[1].clone();
                    if compare.0 == "test" {
                        if is_peephole_gpr(&operand) {
                            output.push(format!("{indent}test {operand}, {operand}"));
                        } else {
                            output.push(format!("{indent}cmp {operand}, 0"));
                        }
                    } else {
                        output.push(format!("{indent}cmp {operand}, {}", compare.1[1]));
                    }
                    let destination8 = gpr8(&destination).expect("checked above");
                    let destination32 = gpr32(&destination).expect("checked above");
                    output.push(format!("{indent}{} {destination8}", setcc.0));
                    output.push(format!("{indent}movzx {destination32}, {destination8}"));
                    i += 5;
                    continue;
                }
            }
        }

        // A load whose only consumer is the immediately following compare.
        if lower.starts_with("mov rax, ") && i + 1 < source.len() {
            let load = split_assembly(line);
            let compare = split_assembly(source[i + 1]);
            if let (Some(load), Some(compare)) = (load, compare) {
                if load.1.len() == 2
                    && (is_peephole_gpr(&load.1[1]) || load.1[1].starts_with("qword "))
                    && compare.1.len() == 2
                    && compare.1[0] == "rax"
                    && !register_live_after(&live_after, i + 1, "rax")
                {
                    let operand = load.1[1].clone();
                    if compare.0 == "cmp" && (compare.1[1] == "0" || compare.1[1] == "0x0") {
                        let indent = indent_of(line);
                        output.push(format!("{indent}cmp {operand}, {}", compare.1[1]));
                        i += 2;
                        continue;
                    }
                    if compare.0 == "test" && compare.1[1] == "rax" {
                        let indent = indent_of(line);
                        if is_peephole_gpr(&operand) {
                            output.push(format!("{indent}test {operand}, {operand}"));
                        } else {
                            output.push(format!("{indent}cmp {operand}, 0"));
                        }
                        i += 2;
                        continue;
                    }
                }
            }
        }

        // `mov rax, A / <alu> rax, B / mov DST, rax`.
        if lower.starts_with("mov rax, ") && i + 2 < source.len() {
            let first = split_assembly(line);
            let operation = split_assembly(source[i + 1]);
            let result = split_assembly(source[i + 2]);
            if let (Some(first), Some(operation), Some(result)) = (first, operation, result) {
                if first.1.len() == 2
                    && is_peephole_gpr(&first.1[1])
                    && in_list(FOLDABLE_RAX_ALU, &operation.0)
                    && operation.1.len() == 2
                    && operation.1[0] == "rax"
                    && result.0 == "mov"
                    && result.1.len() == 2
                    && result.1[1] == "rax"
                    && is_peephole_gpr(&result.1[0])
                    && result.1[0] != "rax"
                    && result.1[0] != "rsp"
                    && result.1[0] != "rbp"
                    && gpr_tokens(&operation.1[1]) & gpr_tokens(&result.1[0]) == 0
                    && gpr_tokens(&operation.1[1]) & RAX == 0
                    && rax_dead_after(source, i + 3)
                {
                    let indent = indent_of(line);
                    output.push(format!("{indent}mov {}, {}", result.1[0], first.1[1]));
                    output.push(format!("{indent}{} {}, {}", operation.0, result.1[0], operation.1[1]));
                    i += 3;
                    continue;
                }
            }
        }

        // `mov rax, SRC` followed by `mov DST, rax`.
        if lower.starts_with("mov rax, ") && i + 1 < source.len() {
            let current = split_assembly(line);
            let following = split_assembly(source[i + 1]);
            if let (Some(current), Some(following)) = (current, following) {
                if current.1.len() == 2 {
                    let source_operand = current.1[1].clone();
                    if (is_peephole_gpr(&source_operand) || source_operand.starts_with("qword "))
                        && following.0 == "mov"
                        && following.1.len() == 2
                        && following.1[1] == "rax"
                        && is_peephole_gpr(&following.1[0])
                        && following.1[0] != "rax"
                        && rax_dead_after(source, i + 2)
                    {
                        let indent = indent_of(line);
                        output.push(format!("{indent}mov {}, {source_operand}", following.1[0]));
                        i += 2;
                        continue;
                    }
                }
            }
        }

        // `add REG, [rbp - N]` followed by storing REG back to that slot.
        if lower.starts_with("add ") && i + 1 < source.len() {
            let current = split_assembly(line);
            let following = split_assembly(source[i + 1]);
            if let (Some(current), Some(following)) = (current, following) {
                if current.1.len() == 2
                    && following.1.len() == 2
                    && is_peephole_gpr(&current.1[0])
                    && current.1[0] != "rsp"
                    && current.1[0] != "rbp"
                    && current.1[1].starts_with("qword [rbp - ")
                    && following.0 == "mov"
                    && following.1[0].replace("qword ", "").trim() == current.1[1].replace("qword ", "").trim()
                    && following.1[1] == current.1[0]
                    && !register_live_after(&live_after, i + 1, &current.1[0])
                {
                    let indent = indent_of(line);
                    output.push(format!("{indent}add {}, {}", current.1[1], current.1[0]));
                    i += 2;
                    continue;
                }
            }
        }

        // A load whose only consumer is the next ALU instruction.
        if lower.starts_with("mov ") {
            if let Some(load) = split_assembly(line) {
                if load.1.len() == 2
                    && is_peephole_gpr(&load.1[0])
                    && load.1[0] != "rsp"
                    && load.1[0] != "rbp"
                    && load.1[1].contains('[')
                    && !reads_register(&load.1[1], &load.1[0])
                {
                    let register = load.1[0].clone();
                    let mut consumed: Option<(usize, String, Vec<String>)> = None;
                    for offset in 1..5usize {
                        let index = i + offset;
                        if index >= source.len() {
                            break;
                        }
                        let candidate = match split_assembly(source[index]) {
                            Some(parsed) => parsed,
                            None => break,
                        };
                        let (mnemonic, operands) = candidate;
                        if matches!(
                            mnemonic.as_str(),
                            "add" | "sub" | "xor" | "or" | "and" | "cmp" | "test"
                        ) && operands.len() == 2
                            && is_peephole_gpr(&operands[0])
                            && operands[0] != "rsp"
                            && operands[0] != "rbp"
                            && operands[0] != register
                            && operands[1] == register
                            && !register_live_after(&live_after, index, &register)
                        {
                            consumed = Some((index, mnemonic, operands));
                            break;
                        }
                        let filler_defs = instruction_registers(&mnemonic, &operands).1;
                        let filler_text = operands.join(" ");
                        let safe_filler = matches!(
                            mnemonic.as_str(),
                            "mov"
                                | "lea"
                                | "add"
                                | "sub"
                                | "xor"
                                | "or"
                                | "and"
                                | "shl"
                                | "shr"
                                | "sar"
                                | "sal"
                                | "inc"
                                | "dec"
                                | "neg"
                                | "not"
                                | "cmp"
                                | "test"
                        ) && (mnemonic == "lea" || !filler_text.contains('['))
                            && !reads_register(&filler_text, &register)
                            && filler_defs & alias_family(&register).unwrap_or(0) == 0
                            && filler_defs & gpr_tokens(&load.1[1]) == 0;
                        if !safe_filler {
                            break;
                        }
                    }
                    if let Some((index, mnemonic, operands)) = consumed {
                        let indent = indent_of(line);
                        for k in (i + 1)..index {
                            output.push(source[k].to_string());
                        }
                        output.push(format!("{indent}{mnemonic} {}, {}", operands[0], load.1[1]));
                        i = index + 1;
                        continue;
                    }
                }
            }
        }

        // A `mov` into a register that is never read again is dead code.
        if lower.starts_with("mov ") {
            if let Some(current) = split_assembly(line) {
                if current.1.len() == 2 {
                    let destination = current.1[0].clone();
                    let origin = current.1[1].clone();
                    let safe_origin = is_peephole_gpr(&origin)
                        || origin.starts_with("[rbp - ")
                        || is_signed_integer(&origin);
                    if is_peephole_gpr(&destination)
                        && destination != "rsp"
                        && destination != "rbp"
                        && destination != origin
                        && safe_origin
                        && !register_live_after(&live_after, i, &destination)
                    {
                        i += 1;
                        continue;
                    }
                }
            }
        }

        // `movapd A, B` immediately followed by `movapd B, A`.
        if (lower.starts_with("movapd ") || lower.starts_with("movsd ")) && !output.is_empty() {
            let current = split_assembly(line);
            let previous = split_assembly(output.last().unwrap());
            if let (Some(current), Some(previous)) = (current, previous) {
                if previous.0 == current.0
                    && current.1.len() == 2
                    && previous.1.len() == 2
                    && previous.1[0] == current.1[1]
                    && previous.1[1] == current.1[0]
                {
                    i += 1;
                    continue;
                }
            }
        }

        // `set<cc> al / movzx R, al / test R, R / setne al / movzx R, al`.
        if i + 4 < source.len() {
            let setcc = split_assembly(line);
            let extend = split_assembly(source[i + 1]);
            let test = split_assembly(source[i + 2]);
            let normalize = split_assembly(source[i + 3]);
            let extend_again = split_assembly(source[i + 4]);
            if let (Some(setcc), Some(extend), Some(test), Some(normalize), Some(extend_again)) =
                (setcc, extend, test, normalize, extend_again)
            {
                if setcc.0.starts_with("set")
                    && setcc.1.len() == 1
                    && setcc.1[0] == "al"
                    && extend.0 == "movzx"
                    && extend.1.len() == 2
                    && extend.1[1] == "al"
                    && is_peephole_gpr(&extend.1[0])
                    && extend.1[0] != "al"
                    && extend.1[0] != "rsp"
                    && extend.1[0] != "rbp"
                    && test.0 == "test"
                    && test.1.len() == 2
                    && test.1[0] == extend.1[0]
                    && test.1[1] == extend.1[0]
                    && normalize.0 == "setne"
                    && normalize.1.len() == 1
                    && normalize.1[0] == "al"
                    && extend_again.0 == "movzx"
                    && extend_again.1 == extend.1
                    && flags_replaced_before_read(source, i + 5, &labels)
                {
                    for offset in 0..3 {
                        output.push(source[i + offset].to_string());
                    }
                    i += 5;
                    continue;
                }
            }
        }

        // `lea rax, [rbp - N]` plus an optional `add rax, K`, then a fetch.
        if lower.starts_with("lea rax, [rbp") {
            if let Some(offset) = lea_rax_rbp_offset(line) {
                let mut offset = offset;
                let mut consumed = 1usize;
                if i + 1 < source.len() {
                    if let Some((mnemonic, operands)) = split_assembly(source[i + 1]) {
                        if mnemonic == "add"
                            && operands.len() == 2
                            && operands[0] == "rax"
                            && !operands[1].is_empty()
                            && operands[1].chars().all(|c| c.is_ascii_digit())
                        {
                            offset -= operands[1].parse::<i64>().unwrap_or(0);
                            consumed = 2;
                        }
                    }
                }
                let address = if offset >= 0 {
                    format!("[rbp - {offset}]")
                } else {
                    format!("[rbp + {}]", -offset)
                };
                if i + consumed < source.len() {
                    if let Some((mnemonic, operands)) = split_assembly(source[i + consumed]) {
                        let mut direct: Option<String> = None;
                        if mnemonic == "mov" && operands.len() == 2 {
                            if operands[0] == "rax" && width_deref_rax(&operands[1]) {
                                direct = Some(source[i + consumed].replacen("[rax]", &address, 1));
                            } else if width_deref_rax(&operands[1])
                                && is_peephole_gpr(&operands[0])
                                && operands[0] != "rax"
                                && operands[0] != "rsp"
                                && operands[0] != "rbp"
                                && rax_dead_after(source, i + consumed + 1)
                            {
                                direct = Some(source[i + consumed].replacen("[rax]", &address, 1));
                            } else if width_deref_rax(&operands[0])
                                && is_peephole_gpr(&operands[1])
                                && rax_dead_after(source, i + consumed + 1)
                            {
                                direct = Some(source[i + consumed].replacen("[rax]", &address, 1));
                            }
                        }
                        if let Some(direct) = direct {
                            let indent = indent_of(line);
                            output.push(format!("{indent}{}", direct.trim()));
                            i += consumed + 1;
                            continue;
                        }
                    }
                }
                let indent = indent_of(line);
                output.push(format!("{indent}lea rax, {address}"));
                i += consumed;
                continue;
            }
        }

        // `mov rax, SRC / cmp DST, rax`.
        if lower.starts_with("mov rax, ") && i + 1 < source.len() {
            let load = split_assembly(line);
            let compare = split_assembly(source[i + 1]);
            if let (Some(load), Some(compare)) = (load, compare) {
                if load.1.len() == 2
                    && compare.1.len() == 2
                    && compare.0 == "cmp"
                    && compare.1[1] == "rax"
                    && is_peephole_gpr(&compare.1[0])
                    && compare.1[0] != "rax"
                    && compare.1[0] != "rsp"
                    && compare.1[0] != "rbp"
                    && (is_peephole_gpr(&load.1[1])
                        || load.1[1].starts_with("qword [")
                        || is_signed_integer(&load.1[1]))
                    && load.1[1] != "rax"
                    && !register_live_after(&live_after, i + 1, "rax")
                {
                    let indent = indent_of(line);
                    output.push(format!("{indent}cmp {}, {}", compare.1[0], load.1[1]));
                    i += 2;
                    continue;
                }
            }
        }

        // `mov <width> [rbp - N], rX` followed by a comparison against zero.
        if let Some(store) = split_assembly(line) {
            if store.0 == "mov"
                && store.1.len() == 2
                && is_width_slot(&store.1[0])
                && i + 1 < source.len()
            {
                let following = split_assembly(source[i + 1]);
                let width = store.1[0].split(' ').next().unwrap_or("").to_string();
                let register = store.1[1].clone();
                let width_ok = match width.as_str() {
                    "byte" => is_byte_gpr(&register),
                    "word" => is_word_gpr(&register),
                    "dword" => is_dword_gpr(&register),
                    "qword" => is_peephole_gpr(&register),
                    _ => false,
                };
                let slot = store.1[0].splitn(2, ' ').nth(1).unwrap_or("").trim().to_string();
                let mentions = slot_mentions.get(&slot).copied().unwrap_or(0);
                if let Some((mnemonic, operands)) = following {
                    if mnemonic == "cmp"
                        && operands.len() == 2
                        && operands[0] == store.1[0]
                        && (operands[1] == "0" || operands[1] == "0x0")
                        && width_ok
                        && mentions >= 2
                    {
                        let indent = indent_of(line);
                        if mentions == 2 {
                            output.push(format!("{indent}test {register}, {register}"));
                        } else {
                            output.push(line.to_string());
                            output.push(format!("{indent}test {register}, {register}"));
                        }
                        i += 2;
                        continue;
                    }
                }
            }
        }

        // `j<cc> L1 / jmp L2 / L1: / L2:`.
        if lower.starts_with('j') && i + 3 < source.len() {
            let head: Vec<&str> = stripped.splitn(2, char::is_whitespace).collect();
            let following_jump: Vec<&str> = source[i + 1].trim().splitn(2, char::is_whitespace).collect();
            let inverted = if head.len() == 2 { inverted_jcc(&head[0].to_lowercase()) } else { None };
            if let Some(inverted) = inverted {
                if following_jump.len() == 2
                    && following_jump[0].to_lowercase() == "jmp"
                    && source[i + 2].trim() == format!("{}:", head[1].trim())
                    && source[i + 3].trim() == format!("{}:", following_jump[1].trim())
                {
                    let indent = indent_of(line);
                    output.push(format!("{indent}{inverted} {}", following_jump[1].trim()));
                    i += 2;
                    continue;
                }
            }
        }

        // A 64-bit LEA with no displacement and the same base/destination.
        if lower.starts_with("lea ") {
            let operands: Vec<&str> = stripped[4..].splitn(2, ',').collect();
            if operands.len() == 2 {
                let destination = operands[0].trim().to_lowercase();
                let source_operand = operands[1].trim().to_lowercase().replace(' ', "");
                if is_peephole_gpr(&destination)
                    && (source_operand == format!("[{destination}]") || source_operand == format!("[{destination}+0]"))
                {
                    i += 1;
                    continue;
                }
            }
        }

        // Lower the common push-RAX/pop-argument sequence to one MOV.
        if i + 1 < source.len() {
            let nxt = source[i + 1].trim().to_lowercase();
            if lower == "push rax" && nxt.starts_with("pop ") {
                let destination = nxt[4..].trim().to_string();
                if matches!(destination.as_str(), "rax" | "rdi" | "rsi" | "rdx" | "rcx" | "r8" | "r9") {
                    if destination != "rax" {
                        output.push(format!("    mov {destination}, rax"));
                    }
                    i += 2;
                    continue;
                }
            }
            if lower.starts_with("push ") && nxt.starts_with("pop ") {
                let pushed = lower[5..].trim().to_string();
                let popped = nxt[4..].trim().to_string();
                if pushed == popped {
                    i += 2;
                    continue;
                }
            }
        }

        // A block that builds a value in one register and copies it to another
        // only to hand it over costs that last copy. When the built register
        // dies after the copy and the destination is untouched until then, do
        // the work in the destination: `mov r9, rbx / shr r9, 54 / mov rdi, r9`
        // becomes `mov rdi, rbx / shr rdi, 54`.
        if lower.starts_with("mov ") && i + 1 < source.len() {
            if let Some((renamed, next_index)) = copy_out_window(source, i) {
                output.extend(renamed);
                i = next_index;
                continue;
            }
        }

        // A jump to a bare `ret` block is that `ret`.
        if lower.starts_with("jmp ") {
            let landing_name = stripped[4..]
                .trim()
                .split('+')
                .next()
                .unwrap_or("")
                .trim()
                .to_lowercase();
            if let Some(&landing) = labels.get(&landing_name) {
                if landing + 1 < source.len() && source[landing + 1].trim().to_lowercase() == "ret" {
                    let indent = &line[..line.len() - line.trim_start().len()];
                    output.push(format!("{indent}ret"));
                    i += 1;
                    continue;
                }
            }
        }

        // A jump to the very next label is redundant.
        if lower.starts_with("jmp ") {
            let target = stripped[4..].trim();
            let mut next_index = i + 1;
            while next_index < source.len() && source[next_index].trim().is_empty() {
                next_index += 1;
            }
            if next_index < source.len() && source[next_index].trim() == format!("{target}:") {
                i += 1;
                continue;
            }
            output.push(line.to_string());
            discard_until_label = true;
            i += 1;
            continue;
        }

        if lower == "ret" || lower == "ud2" {
            output.push(line.to_string());
            discard_until_label = true;
            i += 1;
            continue;
        }

        output.push(line.to_string());
        i += 1;
    }

    output.join("\n")
}

/// Rewrite every chunk in parallel and return the results in input order.
#[pyfunction]
pub fn peephole_chunks(chunks: Vec<String>, slots: Vec<(String, u32)>) -> Vec<String> {
    let slot_mentions: HashMap<String, u32> = slots.into_iter().collect();
    chunks
        .par_iter()
        .map(|chunk| {
            let lines: Vec<&str> = chunk.lines().collect();
            peephole_chunk(&lines, &slot_mentions)
        })
        .collect()
}
