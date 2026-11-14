# Standard conversion and view traits

Protea declares shared view traits in `std::convert` and implements them in the
standard-library module that owns the representation.

## Unsized `str`

`str` is now a recognized unsized UTF-8 sequence type. It may be used as an
associated type target, but not as a by-value function parameter, return value,
or struct field. Use `&str` for a borrowed view. At runtime `&str` remains the
existing two-component (data pointer, byte length) representation.

## Current string support

`String` is currently represented by the standard library as `i8[]`. The
`std::string` module implements:

- `AsRef` for `String` (`i8[]`), with `Target = str` and result `&Target`
  (resolved to `&str`).
- `Deref` for `String` (`i8[]`), with `Target = str` and result `&Target`
  (resolved to `&str`).

Both operations reuse `string_as_str`; they do not allocate or copy bytes.
The caller must keep the owning `String` alive while the returned `&str` is
used. `String` values also compare by UTF-8 contents for `==` and `!=`,
including comparisons against `&str`; the compiler lowers owning values to
borrowed views and compares byte lengths and bytes rather than array handles.

## Current limitations

`Deref` currently supports an explicit `.deref()` call only. Automatic deref
coercion and `*value` lowering through `Deref` are not implemented yet.
Generic trait parameters, `AsMut`/`DerefMut`, and the complete Rust ownership
model are also future work.

The trait signatures now express references to associated types, so new
implementations can choose an unsized target such as `str` without encoding
the reference into the associated type itself:

```rust
trait AsRef {
    type Target;
    fn as_ref(self: Self) -> &Target;
}

trait Deref {
    type Target;
    fn deref(self: Self) -> &Target;
}
```


## Method lookup through `Deref`

Method-call resolution now has a conservative one-layer autoderef fallback.
When a receiver has no direct method, the compiler looks for a registered
`Deref` implementation, reads its associated `Target`, and retries lookup on
that target. If a matching method exists, the receiver is lowered through the
implementation's `deref` method before dispatch.

This is intentionally not recursive autoderef yet. It also does not synthesize
methods for `str`: a method must already be declared for the associated target.
Mutable autoderef and autoderef chains remain future work.


The method lookup fallback follows a bounded chain of up to 32 `Deref`
implementations and stops when a target repeats, preventing cycles. Direct
methods always take precedence over dereferenced methods. Tests cover direct
method precedence and fallback diagnostics for the `String -> &str` target.


## String view method lookup

The `String` dereference target now exposes `StrView::byte_len`. This provides
a concrete method that is available on `&str` but is not an owning-array
method, so `owned_string.byte_len()` exercises implicit method lookup through
`Deref`. The conversion borrows the existing UTF-8 buffer and returns its byte
length; it does not transfer or copy the string.

`StrView::is_empty()` is also available through `Deref`. It checks the
borrowed view's byte length, so it handles empty strings without reading the
buffer and treats UTF-8 strings as empty only when their byte length is zero.

`StrView::starts_with(prefix)` compares a borrowed prefix against the start
of a UTF-8 view. The comparison is byte-based (valid for UTF-8 prefix
boundaries), first rejects prefixes longer than the view, and requires no
allocation. Owned `String` values can call it through `Deref`.

`StrView::has_substring(needle)` searches for a UTF-8 byte sequence within a
borrowed view. An empty needle is contained in every view; a longer needle
fails immediately. The implementation performs no allocation and is exposed
on owned `String` values through `Deref`.

`StrView::ends_with(suffix)` checks a suffix by comparing the final bytes of
the borrowed UTF-8 view. Empty suffixes match, and suffixes longer than the
view fail. Owned `String` values expose this method through `Deref` without
allocation.

`StrView::trim_ascii()` returns a borrowed `&str` view with ASCII whitespace
removed from both ends (HT, LF, VT, FF, CR, and SPACE). It does not allocate,
copy, or modify the original string. This operation is intentionally ASCII-
specific; it does not claim to trim the full Unicode whitespace set.

`StrView::eq_ignore_ascii_case(other)` compares two borrowed UTF-8 views
using ASCII-only case folding. Bytes outside `A`–`Z` are compared unchanged,
so this is deliberately not Unicode case folding. It requires equal byte
lengths and performs no allocation. Owned `String` values can call it through
`Deref`.

`StrView::find_substring(needle)` returns the first matching byte offset, or
`-1` when no match exists. An empty needle matches at offset zero. Offsets
are byte offsets (not Unicode scalar or grapheme indices), and the search
does not allocate. Owned `String` values can call this method through
`Deref`.

`StrView::rfind_substring(needle)` returns the last matching byte offset, or
`-1` if absent. An empty needle matches at the end of the view (its byte
length). As with `find_substring`, offsets count UTF-8 bytes, and the search
does not allocate.

`StrView::strip_prefix(prefix)` and `strip_suffix(suffix)` return a borrowed
view with the matching byte sequence removed. If the requested sequence does
not match, they return the original view unchanged. Empty prefixes and
suffixes leave the view unchanged. Both operations are allocation-free and
preserve UTF-8 boundaries when the supplied prefix or suffix is valid UTF-8.

`StrView::count_substring(needle)` counts non-overlapping occurrences and
returns an `i64`. An empty needle is counted at every byte boundary, yielding
the view's byte length plus one. The operation is allocation-free; matching
and offsets are byte-based.

`StrView::is_ascii()` returns true when every byte is below `0x80` (the empty
view is ASCII). `contains_ascii_whitespace()` returns true when the view
contains at least one ASCII whitespace byte: horizontal tab, line feed,
vertical tab, form feed, carriage return, or space. Both inspect bytes
without allocating; non-ASCII UTF-8 bytes are not treated as whitespace.

## Scalar and display traits

Protea-source trait implementations may target built-in scalar types in
addition to declared types, dynamic arrays, and `&str`. `std::display` uses
this to implement `ToString` for every integer width, `f32`/`f64`, `bool`,
`char`, `error`, and `&str`; owning `String` values reach the `&str`
implementation through the existing `Deref` method lookup. Floats use fixed
notation for magnitudes in `[1e-15, 1e16)` and scientific notation outside it,
with at most 15 fractional digits and trailing zeros removed.
