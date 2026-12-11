// Regular expression helpers for Protea.
//
// Import with `use std::regex;`. Patterns are matched as bytes. The engine
// compiles a pattern to an NFA and simulates it with epsilon closure, so
// matching runs in time linear in the input for the supported operators.
// A step limit guards pathological patterns.
//
// Supported syntax:
//   .        any byte except newline
//   * + ?    repetition (greedy in the NFA sense, linear simulation)
//   |        alternation
//   ( )      grouping
//   [ ]      character classes, ranges, negation (^), escapes
//   ^ $      anchors
//   \d \w \s and backslash escapes for metacharacters

use std::arena;
use std::array;
use std::string;

// A pattern compiled to an NFA. `compile` builds it once; every later
// `matches`/`find` call only simulates the automaton, with no parsing.
// The value is a POD handle: plain pointers into an arena block that `free`
// releases, so it can be returned, stored, and passed by reference.
pub type Regex {
    kind: *i64,
    arg: *i64,
    neg: *i64,
    next1: *i64,
    next2: *i64,
    masks: *i64,
    cur: *i64,
    nxt: *i64,
    work: *i64,
    states: i64,
    arena: *u8,
    start: i64,
}

// Growable NFA under construction. It only lives inside one call.
type Builder {
    kind: i64[],
    arg: i64[],
    neg: i64[],
    next1: i64[],
    next2: i64[],
    class_masks: i64[],
    last_end: i64,
}

const MAX_STEPS: i64 = 100000;

inline fn pat_byte(text: &str, index: i64) -> i64 {
    let p: *i8 = text.as_ptr();
    let b: i64 = p[index] as i64;
    if b < 0 {
        ret b + 256;
    }
    ret b;
}

inline fn str_byte(text: &str, index: i64) -> i64 {
    ret pat_byte(text, index);
}

fn add_state(builder: &mut Builder, k: i64, a: i64, n: i64) -> i64 {
    builder.kind.push(k);
    builder.arg.push(a);
    builder.neg.push(n);
    builder.next1.push(-1);
    builder.next2.push(-1);
    ret builder.kind.len() - 1;
}

fn make_shorthand(builder: &mut Builder, code: i64) -> i64 {
    let class_id: i64 = builder.class_masks.len() / 256;
    var z: i64 = 0;
    while z < 256 {
        builder.class_masks.push(0);
        z += 1;
    }
    let base: i64 = class_id * 256;
    if code == 0 {
        var d: i64 = 48;
        while d <= 57 {
            builder.class_masks[base + d] = 1;
            d += 1;
        }
    } else if code == 1 {
        var d2: i64 = 48;
        while d2 <= 57 {
            builder.class_masks[base + d2] = 1;
            d2 += 1;
        }
        var u: i64 = 65;
        while u <= 90 {
            builder.class_masks[base + u] = 1;
            u += 1;
        }
        var l: i64 = 97;
        while l <= 122 {
            builder.class_masks[base + l] = 1;
            l += 1;
        }
        builder.class_masks[base + 95] = 1;
    } else {
        builder.class_masks[base + 32] = 1;
        builder.class_masks[base + 9] = 1;
        builder.class_masks[base + 10] = 1;
        builder.class_masks[base + 13] = 1;
        builder.class_masks[base + 12] = 1;
        builder.class_masks[base + 11] = 1;
    }
    ret class_id;
}

fn parse_class_char(pattern: &str, i: &mut i64) -> i64 {
    let n: i64 = pattern.byte_len();
    if *i >= n {
        ret -1;
    }
    let c: i64 = pat_byte(pattern, *i);
    if c == 92 {
        *i += 1;
        if *i >= n {
            ret -1;
        }
        let e: i64 = pat_byte(pattern, *i);
        *i += 1;
        if e == 110 {
            ret 10;
        }
        if e == 116 {
            ret 9;
        }
        if e == 114 {
            ret 13;
        }
        ret e;
    }
    *i += 1;
    ret c;
}

fn parse_class(pattern: &str, i: &mut i64, builder: &mut Builder) -> (i64, bool) {
    let n: i64 = pattern.byte_len();
    if *i >= n || pat_byte(pattern, *i) != 91 {
        ret -1, false;
    }
    *i += 1;
    var neg: bool = false;
    if *i < n && pat_byte(pattern, *i) == 94 {
        neg = true;
        *i += 1;
    }
    let class_id: i64 = builder.class_masks.len() / 256;
    var z: i64 = 0;
    while z < 256 {
        builder.class_masks.push(0);
        z += 1;
    }
    let base: i64 = class_id * 256;
    var b: i64 = 0;
    b = 0;
    var has: bool = false;
    while *i < n && pat_byte(pattern, *i) != 93 {
        if pat_byte(pattern, *i) == 92 && *i + 1 < n {
            let nxt: i64 = pat_byte(pattern, *i + 1);
            if nxt == 100 {
                b = 48;
                while b <= 57 {
                    builder.class_masks[base + b] = 1;
                    b += 1;
                }
                has = true;
                *i += 2;
                skip;
            }
            if nxt == 119 {
                b = 48;
                while b <= 57 {
                    builder.class_masks[base + b] = 1;
                    b += 1;
                }
                b = 65;
                while b <= 90 {
                    builder.class_masks[base + b] = 1;
                    b += 1;
                }
                b = 97;
                while b <= 122 {
                    builder.class_masks[base + b] = 1;
                    b += 1;
                }
                builder.class_masks[base + 95] = 1;
                has = true;
                *i += 2;
                skip;
            }
            if nxt == 115 {
                builder.class_masks[base + 32] = 1;
                builder.class_masks[base + 9] = 1;
                builder.class_masks[base + 10] = 1;
                builder.class_masks[base + 13] = 1;
                builder.class_masks[base + 12] = 1;
                builder.class_masks[base + 11] = 1;
                has = true;
                *i += 2;
                skip;
            }
        }
        let first: i64 = parse_class_char(pattern, i);
        if first < 0 {
            ret -1, false;
        }
        if *i < n && pat_byte(pattern, *i) == 45 && *i + 1 < n
            && pat_byte(pattern, *i + 1) != 93
        {
            *i += 1;
            let second: i64 = parse_class_char(pattern, i);
            if second < first {
                ret -1, false;
            }
            b = first;
            while b <= second {
                builder.class_masks[base + b] = 1;
                b += 1;
            }
            has = true;
        } else {
            if first >= 0 && first < 256 {
                builder.class_masks[base + first] = 1;
                has = true;
            }
        }
    }
    if *i >= n {
        ret -1, false;
    }
    *i += 1;
    if neg {
        b = 0;
        while b < 256 {
            if builder.class_masks[base + b] == 0 {
                builder.class_masks[base + b] = 1;
            } else {
                builder.class_masks[base + b] = 0;
            }
            b += 1;
        }
    }
    ret class_id, true;
}

fn parse_atom(pattern: &str, i: &mut i64, builder: &mut Builder) -> (i64, bool) {
    let n: i64 = pattern.byte_len();
    if *i >= n {
        ret -1, false;
    }
    let c: i64 = pat_byte(pattern, *i);
    var start: i64 = -1;
    var end: i64 = -1;
    var idx: i64 = -1;
    var split: i64 = -1;
    if c == 40 {
        *i += 1;
        let (s, ok) = parse_regex(pattern, i, builder);
        if !ok {
            ret -1, false;
        }
        if *i >= n || pat_byte(pattern, *i) != 41 {
            ret -1, false;
        }
        *i += 1;
        start = s;
        end = builder.last_end;
    } else if c == 91 {
        let (class_id, ok2) = parse_class(pattern, i, builder);
        if !ok2 {
            ret -1, false;
        }
        idx = add_state(builder, 2, class_id, 0);
        start = idx;
        end = idx;
    } else if c == 46 {
        *i += 1;
        idx = add_state(builder, 1, 0, 0);
        start = idx;
        end = idx;
    } else if c == 94 {
        *i += 1;
        idx = add_state(builder, 6, 0, 0);
        start = idx;
        end = idx;
    } else if c == 36 {
        *i += 1;
        idx = add_state(builder, 7, 0, 0);
        start = idx;
        end = idx;
    } else if c == 92 {
        *i += 1;
        if *i >= n {
            ret -1, false;
        }
        let e: i64 = pat_byte(pattern, *i);
        if e == 100 || e == 119 || e == 115 {
            let code: i64 = if e == 100 {
                0
            } else if e == 119 {
                1
            } else {
                2
            };
            let class_id2: i64 = make_shorthand(builder, code);
            idx = add_state(builder, 2, class_id2, 0);
            start = idx;
            end = idx;
            *i += 1;
        } else {
            *i += 1;
            idx = add_state(builder, 0, e, 0);
            start = idx;
            end = idx;
        }
    } else {
        *i += 1;
        idx = add_state(builder, 0, c, 0);
        start = idx;
        end = idx;
    }

    if *i < n {
        let q: i64 = pat_byte(pattern, *i);
        if q == 42 || q == 43 || q == 63 {
            *i += 1;
            let body_start: i64 = start;
            let body_end: i64 = end;
            let eps: i64 = add_state(builder, 8, 0, 0);
            if q == 42 {
                split = add_state(builder, 4, 0, 0);
                builder.next1[split] = body_start;
                builder.next2[split] = eps;
                builder.next1[body_end] = split;
                start = split;
                end = eps;
            } else if q == 43 {
                split = add_state(builder, 4, 0, 0);
                builder.next1[split] = body_start;
                builder.next2[split] = eps;
                builder.next1[body_end] = split;
                start = body_start;
                end = eps;
            } else {
                split = add_state(builder, 4, 0, 0);
                builder.next1[split] = body_start;
                builder.next2[split] = eps;
                builder.next1[body_end] = eps;
                start = split;
                end = eps;
            }
        }
    }
    builder.last_end = end;
    ret start, true;
}

fn parse_seq(pattern: &str, i: &mut i64, builder: &mut Builder) -> (i64, bool) {
    let n: i64 = pattern.byte_len();
    var start: i64 = -1;
    var end: i64 = -1;
    while *i < n {
        let c: i64 = pat_byte(pattern, *i);
        if c == 41 || c == 124 {
            break;
        }
        let (a_start, ok) = parse_atom(pattern, i, builder);
        if !ok {
            ret -1, false;
        }
        let a_end = builder.last_end;
        if start == -1 {
            start = a_start;
            end = a_end;
        } else {
            builder.next1[end] = a_start;
            end = a_end;
        }
    }
    if start == -1 {
        let eps: i64 = add_state(builder, 8, 0, 0);
        start = eps;
        end = eps;
    }
    builder.last_end = end;
    ret start, true;
}

fn parse_regex(pattern: &str, i: &mut i64, builder: &mut Builder) -> (i64, bool) {
    var start: i64;
    var ok: bool;
    start, ok = parse_seq(pattern, i, builder);
    var end: i64 = builder.last_end;
    if !ok {
        ret -1, false;
    }
    let n: i64 = pattern.byte_len();
    while *i < n && pat_byte(pattern, *i) == 124 {
        *i += 1;
        let (s2, ok2) = parse_seq(pattern, i, builder);
        let e2 = builder.last_end;
        if !ok2 {
            ret -1, false;
        }
        let eps: i64 = add_state(builder, 8, 0, 0);
        let split: i64 = add_state(builder, 4, 0, 0);
        builder.next1[split] = start;
        builder.next2[split] = s2;
        builder.next1[end] = eps;
        builder.next1[e2] = eps;
        start = split;
        end = eps;
    }
    builder.last_end = end;
    ret start, true;
}

@unsafe
fn zero_words(words: *i64, count: i64) {
    var i: i64 = 0;
    while i < count {
        words[i] = 0;
        i += 1;
    }
}

// Follow every epsilon edge out of `state`, marking reached states in `set`.
// `work` is the explicit stack: each visited state pushes at most two entries,
// so `2 * states + 2` words are always enough.
@unsafe
fn eps_closure(state: i64, pos: i64, text_len: i64, set: *i64, regex: &Regex) {
    let state_count: i64 = regex.states;
    if state < 0 || state >= state_count {
        ret;
    }
    let stack: *i64 = regex.work;
    stack[0] = state;
    var top: i64 = 1;
    while top > 0 {
        top -= 1;
        let s: i64 = stack[top];
        if s < 0 || s >= state_count {
            skip;
        }
        if set[s] == 1 {
            skip;
        }
        set[s] = 1;
        let k: i64 = regex.kind[s];
        if k == 4 {
            stack[top] = regex.next1[s];
            top += 1;
            stack[top] = regex.next2[s];
            top += 1;
        } else if k == 6 {
            if pos == 0 {
                stack[top] = regex.next1[s];
                top += 1;
            }
        } else if k == 7 {
            if pos == text_len {
                stack[top] = regex.next1[s];
                top += 1;
            }
        } else if k == 8 {
            stack[top] = regex.next1[s];
            top += 1;
        }
    }
}

@unsafe
fn state_matches(s: i64, byte: i64, regex: &Regex) -> bool {
    let k: i64 = regex.kind[s];
    if k == 0 {
        ret regex.arg[s] == byte;
    }
    if k == 1 {
        ret byte != 10;
    }
    if k == 2 {
        let id: i64 = regex.arg[s];
        let base: i64 = id * 256;
        let allowed: i64 = regex.masks[base + byte];
        if regex.neg[s] == 1 {
            ret allowed == 0;
        }
        ret allowed == 1;
    }
    ret false;
}

// Whole-text match. Returns true only when the match state is reached at the
// end of the text.
@unsafe
fn run_match(text: &str, start: i64, regex: &Regex) -> bool {
    let text_len: i64 = text.byte_len();
    let state_count: i64 = regex.states;
    let cur: *i64 = regex.cur;
    let nxt: *i64 = regex.nxt;
    zero_words(cur, state_count);
    zero_words(nxt, state_count);
    eps_closure(start, 0, text_len, cur, regex);

    var pos: i64 = 0;
    while true {
        var s: i64 = 0;
        while s < state_count {
            if cur[s] == 1 && regex.kind[s] == 5 && pos == text_len {
                ret true;
            }
            s += 1;
        }
        if pos >= text_len {
            break;
        }
        let byte: i64 = str_byte(text, pos);
        zero_words(nxt, state_count);
        s = 0;
        while s < state_count {
            if cur[s] == 1 && state_matches(s, byte, regex) {
                let ns: i64 = regex.next1[s];
                if ns >= 0 {
                    eps_closure(ns, pos + 1, text_len, nxt, regex);
                }
            }
            s += 1;
        }
        s = 0;
        while s < state_count {
            cur[s] = nxt[s];
            s += 1;
        }
        pos += 1;
        if pos > MAX_STEPS {
            ret false;
        }
    }
    ret false;
}

// Unanchored search in one pass: the start state re-enters the live set at
// every position, so a match ending anywhere is accepted.
@unsafe
fn run_find(text: &str, regex: &Regex) -> bool {
    let text_len: i64 = text.byte_len();
    let state_count: i64 = regex.states;
    let cur: *i64 = regex.cur;
    let nxt: *i64 = regex.nxt;
    zero_words(cur, state_count);
    zero_words(nxt, state_count);

    var pos: i64 = 0;
    while true {
        eps_closure(regex.start, pos, text_len, cur, regex);
        var s: i64 = 0;
        while s < state_count {
            if cur[s] == 1 && regex.kind[s] == 5 {
                ret true;
            }
            s += 1;
        }
        if pos >= text_len {
            break;
        }
        let byte: i64 = str_byte(text, pos);
        zero_words(nxt, state_count);
        s = 0;
        while s < state_count {
            if cur[s] == 1 && state_matches(s, byte, regex) {
                let ns: i64 = regex.next1[s];
                if ns >= 0 {
                    eps_closure(ns, pos + 1, text_len, nxt, regex);
                }
            }
            s += 1;
        }
        s = 0;
        while s < state_count {
            cur[s] = nxt[s];
            s += 1;
        }
        pos += 1;
        if pos > MAX_STEPS {
            ret false;
        }
    }
    ret false;
}

// A handle with no automaton. `compile` fills it in place.
pub fn empty() -> Regex {
    ret Regex {
        kind: null,
        arg: null,
        neg: null,
        next1: null,
        next2: null,
        masks: null,
        cur: null,
        nxt: null,
        work: null,
        states: 0,
        arena: null,
        start: -1,
    };
}

// Parse `pattern` into `builder` and return the start state, or -1.
fn build(builder: &mut Builder, pattern: &str) -> i64 {
    let n: i64 = pattern.byte_len();
    var i: i64 = 0;
    let (start0, ok) = parse_regex(pattern, &mut i, builder);
    let end0 = builder.last_end;
    if !ok || i != n {
        ret -1;
    }
    var start: i64 = start0;
    let match_state: i64 = add_state(builder, 5, 0, 0);
    if start < 0 {
        start = match_state;
    } else {
        builder.next1[end0] = match_state;
    }
    ret start;
}

@unsafe
fn store(arena_pointer: *u8, source: &i64[], count: i64) -> *i64 {
    let block: *u8 = arena::alloc(arena_pointer, count * 8, 8);
    if block == null {
        ret null;
    }
    let words: *i64 = block as *i64;
    var i: i64 = 0;
    while i < count {
        words[i] = (*source)[i];
        i += 1;
    }
    ret words;
}

@unsafe
fn reserve(arena_pointer: *u8, count: i64) -> *i64 {
    let block: *u8 = arena::alloc(arena_pointer, count * 8, 8);
    if block == null {
        ret null;
    }
    let words: *i64 = block as *i64;
    var i: i64 = 0;
    while i < count {
        words[i] = 0;
        i += 1;
    }
    ret words;
}

// Compile a pattern into `output` once and reuse it. The automaton and the
// matcher's scratch space live in one arena block, so `matches`/`find` allocate
// nothing. A rejected pattern returns a message and leaves `output` empty.
pub fn compile(output: &mut Regex, pattern: &str) -> error? {
    var builder: Builder = Builder {
        kind: array::new<i64>(0),
        arg: array::new<i64>(0),
        neg: array::new<i64>(0),
        next1: array::new<i64>(0),
        next2: array::new<i64>(0),
        class_masks: array::new<i64>(0),
        last_end: 0,
    };
    let start: i64 = build(&mut builder, pattern);
    if start < 0 {
        ret error("regex: invalid pattern");
    }
    let states: i64 = builder.kind.len();
    let mask_words: i64 = builder.class_masks.len();
    let scratch: i64 = states * 4 + 2;
    let arena_pointer: *u8 = arena::new((states * 5 + mask_words + scratch) * 8 + 64);
    if arena_pointer == null {
        ret error("regex: out of memory");
    }
    let kind: *i64 = store(arena_pointer, &builder.kind, states);
    let arg: *i64 = store(arena_pointer, &builder.arg, states);
    let neg: *i64 = store(arena_pointer, &builder.neg, states);
    let next1: *i64 = store(arena_pointer, &builder.next1, states);
    let next2: *i64 = store(arena_pointer, &builder.next2, states);
    var masks: *i64 = null;
    if mask_words > 0 {
        masks = store(arena_pointer, &builder.class_masks, mask_words);
    }
    let cur: *i64 = reserve(arena_pointer, states);
    let nxt: *i64 = reserve(arena_pointer, states);
    let work: *i64 = reserve(arena_pointer, states * 2 + 2);
    if kind == null || arg == null || neg == null || next1 == null || next2 == null
        || cur == null || nxt == null || work == null {
        arena::free(arena_pointer);
        ret error("regex: out of memory");
    }
    if mask_words > 0 && masks == null {
        arena::free(arena_pointer);
        ret error("regex: out of memory");
    }
    (*output).kind = kind;
    (*output).arg = arg;
    (*output).neg = neg;
    (*output).next1 = next1;
    (*output).next2 = next2;
    (*output).masks = masks;
    (*output).cur = cur;
    (*output).nxt = nxt;
    (*output).work = work;
    (*output).states = states;
    (*output).arena = arena_pointer;
    (*output).start = start;
    ret null;
}

pub fn free(regex: &mut Regex) {
    if regex.arena != null {
        arena::free(regex.arena);
    }
    (*regex).arena = null;
    (*regex).kind = null;
    (*regex).arg = null;
    (*regex).neg = null;
    (*regex).next1 = null;
    (*regex).next2 = null;
    (*regex).masks = null;
    (*regex).cur = null;
    (*regex).nxt = null;
    (*regex).work = null;
    (*regex).states = 0;
    (*regex).start = -1;
}

// True when the pattern matches the whole of `text`. The handle owns the
// matcher's scratch space, so calls are not reentrant and are not safe to run
// concurrently on the same handle.
pub fn matches(regex: &Regex, text: &str) -> bool {
    if regex.start < 0 {
        ret false;
    }
    ret run_match(text, regex.start, regex);
}

// True when the pattern matches anywhere in `text`.
pub fn find(regex: &Regex, text: &str) -> bool {
    if regex.start < 0 {
        ret false;
    }
    ret run_find(text, regex);
}

// A view over a builder's arrays plus caller-owned scratch buffers. The
// pointers stay valid only while the builder and the buffers are alive.
fn view(builder: &Builder, cur: &i64[], nxt: &i64[], work: &i64[], start: i64) -> Regex {
    let states: i64 = builder.kind.len();
    ret Regex {
        kind: builder.kind.as_ptr(),
        arg: builder.arg.as_ptr(),
        neg: builder.neg.as_ptr(),
        next1: builder.next1.as_ptr(),
        next2: builder.next2.as_ptr(),
        masks: builder.class_masks.as_ptr(),
        cur: cur.as_ptr(),
        nxt: nxt.as_ptr(),
        work: work.as_ptr(),
        states: states,
        arena: null,
        start: start,
    };
}

pub fn is_match(text: &str, pattern: &str) -> bool {
    var builder: Builder = Builder {
        kind: array::new<i64>(0),
        arg: array::new<i64>(0),
        neg: array::new<i64>(0),
        next1: array::new<i64>(0),
        next2: array::new<i64>(0),
        class_masks: array::new<i64>(0),
        last_end: 0,
    };
    let start: i64 = build(&mut builder, pattern);
    if start < 0 {
        ret false;
    }
    let states: i64 = builder.kind.len();
    var cur: i64[] = array::new<i64>(states);
    var nxt: i64[] = array::new<i64>(states);
    var work: i64[] = array::new<i64>(states * 2 + 2);
    var z: i64 = 0;
    while z < states {
        cur.push(0);
        nxt.push(0);
        z += 1;
    }
    z = 0;
    while z < states * 2 + 2 {
        work.push(0);
        z += 1;
    }
    let regex: Regex = view(&builder, &cur, &nxt, &work, start);
    ret run_match(text, start, &regex);
}

pub fn search(text: &str, pattern: &str) -> bool {
    var builder: Builder = Builder {
        kind: array::new<i64>(0),
        arg: array::new<i64>(0),
        neg: array::new<i64>(0),
        next1: array::new<i64>(0),
        next2: array::new<i64>(0),
        class_masks: array::new<i64>(0),
        last_end: 0,
    };
    let start: i64 = build(&mut builder, pattern);
    if start < 0 {
        ret false;
    }
    let states: i64 = builder.kind.len();
    var cur: i64[] = array::new<i64>(states);
    var nxt: i64[] = array::new<i64>(states);
    var work: i64[] = array::new<i64>(states * 2 + 2);
    var z: i64 = 0;
    while z < states {
        cur.push(0);
        nxt.push(0);
        z += 1;
    }
    z = 0;
    while z < states * 2 + 2 {
        work.push(0);
        z += 1;
    }
    let regex: Regex = view(&builder, &cur, &nxt, &work, start);
    ret run_find(text, &regex);
}

// Literal patterns: `/pattern/` in source desugars to `regex::literal("pattern")`.
// A pattern is a `.rodata` string, so its pointer identifies the literal: the
// first evaluation compiles the automaton and later ones copy the cached
// handle, which only carries the pointers, not the arrays. The table is module
// state, so a program that never uses a literal pays nothing for it.
const LITERAL_SLOTS: i64 = 8;
const LITERAL_RECORD: i64 = 12;

var literal_store: *u8 = null;
var literal_slots: *i64 = null;

@unsafe
fn literal_table() -> *i64 {
    if literal_slots != null {
        ret literal_slots;
    }
    literal_store = arena::new(LITERAL_SLOTS * 128 * 8);
    if literal_store == null {
        ret null;
    }
    let table: *i64 = arena::alloc(literal_store, LITERAL_SLOTS * 2 * 8, 8) as *i64;
    if table == null {
        ret null;
    }
    var i: i64 = 0;
    while i < LITERAL_SLOTS * 2 {
        table[i] = 0;
        i += 1;
    }
    literal_slots = table;
    ret table;
}

@unsafe
fn store_handle(record: *i64, handle: &Regex) {
    record[0] = handle.kind as i64;
    record[1] = handle.arg as i64;
    record[2] = handle.neg as i64;
    record[3] = handle.next1 as i64;
    record[4] = handle.next2 as i64;
    record[5] = handle.masks as i64;
    record[6] = handle.cur as i64;
    record[7] = handle.nxt as i64;
    record[8] = handle.work as i64;
    record[9] = handle.states;
    record[10] = handle.arena as i64;
    record[11] = handle.start;
}

@unsafe
fn handle_at(record: *i64) -> Regex {
    ret Regex {
        kind: record[0] as *i64,
        arg: record[1] as *i64,
        neg: record[2] as *i64,
        next1: record[3] as *i64,
        next2: record[4] as *i64,
        masks: record[5] as *i64,
        cur: record[6] as *i64,
        nxt: record[7] as *i64,
        work: record[8] as *i64,
        states: record[9],
        arena: record[10] as *u8,
        start: record[11],
    };
}

// The handle behind `/pattern/`. Evaluating the same literal again returns the
// cached automaton without parsing or allocating; a pattern the engine rejects
// returns an empty handle, whose matches/find are false. Do not `free` a
// literal handle: the storage belongs to the cache.
pub fn literal(pattern: &str) -> Regex {
    let table: *i64 = literal_table();
    var compiled: Regex = empty();
    if table == null {
        compile(&mut compiled, pattern);
        ret compiled;
    }
    let key: i64 = pattern.as_ptr() as i64;
    var slot: i64 = (key >> 4) & (LITERAL_SLOTS - 1);
    var probes: i64 = 0;
    while probes < LITERAL_SLOTS {
        let entry: i64 = slot * 2;
        let found: i64 = table[entry];
        if found == key {
            ret handle_at(table[entry + 1] as *i64);
        }
        if found == 0 {
            if compile(&mut compiled, pattern) != null {
                ret compiled;
            }
            let record: *i64 = arena::alloc(literal_store, LITERAL_RECORD * 8, 8) as *i64;
            if record == null {
                ret compiled;
            }
            store_handle(record, &compiled);
            table[entry] = key;
            table[entry + 1] = record as i64;
            ret handle_at(record);
        }
        slot = (slot + 1) & (LITERAL_SLOTS - 1);
        probes += 1;
    }
    compile(&mut compiled, pattern);
    ret compiled;
}
