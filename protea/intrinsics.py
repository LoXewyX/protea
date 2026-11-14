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

FEATURE_FLAGS = {
    "popcnt": "__protea_has_popcnt",
    "lzcnt": "__protea_has_lzcnt",
    "bmi1": "__protea_has_bmi1",
    "bmi2": "__protea_has_bmi2",
    "avx": "__protea_has_avx",
    "avx2": "__protea_has_avx2",
}
