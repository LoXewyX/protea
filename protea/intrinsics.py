"""Compiler-provided scalar and SIMD intrinsics with portable fallbacks."""

# Scalar: name -> (parameter types, return type, required CPU feature)
INTRINSICS = {
    "popcount": (("i64",), "i64", "popcnt"),
    "leading_zeros": (("i64",), "i64", "lzcnt"),
    "trailing_zeros": (("i64",), "i64", "bmi1"),
}

# SIMD intrinsics operate on four consecutive i64 values through raw pointers.
# They deliberately use raw pointers because the compiler cannot prove that a
# caller supplied four valid, suitably overlapping ranges. The generated code
# itself uses unaligned loads/stores, so 32-byte alignment is not required.
#
# name -> {params, return, feature, operation, family}
SIMD_INTRINSICS = {
    "avx_and_i64x4": {
        "params": ("*i64", "*i64", "*i64"),
        "ret": "void",
        "feature": "avx",
        "op": "and",
        "family": "avx",
    },
    "avx_or_i64x4": {
        "params": ("*i64", "*i64", "*i64"),
        "ret": "void",
        "feature": "avx",
        "op": "or",
        "family": "avx",
    },
    "avx_xor_i64x4": {
        "params": ("*i64", "*i64", "*i64"),
        "ret": "void",
        "feature": "avx",
        "op": "xor",
        "family": "avx",
    },
    "avx2_add_i64x4": {
        "params": ("*i64", "*i64", "*i64"),
        "ret": "void",
        "feature": "avx2",
        "op": "add",
        "family": "avx2",
    },
    "avx2_sub_i64x4": {
        "params": ("*i64", "*i64", "*i64"),
        "ret": "void",
        "feature": "avx2",
        "op": "sub",
        "family": "avx2",
    },
    "avx2_and_i64x4": {
        "params": ("*i64", "*i64", "*i64"),
        "ret": "void",
        "feature": "avx2",
        "op": "and",
        "family": "avx2",
    },
    "avx2_or_i64x4": {
        "params": ("*i64", "*i64", "*i64"),
        "ret": "void",
        "feature": "avx2",
        "op": "or",
        "family": "avx2",
    },
    "avx2_xor_i64x4": {
        "params": ("*i64", "*i64", "*i64"),
        "ret": "void",
        "feature": "avx2",
        "op": "xor",
        "family": "avx2",
    },
}

# Floating-point intrinsics use the same integer-bit representation as the rest
# of the backend: f32 values live in EAX and f64 values in RAX. SSE2 sqrt is
# part of the x86-64 baseline, so these need no CPU feature probe.
FLOAT_INTRINSICS = {
    "sqrt_f64": ("f64", "f64"),
    "sqrt_f32": ("f32", "f32"),
    "to_bits_f64": ("f64", "u64"),
    "from_bits_f64": ("u64", "f64"),
    "to_bits_f32": ("f32", "u32"),
    "from_bits_f32": ("u32", "f32"),
}

AVX2_COMPARE_INTRINSICS = {
    "avx2_cmpeq_mask_i64x4": {
        "params": ("*i64", "*i64"),
        "ret": "i64",
        "feature": "avx2",
    },
    "avx2_cmpeq_mask_u8x32": {
        "params": ("*u8", "*u8"),
        "ret": "i64",
        "feature": "avx2",
    },
}

BUILTIN_NAMES = frozenset(INTRINSICS) | frozenset(SIMD_INTRINSICS) | frozenset(
    AVX2_COMPARE_INTRINSICS
) | frozenset(
    FLOAT_INTRINSICS
) | frozenset(
    {
        "assert",
        "panic",
        "error",
        "type",
        "len",
        "size_of",
        "align_of",
        "offset_of",
        "unreachable",
        "as_slice",
        "as_mut_slice",
        "union_tag",
    }
)

FEATURE_FLAGS = {
    "popcnt": "__protea_has_popcnt",
    "lzcnt": "__protea_has_lzcnt",
    "bmi1": "__protea_has_bmi1",
    "bmi2": "__protea_has_bmi2",
    "avx": "__protea_has_avx",
    "avx2": "__protea_has_avx2",
}
