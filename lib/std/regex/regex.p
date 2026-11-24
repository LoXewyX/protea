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

use std::array;
use std::string;

type RegexBuilder {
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

fn add_state(builder: &mut RegexBuilder, k: i64, a: i64, n: i64) -> i64 {
    builder.kind.push(k);
    builder.arg.push(a);
    builder.neg.push(n);
    builder.next1.push(-1);
    builder.next2.push(-1);
    ret builder.kind.len() - 1;
}

fn make_shorthand(builder: &mut RegexBuilder, code: i64) -> i64 {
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

fn parse_class(pattern: &str, i: &mut i64, builder: &mut RegexBuilder) -> (i64, bool) {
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

fn parse_atom(pattern: &str, i: &mut i64, builder: &mut RegexBuilder) -> (i64, bool) {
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

fn parse_seq(pattern: &str, i: &mut i64, builder: &mut RegexBuilder) -> (i64, bool) {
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

fn parse_regex(pattern: &str, i: &mut i64, builder: &mut RegexBuilder) -> (i64, bool) {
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

fn eps_closure(state: i64, pos: i64, text_len: i64,
               set: &mut i64[], builder: &RegexBuilder, state_count: i64) {
    if state < 0 || state >= state_count {
        ret;
    }
    var stack: i64[] = array::new<i64>(0);
    stack.push(state);
    while stack.len() > 0 {
        let (s, _) = stack.pop();
        if s < 0 || s >= state_count {
            skip;
        }
        var _sv: i64 = (*set)[s];
        if _sv == 1 {
            skip;
        }
        (*set)[s] = 1;
        let k: i64 = builder.kind[s];
        if k == 4 {
            stack.push(builder.next1[s]);
            stack.push(builder.next2[s]);
        } else if k == 6 {
            if pos == 0 {
                stack.push(builder.next1[s]);
            }
        } else if k == 7 {
            if pos == text_len {
                stack.push(builder.next1[s]);
            }
        } else if k == 8 {
            stack.push(builder.next1[s]);
        }
    }
}

fn state_matches(s: i64, byte: i64, builder: &RegexBuilder) -> bool {
    let k: i64 = builder.kind[s];
    if k == 0 {
        ret builder.arg[s] == byte;
    }
    if k == 1 {
        ret byte != 10;
    }
    if k == 2 {
        let id: i64 = builder.arg[s];
        let base: i64 = id * 256;
        let allowed: i64 = builder.class_masks[base + byte];
        if builder.neg[s] == 1 {
            ret allowed == 0;
        }
        ret allowed == 1;
    }
    ret false;
}

fn run_match(text: &str, start: i64, builder: &RegexBuilder) -> bool {
    let text_len: i64 = text.byte_len();
    let state_count: i64 = builder.kind.len();
    var cur: i64[] = array::new<i64>(state_count);
    var nxt: i64[] = array::new<i64>(state_count);
    var z: i64 = 0;
    while z < state_count {
        cur.push(0);
        nxt.push(0);
        z += 1;
    }
    eps_closure(start, 0, text_len, &mut cur, builder, state_count);

    var pos: i64 = 0;
    while true {
        var s: i64 = 0;
        while s < state_count {
            if cur[s] == 1 && builder.kind[s] == 5 && pos == text_len {
                ret true;
            }
            s += 1;
        }
        if pos >= text_len {
            break;
        }
        let byte: i64 = str_byte(text, pos);
        z = 0;
        while z < state_count {
            nxt[z] = 0;
            z += 1;
        }
        s = 0;
        while s < state_count {
            if cur[s] == 1 && state_matches(s, byte, builder) {
                let ns: i64 = builder.next1[s];
                if ns >= 0 {
                    eps_closure(ns, pos + 1, text_len, &mut nxt, builder, state_count);
                }
            }
            s += 1;
        }
        z = 0;
        while z < state_count {
            cur[z] = nxt[z];
            z += 1;
        }
        pos += 1;
        if pos > MAX_STEPS {
            ret false;
        }
    }
    ret false;
}

pub fn is_match(text: &str, pattern: &str) -> bool {
    var builder: RegexBuilder = RegexBuilder {
        kind: array::new<i64>(0),
        arg: array::new<i64>(0),
        neg: array::new<i64>(0),
        next1: array::new<i64>(0),
        next2: array::new<i64>(0),
        class_masks: array::new<i64>(0),
        last_end: 0,
    };

    let n: i64 = pattern.byte_len();
    var i: i64 = 0;
    let (start0, ok) = parse_regex(pattern, &mut i, &mut builder);
    let end0 = builder.last_end;
    if !ok || i != n {
        ret false;
    }
    var start: i64 = start0;
    let match_state: i64 = add_state(&mut builder, 5, 0, 0);
    if start < 0 {
        start = match_state;
    } else {
        builder.next1[end0] = match_state;
    }
    ret run_match(text, start, &builder);
}

pub fn search(text: &str, pattern: &str) -> bool {
    if is_match(text, pattern) {
        ret true;
    }
    var i: i64 = 1;
    while i < text.byte_len() {
        var sub: String = string::new(text.byte_len() - i);
        sub.append_range(text, i, text.byte_len());
        if is_match(sub.as_str(), pattern) {
            sub.free();
            ret true;
        }
        sub.free();
        i += 1;
    }
    ret false;
}
