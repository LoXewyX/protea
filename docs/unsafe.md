# Protea `#[unsafe]` Guide

**Applies to the current source tree, based on the 0.12.0 release.** This page
describes the supported `#[unsafe]` boundary. It complements the safety audit
in [`safety-audit.md`](safety-audit.md) and the raw-pointer section of the
[API reference](api-reference.md).

## 1. What `#[unsafe]` means

`#[unsafe]` is a **per-function permission**. It tells the compiler that the
function is allowed to perform operations the safe subset cannot verify:

- dereferencing a raw pointer (`*p`);
- indexing a raw pointer (`p[i]`);
- calling a function whose declaration is marked `unsafe`;
- taking a function reference to an `unsafe` function.

Marking a function `#[unsafe]` does **not** disable the borrow checker, type
checker, or null checks for safe references. It only lifts the three
restrictions above. The permission can also be granted to a smaller region with
an `unsafe { ... }` block inside an otherwise safe function; the block behaves
like an ordinary nested block for scoping, definite initialization, and cleanup,
and only the operations inside it are unchecked.

```protea
#[unsafe]
fn read_at(p: *i64, index: i64) -> i64 {
    p[index]   // raw-pointer indexing; only legal here
}
```

## 2. Syntax

The attribute appears immediately before the function (and may be combined with
the other function attributes):

```protea
#[unsafe]
fn work(...) { ... }

#[unsafe]
noinline fn work(...) { ... }

#[unsafe] #[inline(always)]
fn small(...) { ... }
```

Duplicate attributes are rejected. `#[unsafe]` takes no arguments.

## 3. What stays safe (no attribute needed)

These operations on raw pointers are intentionally kept in the safe subset, so
ordinary code can manipulate opaque handles without escaping:

- creating a raw pointer (`&raw x`, or any expression yielding `*T`);
- storing, copying, passing, or returning a raw pointer;
- comparing two raw pointers (`==`, `!=`, `<`, ...);
- null checks (`if p != null { ... }`);
- taking the address of a place that is **not** a raw-pointer dereference.

```protea
fn is_null(p: *i64) -> bool { p == null }          // safe
fn alias(a: *i64, b: *i64) -> bool { a == b }     // safe
fn store(p: *i64) { let q: *i64 = p; }            // safe
```

Only the **use** of a raw pointer's pointee (dereference/index) requires
`#[unsafe]`. Likewise, creating a safe reference (`&x`, `&mut x`) from a
raw-pointer dereference is always rejected, even inside an `#[unsafe]`
function, because the compiler cannot prove liveness, alignment, or aliasing.

## 4. Which functions are `unsafe`

A function declaration carries an `unsafe` flag. A call to it (or a function
reference to it) is only legal in an `#[unsafe]` context. Three rules determine
the flag:

### 4.1 Source-level external declarations — automatic

Every external declaration written directly in Protea source is marked `unsafe`
automatically, because the compiler cannot inspect a foreign body:

- top-level `extern "C" fn ...;`
- functions declared inside an `import "x.asm" { ... }` block
  (and `import "x.s"`, `import "x.S"`)

```protea
extern "C" fn c_add(left: i32, right: i32) -> i32;

use "helper.s" {
    fn native_add(a: i64, b: i64) -> i64;
}

#[unsafe]
fn add(left: i32, right: i32) -> i32 { c_add(left, right) }
```

Calling one of these from a safe function is a compile error:

```
function main: call to unsafe function 'c_add' requires the caller to be marked #[unsafe]
```

The same check applies to function references (`let f = c_add;`).

### 4.2 Manifest (`.pmod.yaml`) functions — explicit

Standard-library modules declare their functions in a manifest. Each function
keeps an explicit `unsafe` flag (default `false`). Only functions the
standard-library authors deliberately flagged (typically pointer + length entry
points such as `net::recv` or `channel::send_batch`) are unsafe:

```yaml
functions:
  - name: recv
    symbol: net_recv
    params: [[fd, i64], [buf, *u8], [len, i64]]
    return: (i64, error)
    unsafe: true
```

Manifest functions are the curated surface of the standard library: a manifest
function that is *not* marked `unsafe` remains callable from safe code, even if
it internally uses raw pointers.

### 4.3 Standard-library source modules — trusted

Functions defined in the standard library's own `.p` source files are treated
as trusted (`_trusted_uninit`). They may call `unsafe` manifest functions
directly, without `#[unsafe]`, and are the mechanism by which safe public
wrappers are built on top of unsafe primitives. User code cannot mark itself
trusted; only the standard-library source tree gets this treatment.

## 5. Propagation

The `unsafe` flag on a *declaration* is what gates callers: a function whose
signature has `unsafe: true` may only be called from an `#[unsafe]` context.
The `#[unsafe]` *attribute* on a Protea function, by contrast, is only a
permission for that function's own body and does not taint its callers. A
Protea function marked `#[unsafe]` is therefore callable from safe code.

Concretely:

- `extern`/asm/manifest-`unsafe` functions have `unsafe: true` → callers must
  be `#[unsafe]`.
- A Protea function marked `#[unsafe]` (but with no `unsafe: true` on its
  signature) is callable from safe code. The attribute is a *permission*, not a
  taint.

This asymmetry is deliberate: it lets a small `#[unsafe]` helper be wrapped by
a safe public API, while foreign/curated-unsafe entry points stay gated.

## 6. What `#[unsafe]` does **not** guarantee

Protea cannot prove any of the following, with or without the attribute:

- that a non-null raw pointer is live;
- that it points to a sufficiently large allocation;
- correct alignment;
- aliasing/exclusivity rules;
- that imported assembly honors its declared contract.

A dangling or arbitrary non-null pointer can still crash or corrupt memory.
Imported assembly is trusted. `#[unsafe]` is a permission, not a proof. Prefer
safe references and slices for ordinary borrowing.

## 7. Interaction with optimization

`#[unsafe]` has no runtime cost and does not change code generation by itself.
Functions that directly access imported assembly globals are still excluded from
local-state optimization passes, regardless of the attribute.

## 8. Error messages

| Situation | Message |
|---|---|
| Raw-pointer dereference in a safe function | `function F: raw-pointer dereference is unsafe; mark the function #[unsafe]` |
| Raw-pointer indexing in a safe function | `function F: raw-pointer indexing is unsafe; mark the function #[unsafe]` |
| Call to an `unsafe` function from a safe function | `function F: call to unsafe function 'NAME' requires the caller to be marked #[unsafe]` |
| Function reference to an `unsafe` function | `function F: reference to unsafe function 'NAME' requires the caller to be marked #[unsafe]` |

## 9. Related reading

- [`safety-audit.md`](safety-audit.md) — SA-9 status and verification.
- [`api-reference.md`](api-reference.md) — raw pointers, `#[uninit]`, and `#[repr(C)]`.
- [`stdlib-modules.md`](stdlib-modules.md) — the manifest `unsafe` field.