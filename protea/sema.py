from __future__ import annotations

import math
from copy import deepcopy
from typing import Any

from .errors import ProteaError, emit_warning, suggest_name
from .intrinsics import (
    AVX2_COMPARE_INTRINSICS,
    BUILTIN_NAMES,
    FLOAT_INTRINSICS,
    FMA_INTRINSICS,
    INTRINSICS,
    ROUNDING_INTRINSICS,
    SIMD_INTRINSICS,
)
from . import accel
from .typesys import (
    FLOAT_TYPES,
    INTEGER_TYPES,
    ArrayType,
    DynamicArrayType,
    EnumType,
    FunctionType,
    MultiReturnType,
    NullableType,
    RangeType,
    ReferenceType,
    SliceType,
    StructType,
    TupleType,
    TupleTypeSpec,
    make_tuple_type,
    UnionType,
    can_coerce,
    integer_bits,
    is_address_type,
    is_error_type,
    is_float_type,
    is_integer_type,
    is_integer_union,
    is_mut_ref_type,
    is_nullable_type,
    is_numeric,
    is_numeric_literal_expression,
    is_raw_pointer_type,
    is_ref_type,
    is_signed_integer,
    is_str_type,
    nullable_element,
    pointee_type,
    scalar_size,
    type_align,
    type_name,
    type_size,
)

SCALAR_TRAIT_TARGETS = frozenset(INTEGER_TYPES) | {
    "f16",
    "f32",
    "f64",
    "bool",
    "char",
    "error",
}


def _has_unsupported_range_return(typ: Any) -> bool:
    """Whether a function ret shape contains a Range<T> value.

    A bare `Range<T>` return uses the caller-provided aggregate buffer, but
    the position inside function-value and multi-ret signatures does not.
    """
    if isinstance(typ, RangeType):
        return True
    if isinstance(typ, MultiReturnType):
        return any(_has_unsupported_range_return(item) for item in typ.items)
    if isinstance(typ, FunctionType):
        return _has_unsupported_range_return(typ.ret)
    return False


def _unsupported_range_return_position(typ: Any) -> bool:
    """Whether a return type nests Range<T> where no ABI exists for it.

    `fn f() -> Range<T>` is supported; a Range inside a function type or a
    multi-ret tuple still has no value convention.
    """
    return not isinstance(typ, RangeType) and _has_unsupported_range_return(typ)


def _infer_generic_arguments(
    param_types: list[Any], arg_types: list[Any], type_params: list[str]
) -> dict[str, Any]:
    """Bind type parameters from the shape of each call argument.

    A parameter that is exactly a type parameter binds directly; a reference,
    raw pointer, or dynamic-array parameter binds the type parameter nested in
    it (`&mut T` from `&mut value`, `T[]` from an array element).  Only the
    first binding for a parameter is kept, so conflicting arguments surface as
    a type error at the concrete call instead of silently picking one.
    """

    bindings: dict[str, Any] = {}

    def match(declared: Any, actual: Any) -> None:
        if isinstance(declared, str):
            if declared in type_params:
                bindings.setdefault(declared, actual)
                return
            for prefix in ("&mut ", "&", "*"):
                if declared.startswith(prefix):
                    if isinstance(actual, str) and actual.startswith(prefix):
                        match(declared[len(prefix):], actual[len(prefix):])
                    return
            if declared.endswith("[]"):
                inner = declared[:-2]
                if isinstance(actual, DynamicArrayType):
                    match(inner, actual.element)
                elif isinstance(actual, str) and actual.endswith("[]"):
                    match(inner, actual[:-2])
            return
        if isinstance(declared, (ArrayType, DynamicArrayType, SliceType, RangeType)):
            if isinstance(actual, type(declared)):
                match(declared.element, actual.element)
            return
        if isinstance(declared, MultiReturnType) and isinstance(
            actual, MultiReturnType
        ) and len(declared.items) == len(actual.items):
            for declared_item, actual_item in zip(
                declared.items, actual.items, strict=False
            ):
                match(declared_item, actual_item)

    for declared, actual in zip(param_types, arg_types, strict=False):
        match(declared, actual)
    return bindings


def _explicit_lifetimes(typ: Any) -> set[str]:
    """Collect source-level lifetime annotations without changing runtime types."""
    lifetime = getattr(typ, "lifetime", None)
    result = {lifetime} if lifetime is not None else set()
    if isinstance(typ, FunctionType):
        for item in typ.params:
            result.update(_explicit_lifetimes(item))
        result.update(_explicit_lifetimes(typ.ret))
    elif isinstance(typ, (ArrayType, DynamicArrayType, RangeType)):
        result.update(_explicit_lifetimes(typ.element))
    elif isinstance(typ, MultiReturnType):
        for item in typ.items:
            result.update(_explicit_lifetimes(item))
    return result


class SemanticAnalyzer:
    """Name resolution, type checking, definite initialization, and conservative borrow checking."""

    def __init__(self, program: dict[str, Any]):
        self.program = program
        # `--allow-unused` (lint mode): a declaration without `@unused` is not
        # an error. Items explicitly marked `@unused` that are used still warn.
        self.allow_unused = bool(program.get("_allow_unused"))
        self.native_call_specs: dict[str, dict[str, Any]] = program.get(
            "_native_call_specs", {}
        )
        self.asm_globals: dict[str, dict[str, Any]] = program.get("_asm_globals", {})
        self.struct_types: dict[str, StructType] = {
            # Compiler-provided atomic cell. Its single field is at offset 0,
            # so a pointer to the cell is ABI-compatible with *i64.
            "AtomicI64": StructType("AtomicI64", (("value", "i64", 0),), 8, 8),
        }
        self.enum_types: dict[str, EnumType] = {}
        self.type_aliases: dict[str, Any] = {
            item["name"]: item["target"]
            for item in program.get("type_aliases", [])
        }
        self._resolving_aliases: set[str] = set()
        self.traits: dict[str, dict[str, Any]] = {
            item["name"]: item for item in program.get("traits", [])
        }
        if "Drop" in self.traits:
            raise ProteaError("Drop is a reserved built-in iface")
        # Drop is a language-provided trait. Its implementation is invoked by
        # generated cleanup code at lexical scope exits; the runtime itself
        # does not need a collector or a reference counter.
        self.traits["Drop"] = {
            "name": "Drop",
            "methods": [
                {"name": "drop", "params": [("self", "&mut Self")], "ret": "void"}
            ],
        }
        # Generic methods are templates, not executable functions. Keep them
        # outside normal resolution until an explicit `value.method<T>()` call
        # creates a concrete specialization.
        self.generic_methods: dict[tuple[str, str], dict[str, Any]] = {}
        self.generic_funcs: dict[str, dict[str, Any]] = {}
        self._generic_specializations: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
        self._generic_counter = 0
        concrete_funcs: list[dict[str, Any]] = []
        for fn in program["funcs"]:
            type_params = fn.get("type_params") or []
            if not type_params:
                concrete_funcs.append(fn)
                continue
            if not fn.get("method_owner"):
                key = fn["name"]
                if key in self.generic_funcs:
                    raise ProteaError(f"duplicate generic function {key}")
                self.generic_funcs[key] = fn
                continue
            if fn.get("trait_name"):
                raise ProteaError(
                    "generic methods in interface implementations are not supported yet"
                )
            key = (
                fn["method_owner"],
                fn.get("source_name", fn["name"].split("__", 1)[-1]),
            )
            if key in self.generic_methods:
                raise ProteaError(f"duplicate generic method {key[0]}.{key[1]}")
            self.generic_methods[key] = fn
        self._raw_declared_type_names: set[str] = set()
        self._collect_raw_type_names(program)
        program["funcs"] = concrete_funcs
        self.method_signatures: dict[tuple[str, str], dict[str, Any]] = {}
        self._build_user_types()
        self._validate_lifetimes()
        self._resolve_program_types()
        self.functions: dict[str, dict[str, Any]] = {}
        self.externs: dict[str, dict[str, Any]] = {}
        for fn in program["funcs"]:
            if fn["name"] in BUILTIN_NAMES:
                raise ProteaError(f"{fn['name']} is a reserved compiler intrinsic")
            if fn["name"] in self.functions:
                raise ProteaError(f"duplicate function {fn['name']}")
            self.functions[fn["name"]] = fn
            if fn.get("method_owner"):
                key = (
                    fn["method_owner"],
                    fn.get("source_name", fn["name"].split("__", 1)[-1]),
                )
                if key in self.method_signatures:
                    raise ProteaError(f"duplicate method {key[0]}.{key[1]}")
                self.method_signatures[key] = fn
        for fn in program["externs"]:
            if fn["name"] in BUILTIN_NAMES:
                raise ProteaError(f"{fn['name']} is a reserved compiler intrinsic")
            if fn["name"] in self.functions or fn["name"] in self.externs:
                raise ProteaError(f"duplicate function declaration {fn['name']}")
            self.externs[fn["name"]] = fn
            if fn.get("method_owner"):
                key = (
                    fn["method_owner"],
                    fn.get("source_name", fn["name"].split("__", 1)[-1]),
                )
                if key in self.method_signatures:
                    raise ProteaError(f"duplicate method {key[0]}.{key[1]}")
                self.method_signatures[key] = fn
        self._validate_impls()
        if "main" not in self.functions:
            raise ProteaError("program must define fn main()")
        main_params = self.functions["main"]["params"]
        if main_params and not (
            len(main_params) == 1
            and isinstance(main_params[0][1], DynamicArrayType)
            and main_params[0][1].element == "&str"
        ):
            raise ProteaError(
                "main accepts either no parameters or one immutable `&str[]` command-line argument slice"
            )

    def _collect_raw_type_names(self, program: dict[str, Any]) -> None:
        """Capture type references before aliases are resolved into ABI types."""

        def mark_type(typ: Any) -> None:
            if typ is None or isinstance(typ, (dict, list, tuple)):
                return
            if isinstance(typ, str):
                name = typ
                for prefix in ("&mut ", "&", "*"):
                    if name.startswith(prefix):
                        name = name[len(prefix):]
                        break
                while name.endswith("]"):
                    start = name.rfind("[")
                    if start < 0:
                        break
                    name = name[:start]
                self._raw_declared_type_names.add(name)
                return
            name = getattr(typ, "name", None)
            if isinstance(name, str):
                self._raw_declared_type_names.add(name)
            for attribute in ("element", "ret"):
                child = getattr(typ, attribute, None)
                if child is not None:
                    mark_type(child)
            for item in getattr(typ, "items", ()) or ():
                mark_type(item)
            for item in getattr(typ, "params", ()) or ():
                mark_type(item)

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                for key in ("type", "ret", "target"):
                    if key in value:
                        mark_type(value[key])
                if value.get("kind") == "struct_lit":
                    self._raw_declared_type_names.add(value.get("name", ""))
                if value.get("kind") == "var":
                    name = value.get("name", "")
                    if "::" in name:
                        self._raw_declared_type_names.add(name.rsplit("::", 1)[0])
                for child_key, child in value.items():
                    if child_key in ("type", "ret", "target"):
                        continue
                    if child_key == "params" and isinstance(child, list):
                        for param in child:
                            if isinstance(param, (list, tuple)) and len(param) == 2:
                                mark_type(param[1])
                        continue
                    if child_key == "fields" and isinstance(child, list):
                        for field in child:
                            if isinstance(field, (list, tuple)) and len(field) == 2:
                                mark_type(field[1])
                        continue
                    walk(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child)

        for key in (
            "funcs", "externs", "globals", "constants", "structs", "enums",
            "type_aliases", "impls",
        ):
            walk(program.get(key, []))

    def _validate_lifetimes(self) -> None:
        """Validate explicit lifetime names and reference-ret provenance."""
        for fn in (*self.program["funcs"], *self.program["externs"]):
            declared = set(fn.get("lifetimes", []))
            used: set[str] = set()
            parameter_lifetimes: set[str] = set()
            for _name, typ in fn.get("params", []):
                names = _explicit_lifetimes(typ)
                used.update(names)
                parameter_lifetimes.update(names)
            used.update(_explicit_lifetimes(fn.get("ret")))

            def visit(value: Any, used: set[str] = used) -> None:
                if isinstance(value, dict):
                    if "type" in value:
                        used.update(_explicit_lifetimes(value["type"]))
                    for child in value.values():
                        visit(child)
                elif isinstance(value, (list, tuple)):
                    for child in value:
                        visit(child)

            visit(fn.get("body", []))
            unknown = sorted(used - declared - {"static"})
            if unknown:
                raise ProteaError(
                    f"function {fn['name']}: unknown lifetime parameter(s): "
                    + ", ".join(f"'{name}" for name in unknown)
                )
            returned = _explicit_lifetimes(fn.get("ret")) - {"static"}
            if returned - parameter_lifetimes:
                name = sorted(returned - parameter_lifetimes)[0]
                raise ProteaError(
                    f"function {fn['name']}: returned lifetime '{name} "
                    "does not come from a reference parameter"
                )

    def _resolve_type(self, typ: Any, self_type: str | None = None) -> Any:
        if isinstance(typ, FunctionType):
            params = tuple(self._resolve_type(item, self_type) for item in typ.params)
            ret = self._resolve_type(typ.ret, self_type)
            if _has_unsupported_range_return(ret):
                raise ProteaError("function types cannot ret Range<T> values yet")
            return FunctionType(params, ret, typ.thread_entry)
        if isinstance(typ, ArrayType):
            return ArrayType(self._resolve_type(typ.element, self_type), typ.count)
        if isinstance(typ, DynamicArrayType):
            return DynamicArrayType(
                self._resolve_type(typ.element, self_type), typ.growth
            )
        if isinstance(typ, SliceType):
            element = self._resolve_type(typ.element, self_type)
            if not isinstance(element, str) or not (
                is_numeric(element) or element in ("bool", "char", "error", "&str")
            ):
                raise ProteaError("slices require a supported scalar or &str element type")
            return SliceType(element, typ.mutable, typ.step)
        if isinstance(typ, TupleTypeSpec):
            return make_tuple_type(tuple(self._resolve_type(item, self_type) for item in typ.items))
        if isinstance(typ, MultiReturnType):
            items = tuple(self._resolve_type(item, self_type) for item in typ.items)
            if any(_has_unsupported_range_return(item) for item in items):
                raise ProteaError("multi-ret values cannot contain Range<T> yet")
            return MultiReturnType(items)
        if isinstance(typ, RangeType):
            element = self._resolve_type(typ.element, self_type)
            if not is_integer_type(element):
                raise ProteaError("Range<T> requires an integer or char element type")
            return RangeType(element)
        if isinstance(typ, NullableType):
            return NullableType(self._resolve_type(typ.element, self_type))
        if isinstance(typ, UnionType):
            return UnionType(tuple(self._resolve_type(m, self_type) for m in typ.members))
        if not isinstance(typ, str):
            return typ
        if typ in self.type_aliases:
            if typ in self._resolving_aliases:
                raise ProteaError(f"type alias {typ!r} is recursive")
            self._resolving_aliases.add(typ)
            try:
                return self._resolve_type(self.type_aliases[typ], self_type)
            finally:
                self._resolving_aliases.remove(typ)
        if typ in ("std::atomic::AtomicI64", "atomic::AtomicI64"):
            typ = "AtomicI64"
        # `&str` is the builtin immutable UTF-8 slice (pointer + byte length).
        # `String` is currently the owning UTF-8 byte-buffer representation used
        # by std::string: the existing i8[] handle. Keeping this
        # alias at type resolution makes String and i8[] ABI-compatible while
        # the language's nominal owning-string/drop model is developed.
        if typ == "&str":
            return typ
        # `str` is an unsized UTF-8 sequence. It is a valid associated-type
        # target (for example AsRef<Target = str>) but never a by-value value.
        if typ == "str":
            return typ
        if typ == "String":
            return DynamicArrayType("i8")
        for prefix in ("&mut ", "&", "*"):
            if typ.startswith(prefix):
                inner = typ[len(prefix) :]
                if prefix == "&" and inner == "str":
                    return "&str"
                # A pointer or reference to a named-field type is one word, so
                # it can name a type that is still being built. This is what
                # makes self-referential (recursive) structures expressible;
                # by-value recursive fields still fail in _build_user_types.
                if prefix != "" and any(
                    item["name"] == inner for item in self.program.get("structs", [])
                ):
                    return prefix + inner
                resolved = self._resolve_type(inner, self_type)
                return prefix + type_name(resolved)
        if typ == "Self" and self_type is not None:
            return self._resolve_type(self_type)
        if typ.endswith("?"):
            return NullableType(self._resolve_type(typ[:-1], self_type))
        if typ.endswith("[]"):
            element_name = typ[:-2]
            element = self._resolve_type(element_name)
            if not (
                is_numeric(nullable_element(element))
                or nullable_element(element) in ("bool", "error")
                or isinstance(nullable_element(element), StructType)
            ):
                raise ProteaError(
                    f"dynamic arrays do not support elements of type {type_name(element)!r}; "
                    "supported elements are integer, floating-point, bool, char, and error scalars"
                )
            return DynamicArrayType(element)
        if typ in self.struct_types:
            return self.struct_types[typ]
        if typ in self.enum_types:
            return self.enum_types[typ]
        if typ == "f128":
            raise ProteaError(
                "f128 is not implemented: binary128 requires 16-byte values and "
                "software arithmetic (libgcc __addtf3 and related helpers); "
                "use f64 or an external quad-precision library"
            )
        if typ in (
            "i8",
            "i16",
            "i32",
            "i64",
            "u8",
            "u16",
            "u32",
            "u64",
            "f16",
            "f32",
            "f64",
            "char",
            "bool",
            "error",
            "void",
            "infer",
            "null",
            "&str",
        ):
            return typ
        candidates = (
            set(self.struct_types) | set(self.enum_types) | set(self.type_aliases)
        )
        raise ProteaError(f"unknown type {typ!r}", hint=suggest_name(typ, candidates))

    def _substitute_generic_type(
        self, typ: Any, substitutions: dict[str, Any]
    ) -> Any:
        """Replace generic type parameters with concrete resolved types."""
        if isinstance(typ, str):
            if typ in substitutions:
                return substitutions[typ]
            # Recurse into reference/pointer prefixes and dynamic-array suffixes:
            # a parameter type such as `&mut T[]` must substitute the `T` inside
            # both wrappers, not only when the whole spelling is the parameter.
            for prefix in ("&mut ", "&", "*"):
                if typ.startswith(prefix):
                    inner = self._substitute_generic_type(
                        typ[len(prefix):], substitutions
                    )
                    inner_name = inner if isinstance(inner, str) else type_name(inner)
                    return prefix + inner_name
            if typ.endswith("[]"):
                inner = self._substitute_generic_type(typ[:-2], substitutions)
                inner_name = inner if isinstance(inner, str) else type_name(inner)
                return inner_name + "[]"
            return typ
        if isinstance(typ, ArrayType):
            return ArrayType(
                self._substitute_generic_type(typ.element, substitutions), typ.count
            )
        if isinstance(typ, DynamicArrayType):
            return DynamicArrayType(
                self._substitute_generic_type(typ.element, substitutions),
                typ.growth,
            )
        if isinstance(typ, SliceType):
            return SliceType(
                self._substitute_generic_type(typ.element, substitutions),
                typ.mutable,
                typ.step,
            )
        if isinstance(typ, RangeType):
            return RangeType(
                self._substitute_generic_type(typ.element, substitutions)
            )
        if isinstance(typ, MultiReturnType):
            return MultiReturnType(
                tuple(
                    self._substitute_generic_type(item, substitutions)
                    for item in typ.items
                )
            )
        if isinstance(typ, FunctionType):
            return FunctionType(
                tuple(
                    self._substitute_generic_type(item, substitutions)
                    for item in typ.params
                ),
                self._substitute_generic_type(typ.ret, substitutions),
                typ.thread_entry,
            )
        return typ

    def _substitute_generic_ast(
        self, value: Any, substitutions: dict[str, Any]
    ) -> None:
        if isinstance(value, dict):
            for key, child in list(value.items()):
                if key == "_type":
                    continue
                if key == "type":
                    value[key] = self._substitute_generic_type(child, substitutions)
                elif key == "type_args":
                    value[key] = [
                        self._substitute_generic_type(item, substitutions)
                        for item in child
                    ]
                elif key == "target" and not isinstance(child, dict):
                    value[key] = self._substitute_generic_type(child, substitutions)
                else:
                    self._substitute_generic_ast(child, substitutions)
        elif isinstance(value, list):
            for child in value:
                self._substitute_generic_ast(child, substitutions)

    def _specialize_generic_method(
        self, template: dict[str, Any], type_args: list[Any]
    ) -> dict[str, Any]:
        params = template.get("type_params") or []
        method_name = template.get("source_name", template["name"])
        if len(type_args) != len(params):
            raise ProteaError(
                f"generic method {method_name!r} expects {len(params)} type argument(s), "
                f"received {len(type_args)}"
            )
        resolved_args = [self._resolve_type(arg) for arg in type_args]
        key = (template["name"], tuple(type_name(arg) for arg in resolved_args))
        existing = self._generic_specializations.get(key)
        if existing is not None:
            return existing
        if template["ret"] == "infer":
            if template.get("explicit_ret"):
                raise ProteaError(
                    f"generic method {method_name!r} must declare an explicit return type"
                )
            # No `->` at all means the function returns nothing; without an
            # explicit return type there is nothing to substitute, so the
            # specialization is void rather than a rejected inferred type.
            template = deepcopy(template)
            template["ret"] = "void"
        substitutions = dict(zip(params, resolved_args, strict=False))
        fn = deepcopy(template)
        self._generic_counter += 1
        fn["name"] = f"__protea_generic_{self._generic_counter}"
        fn["type_params"] = []
        fn["_generic_specialization"] = key
        fn["params"] = [
            (name, self._substitute_generic_type(typ, substitutions))
            for name, typ in fn["params"]
        ]
        fn["ret"] = self._substitute_generic_type(fn["ret"], substitutions)
        self._substitute_generic_ast(fn.get("body", []), substitutions)
        owner = fn.get("method_owner")
        fn["params"] = [
            (name, self._resolve_type(typ, owner)) for name, typ in fn["params"]
        ]
        fn["ret"] = self._resolve_type(fn["ret"], owner)
        if any(typ == "str" for _name, typ in fn["params"]) or fn["ret"] == "str":
            raise ProteaError(
                f"generic method {method_name!r}: unsized str cannot be passed or returned by value; use &str"
            )
        if any(
            isinstance(typ, StructType) and self.type_needs_drop(typ)
            for _name, typ in fn["params"]
        ) or (
            isinstance(fn["ret"], StructType) and self.type_needs_drop(fn["ret"])
        ):
            raise ProteaError(
                f"generic method {method_name!r}: Drop-managed named-field types cannot be passed or returned by value; pass them by reference"
            )
        if _unsupported_range_return_position(fn["ret"]):
            raise ProteaError(
                f"generic method {method_name!r}: ret type cannot contain a Range<T> value yet"
            )
        self._resolve_statement_types(fn.get("body", []), owner)
        self._generic_specializations[key] = fn
        self.functions[fn["name"]] = fn
        self.program["funcs"].append(fn)
        return fn

    def _specialize_generic_func(
        self, template: dict[str, Any], type_args: list[Any]
    ) -> dict[str, Any]:
        params = template.get("type_params") or []
        func_name = template.get("source_name", template["name"])
        if len(type_args) != len(params):
            raise ProteaError(
                f"generic function {func_name!r} expects {len(params)} type argument(s), "
                f"received {len(type_args)}"
            )
        resolved_args = [self._resolve_type(arg) for arg in type_args]
        key = (template["name"], tuple(type_name(arg) for arg in resolved_args))
        existing = self._generic_specializations.get(key)
        if existing is not None:
            return existing
        if template["ret"] == "infer":
            if template.get("explicit_ret"):
                raise ProteaError(
                    f"generic function {func_name!r} must declare an explicit return type"
                )
            # A generic function with no `->` returns nothing. Its body is not
            # inferred before specialization, so treat the missing annotation
            # as `void` instead of rejecting every void generic helper.
            template = deepcopy(template)
            template["ret"] = "void"
        substitutions = dict(zip(params, resolved_args, strict=False))
        fn = deepcopy(template)
        self._generic_counter += 1
        fn["name"] = f"__protea_generic_{self._generic_counter}"
        fn["type_params"] = []
        fn["_generic_specialization"] = key
        fn["params"] = [
            (name, self._substitute_generic_type(typ, substitutions))
            for name, typ in fn["params"]
        ]
        fn["ret"] = self._substitute_generic_type(fn["ret"], substitutions)
        self._substitute_generic_ast(fn.get("body", []), substitutions)
        owner = None
        fn["params"] = [
            (name, self._resolve_type(typ, owner)) for name, typ in fn["params"]
        ]
        fn["ret"] = self._resolve_type(fn["ret"], owner)
        if any(typ == "str" for _name, typ in fn["params"]) or fn["ret"] == "str":
            raise ProteaError(
                f"generic function {func_name!r}: unsized str cannot be passed or returned by value; use &str"
            )
        if any(
            isinstance(typ, StructType) and self.type_needs_drop(typ)
            for _name, typ in fn["params"]
        ) or (
            isinstance(fn["ret"], StructType) and self.type_needs_drop(fn["ret"])
        ):
            raise ProteaError(
                f"generic function {func_name!r}: Drop-managed named-field types cannot be passed or returned by value; pass them by reference"
            )
        if _unsupported_range_return_position(fn["ret"]):
            raise ProteaError(
                f"generic function {func_name!r}: ret type cannot contain a Range<T> value yet"
            )
        self._resolve_statement_types(fn.get("body", []), owner)
        self._generic_specializations[key] = fn
        self.functions[fn["name"]] = fn
        self.program["funcs"].append(fn)
        return fn

    def _build_user_types(self) -> None:
        for declaration in self.program.get("enums", []):
            name = declaration["name"]
            if name in self.enum_types or any(
                s["name"] == name for s in self.program.get("structs", [])
            ):
                raise ProteaError(f"duplicate type declaration {name}")
            self.enum_types[name] = EnumType(name, tuple(declaration["variants"]))
        self.field_visibilities: dict[str, dict[str, str]] = {}
        self.type_paths: dict[str, str | None] = {}
        raw_structs = {item["name"]: item for item in self.program.get("structs", [])}
        for name in raw_structs:
            if name in self.enum_types or name in self.struct_types:
                raise ProteaError(f"duplicate type declaration {name}")

        building: set[str] = set()

        def build(name: str) -> StructType:
            existing = self.struct_types.get(name)
            if existing is not None:
                return existing
            if name in building:
                raise ProteaError(
                    f"type {name}: recursive by-value fields are not allowed; use a pointer or reference"
                )
            declaration = raw_structs.get(name)
            if declaration is None:
                candidates = (
                    set(raw_structs)
                    | set(self.enum_types)
                    | set(self.struct_types)
                    | set(self.type_aliases)
                )
                raise ProteaError(
                    f"unknown type {name!r}", hint=suggest_name(name, candidates)
                )
            building.add(name)
            self.type_paths[name] = declaration.get("path")
            declared_visibilities = declaration.get("field_visibilities")
            self.field_visibilities[name] = (
                dict(declared_visibilities)
                if declared_visibilities is not None
                else {
                    field_name: "pub"
                    for field_name, _raw_type in declaration["fields"]
                }
            )
            fields: list[tuple[str, Any, int]] = []
            cursor = 0
            max_align = 1
            seen: set[str] = set()
            for field_name, raw_type in declaration["fields"]:
                if field_name in seen:
                    raise ProteaError(f"type {name}: duplicate field {field_name!r}")
                seen.add(field_name)
                field_type = self._resolve_type(raw_type)
                if field_type == "str":
                    raise ProteaError(
                        f"type {name}: unsized str cannot be stored by value; use a reference"
                    )
                if isinstance(field_type, str) and field_type in raw_structs:
                    field_type = build(field_type)
                if isinstance(field_type, RangeType):
                    raise ProteaError(
                        f"type {name}: Range<T> fields are not supported yet"
                    )
                alignment = min(type_align(field_type), 8)
                size = type_size(field_type)
                if declaration.get("repr_c"):
                    c_field_ok = (
                        field_type in (
                            "bool", "i8", "u8", "i16", "u16", "i32", "u32",
                            "i64", "u64", "f16", "f32", "f64", "char",
                        )
                        or (isinstance(field_type, StructType) and field_type.repr_c)
                        or (isinstance(field_type, str) and field_type.startswith("*"))
                    )
                    if not c_field_ok:
                        raise ProteaError(
                            f"type {name}: field {field_name!r} has no supported C representation"
                        )
                cursor = (cursor + alignment - 1) // alignment * alignment
                fields.append((field_name, field_type, cursor))
                cursor += size
                max_align = max(max_align, alignment)
            cursor = (cursor + max_align - 1) // max_align * max_align
            result = StructType(
                name, tuple(fields), cursor, max_align,
                repr_c=bool(declaration.get("repr_c", False)),
            )
            self.struct_types[name] = result
            building.remove(name)
            return result

        for name in raw_structs:
            build(name)

    def _resolve_program_types(self) -> None:
        for fn in self.program["funcs"]:
            owner = fn.get("method_owner")
            fn["params"] = [
                (name, self._resolve_type(typ, owner)) for name, typ in fn["params"]
            ]
            fn["ret"] = self._resolve_type(fn["ret"], owner)
            if any(typ == "str" for _name, typ in fn["params"]) or fn["ret"] == "str":
                raise ProteaError(
                    f"function {fn['name']}: unsized str cannot be passed or returned by value; use &str"
                )
            if any(
                isinstance(typ, StructType) and self.type_needs_drop(typ)
                for _name, typ in fn["params"]
            ) or (
                isinstance(fn["ret"], StructType) and self.type_needs_drop(fn["ret"])
            ):
                raise ProteaError(
                    f"function {fn['name']}: Drop-managed named-field types cannot be passed or returned by value; pass them by reference"
                )
            if _unsupported_range_return_position(fn["ret"]):
                raise ProteaError(
                    f"function {fn['name']}: ret type cannot contain a Range<T> value yet"
                )
            self._resolve_statement_types(fn.get("body", []), owner)
        for fn in self.program["externs"]:
            owner = fn.get("method_owner")
            fn["params"] = [
                (name, self._resolve_type(typ, owner)) for name, typ in fn["params"]
            ]
            fn["ret"] = self._resolve_type(fn["ret"], owner)
            fn["_c_pointer_structs"] = {
                name: self.struct_types[pointee]
                for name, typ in fn["params"]
                if is_raw_pointer_type(typ)
                for pointee in [typ[1:]]
                if pointee in self.struct_types
            }
            if any(typ == "str" for _name, typ in fn["params"]) or fn["ret"] == "str":
                raise ProteaError(
                    f"extern function {fn['name']}: unsized str cannot be passed or returned by value; use &str"
                )
            if any(isinstance(typ, RangeType) for _name, typ in fn["params"]):
                raise ProteaError(
                    f"extern function {fn['name']}: Range<T> parameters are only supported for Protea functions"
                )
            if any(isinstance(typ, StructType) for _name, typ in fn["params"]) or isinstance(fn["ret"], StructType):
                raise ProteaError(
                    f"extern function {fn['name']}: named-field types cannot be passed or returned by value through the C ABI; use a pointer"
                )
            if _has_unsupported_range_return(fn["ret"]):
                raise ProteaError(
                    f"extern function {fn['name']}: ret type cannot contain a Range<T> value"
                )
        for implementation in self.program.get("impls", []):
            target = implementation["target"]
            resolved_target = self._resolve_type(target)
            bare_target = nullable_element(resolved_target)
            if (
                not isinstance(resolved_target, (StructType, DynamicArrayType))
                and resolved_target != "&str"
                and resolved_target not in SCALAR_TRAIT_TARGETS
                and bare_target not in SCALAR_TRAIT_TARGETS
            ):
                raise ProteaError(
                    f"class target {type_name(resolved_target)!r} must be a declared type, supported dynamic array, built-in scalar, or built-in string slice"
                )
            implementation["_target_type"] = resolved_target
            if (
                implementation.get("trait")
                and implementation["trait"] not in self.traits
            ):
                raise ProteaError(f"unknown iface {implementation['trait']!r}")
            if implementation.get("trait") == "Drop" and not isinstance(
                resolved_target, StructType
            ):
                raise ProteaError("Drop can only be implemented for declared types")
        self.drop_struct_names = {
            implementation["_target_type"].name
            for implementation in self.program.get("impls", [])
            if implementation.get("trait") == "Drop"
            and isinstance(implementation.get("_target_type"), StructType)
        }

    def type_needs_drop(self, typ: Any) -> bool:
        if isinstance(typ, DynamicArrayType):
            return not is_str_type(typ.element)
        return isinstance(typ, StructType) and (
            typ.name in getattr(self, "drop_struct_names", set())
            or any(
                self.type_needs_drop(field_type)
                for _field_name, field_type, _offset in typ.fields
            )
        )

    def _resolve_statement_types(
        self, statements: list[dict[str, Any]], self_type: str | None
    ) -> None:
        for st in statements:
            if st.get("kind") == "var" and st.get("type") not in (None, "infer"):
                st["type"] = self._resolve_type(st["type"], self_type)
            if st.get("kind") == "for_in":
                pass
            for value in st.values():
                if isinstance(value, list):
                    if value and isinstance(value[0], dict):
                        self._resolve_statement_types(value, self_type)
                elif isinstance(value, dict) and "kind" in value:
                    self._resolve_expression_types(value, self_type)

    def _resolve_expression_types(
        self, node: dict[str, Any], self_type: str | None
    ) -> None:
        for key, value in list(node.items()):
            if key in ("type", "_type", "_element_type"):
                continue
            if isinstance(value, dict) and "kind" in value:
                self._resolve_expression_types(value, self_type)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, tuple) and len(item) == 2:
                        continue
                    if isinstance(item, dict) and "kind" in item:
                        self._resolve_expression_types(item, self_type)
        if node.get("kind") == "struct_lit":
            pass

    def _validate_impls(self) -> None:
        for implementation in self.program.get("impls", []):
            trait_name = implementation.get("trait")
            if not trait_name:
                continue
            trait = self.traits[trait_name]
            target_type = implementation.get("_target_type", implementation["target"])
            target_name = type_name(target_type)
            impl_method_names = {
                method.get("source_name", method.get("name", "").split("__", 1)[-1])
                for method in implementation.get("methods", [])
            }
            methods = {
                method_name: self.method_signatures.get((target_name, method_name))
                for method_name in impl_method_names
            }
            for required in trait["methods"]:
                method_name = required["name"]
                actual = methods.get(method_name)
                if actual is None:
                    raise ProteaError(
                        f"trait {target_name}: {trait_name} is missing method {method_name!r}"
                    )
                trait_associated = trait.get("associated_types", [])
                impl_associated = implementation.get("associated_types", {})
                if not isinstance(trait_associated, list) or not isinstance(
                    impl_associated, dict
                ):
                    raise ProteaError(
                        f"trait {target_name}: {trait_name}: invalid associated type declarations"
                    )
                missing_associated = set(trait_associated) - set(impl_associated)
                extra_associated = set(impl_associated) - set(trait_associated)
                if missing_associated:
                    raise ProteaError(
                        f"trait {target_name}: {trait_name}: missing associated types "
                        f"{', '.join(sorted(missing_associated))}"
                    )
                if extra_associated:
                    raise ProteaError(
                        f"trait {target_name}: {trait_name}: unknown associated types "
                        f"{', '.join(sorted(extra_associated))}"
                    )

                def resolve_trait_type(
                    raw_type: Any,
                    impl_associated: dict[str, Any] = impl_associated,
                    target_type: Any = target_type,
                ) -> Any:
                    if isinstance(raw_type, str):
                        if raw_type in impl_associated:
                            raw_type = impl_associated[raw_type]
                        else:
                            for prefix in ("&mut ", "&", "*"):
                                if raw_type.startswith(prefix):
                                    associated_name = raw_type[len(prefix):]
                                    if associated_name in impl_associated:
                                        raw_type = prefix + impl_associated[associated_name]
                                    break
                    elif isinstance(raw_type, MultiReturnType):
                        raw_type = MultiReturnType(
                            tuple(
                                impl_associated.get(item, item)
                                if isinstance(item, str)
                                else item
                                for item in raw_type.items
                            )
                        )
                    return self._resolve_type(raw_type, target_type)

                expected_params = [
                    (name, resolve_trait_type(typ)) for name, typ in required["params"]
                ]
                if [typ for _name, typ in expected_params] != [
                    typ for _name, typ in actual["params"]
                ]:
                    raise ProteaError(
                        f"trait {target_name}: {trait_name}: method {method_name} has an incompatible parameter signature"
                    )
                expected_ret = resolve_trait_type(required["ret"])
                if actual["ret"] not in ("infer", expected_ret):
                    raise ProteaError(
                        f"trait {target_name}: {trait_name}: method {method_name} has an incompatible ret type"
                    )
                if trait_name == "Drop" and (
                    expected_params != [("self", "&mut " + target_name)]
                    or expected_ret != "void"
                ):
                    raise ProteaError(
                        f"trait {target_name}: Drop: drop must have signature fn drop(self: &mut Self)"
                    )
            extra = set(methods) - {item["name"] for item in trait["methods"]}
            if extra:
                raise ProteaError(
                    f"trait {target_name}: {trait_name}: methods not declared by iface: {', '.join(sorted(extra))}"
                )

    def run(self) -> dict[str, Any]:
        self._infer_returns()
        self._validate_thread_entry_points()
        for fn in self.program["funcs"]:
            try:
                FunctionSemantics(self, fn).run()
            except ProteaError as exc:
                exc.add_location(
                    path=fn.get("path"), line=fn.get("line"), col=fn.get("col")
                )
                raise
        self._check_unused_functions()
        self._check_unused_declarations()
        self._check_unused_imports()
        self.program["_struct_types"] = dict(self.struct_types)
        main_ret = self.functions["main"]["ret"]
        if not (
            main_ret == "void"
            or main_ret == "error"
            or (isinstance(main_ret, NullableType) and main_ret.element == "error")
        ):
            raise ProteaError(
                "main must not ret a value; use `fn main()` or `fn main() -> error` or `fn main() -> error?`"
            )
        return self.program

    def _check_unused_declarations(self) -> None:
        """Require `@unused` on a root type/global/constant nothing references."""
        names: set[str] = set(self._raw_declared_type_names)

        def mark_type(typ: Any) -> None:
            if typ is None or isinstance(typ, (dict, list, tuple)):
                return
            if isinstance(typ, str):
                name = typ
                for prefix in ("&mut ", "&", "*"):
                    if name.startswith(prefix):
                        name = name[len(prefix):]
                        break
                while name.endswith("]"):
                    start = name.rfind("[")
                    if start < 0:
                        break
                    name = name[:start]
                names.add(name)
                return
            name = getattr(typ, "name", None)
            if isinstance(name, str):
                names.add(name)
            for attribute in ("element", "ret"):
                child = getattr(typ, attribute, None)
                if child is not None:
                    mark_type(child)
            for item in getattr(typ, "items", ()) or ():
                mark_type(item)
            for item in getattr(typ, "params", ()) or ():
                mark_type(item)

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                for key in ("type", "ret", "target"):
                    if key in value:
                        mark_type(value[key])
                if value.get("kind") == "struct_lit":
                    names.add(value.get("name", ""))
                if value.get("kind") == "var":
                    name = value.get("name", "")
                    if "::" in name:
                        names.add(name.rsplit("::", 1)[0])
                for child_key, child in value.items():
                    if child_key in ("type", "ret", "target"):
                        continue
                    if child_key == "params" and isinstance(child, list):
                        for param in child:
                            if isinstance(param, (list, tuple)) and len(param) == 2:
                                mark_type(param[1])
                        continue
                    if child_key == "fields" and isinstance(child, list):
                        for field in child:
                            if isinstance(field, (list, tuple)) and len(field) == 2:
                                mark_type(field[1])
                        continue
                    walk(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child)

        for key in (
            "funcs", "externs", "globals", "constants", "structs", "enums",
            "type_aliases", "impls",
        ):
            walk(self.program.get(key, []))
        declared_types = {
            item["name"]: item
            for key in ("structs", "enums", "type_aliases")
            for item in self.program.get(key, [])
            if not item.get("_imported_module")
        }
        for name, declaration in declared_types.items():
            if name.startswith("__protea_inline_"):
                continue
            marked = "unused" in (declaration.get("attributes") or [])
            if name in names:
                if marked:
                    emit_warning(
                        f"type {name}: @unused is unnecessary; the type is used",
                        path=declaration.get("path"),
                        code="W0101",
                    )
                continue
            if marked or self.allow_unused:
                continue
            raise ProteaError(
                f"type {name}: is never used; mark it @unused to keep an unused type",
                path=declaration.get("path"),
            )

        referenced: set[str] = set()
        for fn in self.program["funcs"]:
            walk(fn.get("body", []))
        for key in ("globals", "constants"):
            walk(self.program.get(key, []))
        for key, kind in (("globals", "variable"), ("constants", "constant")):
            for declaration in self.program.get(key, []):
                if declaration.get("_imported_module"):
                    continue
                # A root constant that module expansion substituted into a body
                # is gone from the AST but was used by definition.
                if declaration.get("_referenced"):
                    continue
                name = declaration["name"]
                marked = "unused" in (declaration.get("attributes") or [])
                if name in referenced:
                    if marked:
                        emit_warning(
                            f"{kind} {name}: @unused is unnecessary; it is used",
                            path=declaration.get("path"),
                            code="W0101",
                        )
                    continue
                if marked or self.allow_unused:
                    continue
                raise ProteaError(
                    f"{kind} {name}: is never used; mark it @unused to keep an unused {kind}",
                    path=declaration.get("path"),
                )

    def _check_unused_imports(self) -> None:
        """Raise for an import whose symbols were never resolved.

        Module expansion records the candidates; doing the failure here lets
        more specific errors in the importing function win, while still making
        an unused import a hard error unless it is marked `@unused`.
        """
        unused = self.program.get("_unused_imports", [])
        if not unused or self.allow_unused:
            return
        record = unused[0]
        raise ProteaError(
            f"unused import {record['path']!r}: {record['label']} is never used; "
            "mark it @unused to keep an unused import",
            path=record.get("file"),
            line=record.get("line"),
            col=record.get("col"),
        )

    def _check_unused_functions(self) -> None:
        """Require `@unused` on a user function that nothing references.

        Public functions, methods, trait implementations, test functions,
        trusted standard-library sources, and imported (mangled) module
        functions are part of an external surface, so they are not checked.
        A function only counts as used when a call or function reference names
        it; recursive self-reference alone still looks unused, as in Rust.
        """
        referenced: set[str] = set()

        def walk(value: Any, owner: str) -> None:
            if isinstance(value, dict):
                if value.get("kind") in ("call", "fn_ref"):
                    target = value.get("name")
                    if isinstance(target, str) and target != owner:
                        referenced.add(target)
                for child in value.values():
                    walk(child, owner)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child, owner)

        for fn in self.program["funcs"]:
            walk(fn.get("body", []), fn["name"])
        for fn in self.program["funcs"]:
            name = fn["name"]
            attributes = fn.get("attributes") or []
            if (
                name == "main"
                or name in self.native_call_specs
                or fn.get("method_owner")
                or fn.get("trait_name")
                or fn.get("_trusted_uninit")
                or fn.get("declaration_only")
                or "__" in name
                or "test" in attributes
            ):
                continue
            if name in referenced:
                if "unused" in attributes:
                    emit_warning(
                        f"function {name}: @unused is unnecessary; the function "
                        "is used",
                        path=fn.get("path"),
                        line=fn.get("line"),
                        col=fn.get("col"),
                        code="W0101",
                    )
                continue
            if "unused" in attributes or self.allow_unused:
                continue
            raise ProteaError(
                f"function {name}: is never used; mark it @unused to keep an "
                "unused function",
                path=fn.get("path"),
                line=fn.get("line"),
                col=fn.get("col"),
            )

    def _validate_thread_entry_points(self) -> None:
        """Validate `@thread_entry` as a zero-cost spawn-compatible entry point.

        The annotation is entirely compile-time: code generation is identical
        to an ordinary function. Requiring the spawn signature here catches
        declarations that could never be passed to `thread::spawn` or
        `thread::spawn_ptr`, without adding any runtime or assembly overhead.
        """
        candidates = [
            *self.functions.values(),
            *self.generic_funcs.values(),
            *self.generic_methods.values(),
        ]
        for fn in candidates:
            if "thread_entry" not in (fn.get("attributes") or []):
                continue
            name = fn.get("source_name", fn["name"])
            if fn.get("method_owner"):
                raise ProteaError(
                    f"@thread_entry function {name}: thread entry points must be free functions"
                )
            params = fn.get("params") or []
            if len(params) != 1:
                raise ProteaError(
                    f"@thread_entry function {name}: must take exactly one i64 or *u8 parameter"
                )
            param_type = params[0][1]
            if isinstance(param_type, str):
                is_u8_pointer = param_type == "*u8"
            else:
                is_u8_pointer = (
                    is_raw_pointer_type(param_type)
                    and getattr(param_type, "element", None) == "u8"
                )
            if param_type != "i64" and not is_u8_pointer:
                raise ProteaError(
                    f"@thread_entry function {name}: parameter must be i64 or *u8"
                )
            if fn.get("ret") != "void":
                raise ProteaError(
                    f"@thread_entry function {name}: must not ret a value; declare `-> void` or omit the ret type"
                )
        for fn in self.externs.values():
            if "thread_entry" in (fn.get("attributes") or []):
                raise ProteaError("@thread_entry is only valid on defined functions")

    def _infer_returns(self) -> None:
        # The process entry point is deliberately not an integer-returning
        # function. A plain `fn main()` has no result; error reporting is the
        # explicit `fn main() -> error` form.
        if self.functions["main"]["ret"] == "infer":
            self.functions["main"]["ret"] = "void"
        pending = [fn for fn in self.program["funcs"] if fn["ret"] == "infer"]
        for fn in pending:
            fn["ret"] = "i64"  # provisional type for recursive call graphs
        for _ in range(max(1, len(pending) + 1)):
            changed = False
            for fn in pending:
                tail = fn["body"][-1] if fn["body"] else None
                candidate: Any = None
                if tail and tail["kind"] == "tail":
                    if tail.get("values") is not None:
                        raise ProteaError(
                            f"function {fn['name']}: functions with multiple ret values must declare an explicit `(T, U)` ret signature"
                        )
                    candidate = _rough_expr_type(
                        tail["value"], self.functions, self.externs
                    )
                else:
                    returns = _find_returns(fn["body"])
                    if any(item.get("values") is not None for item in returns):
                        raise ProteaError(
                            f"function {fn['name']}: functions with multiple ret values must declare an explicit `(T, U)` ret signature"
                        )
                    value_types = [
                        _rough_expr_type(item["value"], self.functions, self.externs)
                        for item in returns
                        if item["value"] is not None
                    ]
                    if value_types:
                        candidate = value_types[0]
                        if any(typ != candidate for typ in value_types):
                            raise ProteaError(
                                f"function {fn['name']}: ret statements have inconsistent types"
                            )
                    elif not value_types:
                        candidate = "void"
                if candidate is not None and fn["ret"] != candidate:
                    fn["ret"] = candidate
                    changed = True
            if not changed:
                break

    def signature(self, name: str) -> dict[str, Any] | None:
        return self.functions.get(name) or self.externs.get(name)


class FunctionSemantics:
    def __init__(self, owner: SemanticAnalyzer, fn: dict[str, Any]):
        self.owner = owner
        self.fn = fn
        self.name = fn["name"]
        self.symbols: dict[str, dict[str, Any]] = {
            name: {
                "type": owner._resolve_type(item["type"]),
                "mutable": item.get("mutable", True),
                "reassignable": item.get("mutable", True),
                "param": False,
                "external_global": True,
            }
            for name, item in owner.asm_globals.items()
        }
        self._collect_symbols(fn["body"])
        for name, typ in fn["params"]:
            if name in self.symbols:
                raise ProteaError(
                    f"function {self.name}: duplicate parameter/local {name}"
                )
            self.symbols[name] = {"type": typ, "mutable": False, "reassignable": False, "param": True}
        self.match_binding_types: dict[str, Any] = {}
        self.active_loop_headers: set[str] = set()
        self.loop_depth = 0
        self.loop_labels: list[str | None] = []
        self._unsafe_depth = 0
        self._f16_allowed = "experimental_f16" in (fn.get("attributes") or [])
        self._destructure_counter = 0

    def _collect_symbols(self, statements: list[dict[str, Any]]) -> None:
        def walk(items: list[dict[str, Any]]) -> None:
            for st in items:
                if st["kind"] == "var_pattern":
                    if st["pattern_kind"] == "struct":
                        bindings = [binding for _field, binding in st["fields"]]
                    else:
                        bindings = [item for item in st["items"] if item != ".."]
                    for name in bindings:
                        if name == "_":
                            continue
                        if name in self.symbols:
                            raise ProteaError(
                                f"function {self.name}: duplicate variable {name}; shadowing is not supported"
                            )
                        self.symbols[name] = {
                            "type": "infer",
                            "mutable": st.get("mutable", True),
                            "reassignable": st.get("mutable", True),
                            "param": False,
                        }
                    if st["init"].get("kind") != "var":
                        while True:
                            temp = f"__destructure_{self._destructure_counter}"
                            self._destructure_counter += 1
                            if temp not in self.symbols:
                                break
                        self.symbols[temp] = {
                            "type": "infer",
                            "mutable": False,
                            "reassignable": False,
                            "param": False,
                        }
                        st["_temp"] = temp
                elif st["kind"] == "var_multi":
                    for name in st["names"]:
                        if name == "_":
                            continue
                        if name in self.symbols:
                            raise ProteaError(
                                f"function {self.name}: duplicate variable {name}; shadowing is not supported"
                            )
                        self.symbols[name] = {
                            "type": "infer",
                            "mutable": st.get("mutable", True),
                            "reassignable": st.get("mutable", True),
                            "param": False,
                        }
                elif st["kind"] == "var":
                    name = st["name"]
                    if name in self.symbols:
                        raise ProteaError(
                            f"function {self.name}: duplicate variable {name}; shadowing is not supported"
                        )
                    self.symbols[name] = {
                        "type": st["type"],
                        "mutable": st.get("mutable", True),
                        "reassignable": st.get("mutable", True),
                        "param": False,
                        "loop_header": st.get("loop_header", False),
                    }
                elif st["kind"] == "if":
                    walk(st["yes"])
                    walk(st["no"])
                elif st["kind"] == "while":
                    walk(st["body"])
                elif st["kind"] == "for":
                    resolved_init: list[dict[str, Any]] = []
                    for item in st.get("init", []):
                        if item["kind"] == "for_init_candidate":
                            name = item["name"]
                            if name in self.symbols:
                                item = {
                                    "kind": "assign",
                                    "target": {"kind": "var", "name": name},
                                    "value": item["init"],
                                    "op": "=",
                                }
                            else:
                                item = {
                                    "kind": "var",
                                    "name": name,
                                    "type": "infer",
                                    "init": item["init"],
                                    "mutable": True,
                                    "loop_header": True,
                                }
                        resolved_init.append(item)
                        if item["kind"] == "var":
                            item["loop_header"] = True
                            walk([item])
                    st["init"] = resolved_init
                    walk(st["body"])
                elif st["kind"] == "for_in":
                    name = st["name"]
                    if not st.get("discard"):
                        if name in self.symbols:
                            raise ProteaError(
                                f"function {self.name}: duplicate variable {name}; shadowing is not supported"
                            )
                        self.symbols[name] = {
                            "type": "infer",
                            "mutable": False,
                            "param": False,
                            "loop_item": True,
                        }
                    if st.get("user_index"):
                        index_name = st["index_name"]
                        if index_name in self.symbols:
                            raise ProteaError(
                                f"function {self.name}: duplicate variable {index_name}; shadowing is not supported"
                            )
                        self.symbols[index_name] = {
                            "type": "i64",
                            "mutable": False,
                            "reassignable": False,
                            "param": False,
                            "loop_item": True,
                        }
                    walk(st["body"])
                elif st["kind"] == "block":
                    walk(st["body"])

        walk(statements)

        # Statements nested inside an expression (currently match block arms)
        # declare locals too; collect them so type checking can resolve them.
        def scan_expressions(value: Any) -> None:
            if isinstance(value, dict):
                if value.get("kind") == "match":
                    for arm in value.get("arms", []):
                        if arm.get("block") is not None:
                            walk(arm["block"])
                for child in value.values():
                    scan_expressions(child)
            elif isinstance(value, list):
                for child in value:
                    scan_expressions(child)

        scan_expressions(statements)

    def _lower_destructuring(
        self, statements: list[dict[str, Any]], unsafe_depth: int = 0
    ) -> None:
        """Rewrite `let (a, b) = f();` into declarations plus the existing
        multi-assignment form, so every later pass keeps one statement shape
        for two-result initialization."""
        previous_unsafe_depth = self._unsafe_depth
        self._unsafe_depth = unsafe_depth
        lowered: list[dict[str, Any]] = []
        try:
            for st in statements:
                if (
                    st["kind"] == "var"
                    and st.get("type") in ("infer", None)
                    and st.get("init") is not None
                    and (
                        st["init"].get("kind") == "tuple_lit"
                        or (
                            st["init"].get("kind") == "var"
                            and self.symbols.get(st["init"].get("name"), {}).get("type")
                            is not None
                            and isinstance(
                                self.symbols[st["init"]["name"]]["type"], TupleType
                            )
                        )
                    )
                ):
                    inferred_tuple = self.expr_type(st["init"])
                    if isinstance(inferred_tuple, TupleType):
                        st["type"] = inferred_tuple
                        self.symbols[st["name"]]["type"] = inferred_tuple
                if st["kind"] == "var_pattern":
                    if st["init"].get("kind") == "var":
                        base = deepcopy(st["init"])
                    else:
                        temp_name = st["_temp"]
                        temp_location = {
                            key: st[key]
                            for key in ("_line", "_col", "_path")
                            if key in st
                        }
                        lowered.append(
                            {
                                "kind": "var",
                                "name": temp_name,
                                "type": "infer",
                                "init": st["init"],
                                "mutable": False,
                                **temp_location,
                            }
                        )
                        base = {"kind": "var", "name": temp_name}
                    location = {
                        key: st[key]
                        for key in ("_line", "_col", "_path")
                        if key in st
                    }
                    metadata_attached = False
                    if st["pattern_kind"] == "struct":
                        bound_fields = [field for field, _binding in st["fields"]]
                        for field, binding in st["fields"]:
                            if binding == "_":
                                continue
                            var_statement: dict[str, Any] = {
                                "kind": "var",
                                "name": binding,
                                "type": "infer",
                                "init": {
                                    "kind": "member",
                                    "base": deepcopy(base),
                                    "name": field,
                                },
                                "mutable": st.get("mutable", True),
                                **location,
                            }
                            if not metadata_attached:
                                var_statement["_destructure_type"] = st["type_name"]
                                var_statement["_destructure_base"] = deepcopy(base)
                                var_statement["_destructure_fields"] = bound_fields
                                var_statement["_destructure_rest"] = st["has_rest"]
                                metadata_attached = True
                            lowered.append(var_statement)
                    else:
                        items = st["items"]
                        rest_index = st["rest_index"]
                        bindings_count = len([item for item in items if item != ".."])
                        for index, binding in enumerate(items):
                            if binding in ("..", "_"):
                                continue
                            if rest_index >= 0 and index > rest_index:
                                offset = len(items) - index
                                index_expr: dict[str, Any] = {
                                    "kind": "binary",
                                    "op": "-",
                                    "left": {
                                        "kind": "call",
                                        "name": "len",
                                        "args": [deepcopy(base)],
                                    },
                                    "right": {"kind": "int", "value": offset},
                                }
                            else:
                                index_expr = {"kind": "int", "value": index}
                            var_statement = {
                                "kind": "var",
                                "name": binding,
                                "type": "infer",
                                "init": {
                                    "kind": "index",
                                    "base": deepcopy(base),
                                    "index": index_expr,
                                },
                                "mutable": st.get("mutable", True),
                                **location,
                            }
                            if not metadata_attached:
                                var_statement["_destructure_array"] = True
                                var_statement["_destructure_base"] = deepcopy(base)
                                var_statement["_destructure_bindings"] = bindings_count
                                var_statement["_destructure_rest"] = rest_index >= 0
                                metadata_attached = True
                            lowered.append(var_statement)
                    continue
                if st["kind"] == "var_multi":
                    value_type = self.expr_type(st["init"])
                    pattern = st.get("pattern") or st["names"]
                    names = st["names"]
                    if isinstance(value_type, TupleType):
                        if ".." in pattern:
                            rest_index = pattern.index("..")
                            prefix = pattern[:rest_index]
                            suffix = pattern[rest_index + 1:]
                            if len(prefix) + len(suffix) > len(value_type.fields):
                                raise ProteaError(
                                    f"function {self.name}: tuple pattern binds {len(prefix) + len(suffix)} values but the tuple has {len(value_type.fields)}"
                                )
                            skipped = len(value_type.fields) - len(prefix) - len(suffix)
                            names = prefix + ["_"] * skipped + suffix
                        if len(names) != len(value_type.fields):
                            raise ProteaError(
                                f"function {self.name}: tuple pattern has {len(names)} names but the tuple has {len(value_type.fields)} values"
                            )
                        declared = st.get("types")
                        if declared is not None and len(declared) != len(names):
                            raise ProteaError(
                                f"function {self.name}: declaration annotates {len(declared)} type(s) for {len(names)} names"
                            )
                        location = {
                            key: st[key]
                            for key in ("_line", "_col", "_path")
                            if key in st
                        }
                        if st["init"].get("kind") == "var":
                            base = deepcopy(st["init"])
                        else:
                            while True:
                                temp_name = f"__destructure_{self._destructure_counter}"
                                self._destructure_counter += 1
                                if temp_name not in self.symbols:
                                    break
                            self.symbols[temp_name] = {
                                "type": "infer",
                                "mutable": False,
                                "reassignable": False,
                                "param": False,
                            }
                            lowered.append(
                                {
                                    "kind": "var",
                                    "name": temp_name,
                                    "type": "infer",
                                    "init": st["init"],
                                    "mutable": False,
                                    **location,
                                }
                            )
                            base = {"kind": "var", "name": temp_name}
                        for index, name in enumerate(names):
                            field_name, field_type, _offset = value_type.fields[index]
                            if declared is not None:
                                wanted = self.owner._resolve_type(declared[index])
                                if type_name(wanted) != type_name(field_type):
                                    raise ProteaError(
                                        f"function {self.name}: {name!r} is declared {type_name(wanted)} "
                                        f"but the tuple element is {type_name(field_type)}"
                                    )
                                field_type = wanted
                            if name == "_":
                                continue
                            self.symbols[name]["type"] = field_type
                            lowered.append(
                                {
                                    "kind": "var",
                                    "name": name,
                                    "type": field_type,
                                    "init": {
                                        "kind": "member",
                                        "base": deepcopy(base),
                                        "name": field_name,
                                    },
                                    "mutable": st.get("mutable", True),
                                    "_destructured": True,
                                    **location,
                                }
                            )
                        continue
                    if not isinstance(value_type, MultiReturnType):
                        raise ProteaError(
                            f"function {self.name}: destructuring declaration requires a function returning multiple values or tuple"
                        )
                    if ".." in pattern:
                        rest_index = pattern.index("..")
                        prefix = pattern[:rest_index]
                        suffix = pattern[rest_index + 1:]
                        if len(prefix) + len(suffix) > len(value_type.items):
                            raise ProteaError(
                                f"function {self.name}: destructuring pattern binds {len(prefix) + len(suffix)} values but the call returns {len(value_type.items)}"
                            )
                        skipped = len(value_type.items) - len(prefix) - len(suffix)
                        names = prefix + ["_"] * skipped + suffix
                    if len(value_type.items) != len(names):
                        raise ProteaError(
                            f"function {self.name}: destructuring declaration has {len(names)} names but the call returns {len(value_type.items)} values"
                        )
                    declared = st.get("types")
                    if declared is not None and len(declared) != len(names):
                        raise ProteaError(
                            f"function {self.name}: declaration annotates {len(declared)} type(s) for {len(names)} names"
                        )
                    for index, (name, typ) in enumerate(
                        zip(names, value_type.items, strict=False)
                    ):
                        if declared is not None:
                            wanted = self.owner._resolve_type(declared[index])
                            if type_name(wanted) != type_name(typ):
                                raise ProteaError(
                                    f"function {self.name}: {name!r} is declared {type_name(wanted)} "
                                    f"but the call returns {type_name(typ)} for it"
                                )
                            typ = wanted
                        if (
                            isinstance(
                                typ,
                                (ArrayType, DynamicArrayType, StructType, RangeType, SliceType),
                            )
                            or is_str_type(typ)
                            or is_ref_type(typ)
                        ):
                            raise ProteaError(
                                f"function {self.name}: destructuring supports scalar, raw-pointer, and error results, got {type_name(typ)}"
                            )
                        if name == "_":
                            continue
                        self.symbols[name]["type"] = typ
                        lowered.append(
                            {
                                "kind": "var",
                                "name": name,
                                "type": typ,
                                "init": None,
                                "mutable": st.get("mutable", True),
                                "_destructured": True,
                            }
                        )
                    lowered.append(
                        {
                            "kind": "assign_multi",
                            "targets": [
                                {"kind": "var", "name": name} for name in names
                            ],
                            "value": st["init"],
                            "_destructure_init": True,
                        }
                    )
                    continue
                if st["kind"] == "if":
                    self._lower_destructuring(st["yes"], unsafe_depth)
                    self._lower_destructuring(st["no"], unsafe_depth)
                elif st["kind"] == "while":
                    self._lower_destructuring(st["body"], unsafe_depth)
                elif st["kind"] == "for":
                    self._lower_destructuring(st.get("init", []), unsafe_depth)
                    self._lower_destructuring(st.get("post", []), unsafe_depth)
                    self._lower_destructuring(st["body"], unsafe_depth)
                elif st["kind"] == "for_in":
                    self._lower_destructuring(st["body"], unsafe_depth)
                elif st["kind"] == "block":
                    self._lower_destructuring(
                        st["body"], unsafe_depth + (1 if st.get("unsafe") else 0)
                    )
                lowered.append(st)
        finally:
            self._unsafe_depth = previous_unsafe_depth
        statements[:] = lowered

    def _validate_defers(self) -> None:
        """Check the restricted, zero-overhead defer form.

        Defers are function-scoped and lowered inline at the single return
        label. A defer nested in a loop or branch could therefore run on a
        path that never executed it, so only the function's top-level statement
        list may contain one. Control flow inside a deferred body would run
        after the return value was decided and is rejected.
        """

        def reject_control(value: Any) -> None:
            if isinstance(value, dict):
                if value.get("defer"):
                    raise ProteaError(
                        f"function {self.name}: nested defer is not supported"
                    )
                if value.get("kind") in ("ret", "break", "skip", "tail"):
                    raise ProteaError(
                        f"function {self.name}: a deferred block cannot contain ret, break, skip, or a tail value"
                    )
                for child in value.values():
                    reject_control(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    reject_control(child)

        def reject_nested_defer(value: Any) -> None:
            if isinstance(value, dict):
                if value.get("defer"):
                    raise ProteaError(
                        f"function {self.name}: defer must appear directly in the function body"
                    )
                for child in value.values():
                    reject_nested_defer(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    reject_nested_defer(child)

        for statement in self.fn["body"]:
            if statement.get("defer"):
                for inner in statement.get("body", []):
                    reject_control(inner)
            else:
                reject_nested_defer(statement)

    def run(self) -> None:
        self._validate_defers()
        self._lower_destructuring(self.fn["body"])
        # Resolve and annotate every expression before data-flow checks.
        for st in self.fn["body"]:
            self._check_stmt_types(st)
        initial = {name for name, info in self.symbols.items() if info["param"]}
        # Arrays without initializers preserve Protea's zero-initialized-array rule.
        for name, info in self.symbols.items():
            if isinstance(info["type"], ArrayType) and not info["param"]:
                decl = self._find_decl(name)
                if decl is not None and decl["init"] is None:
                    initial.add(name)
        self._check_unused_bindings()
        self._check_unreachable()
        self._definite_init_block(self.fn["body"], initial)
        self._ownership_check()
        self._resource_scope_check()
        self._borrow_check()
        self._check_non_optional_error_return()
        self._check_return_coverage()

    def _check_return_coverage(self) -> None:
        """Reject a non-void function that can fall off the end of its body.

        The backend used to answer a fallthrough with zero, which silently
        turned a missing return into a null `&str`, array, or struct pointer.
        Every path of a value-returning function must end in `ret` or a tail
        expression.
        """
        ret = self.fn["ret"]
        if isinstance(ret, str) and ret in ("void", "infer"):
            return
        # A nullable result represents absence as null, so reaching the end is
        # a valid `null` return (the long-standing `error?` convention).
        if isinstance(ret, NullableType):
            return
        if isinstance(ret, MultiReturnType):
            if not ret.items or all(isinstance(item, NullableType) for item in ret.items):
                return
        if _statements_terminate(self.fn["body"]):
            return
        raise ProteaError(
            f"function {self.name}: control can reach the end without returning "
            f"a `{type_name(ret)}` value",
            hint="end the function with a tail expression (no `;`) or a `ret` on every path",
        )

    def _check_non_optional_error_return(self) -> None:
        """A plain `error` return must reach a value on every path.

        Falling off the end of a function returns zero, which is `null`. That is
        fine for an `error?` result but would silently manufacture a null value
        where the signature promises a real error.
        """
        ret = self.fn["ret"]
        if isinstance(ret, MultiReturnType):
            declares_error = bool(ret.items) and ret.items[-1] == "error"
        else:
            declares_error = ret == "error"
        if not declares_error or _statements_terminate(self.fn["body"]):
            return
        raise ProteaError(
            f"function {self.name}: a `{type_name(ret)}` return needs an error value on "
            "every path; declare `error?` to allow returning `null`",
            hint="or end the function with `ret error(\"...\");`",
        )

    def _check_unused_bindings(self) -> None:
        """Require `@unused` on a local declaration that is never referenced.

        A later read or write counts as a use, so `var x: i64; x = f();` is
        fine. Destructured declarations and names starting with `_` are exempt
        because they have no place for the attribute and are already an
        explicit discard spelling, respectively.
        """
        declared: list[tuple[str, dict[str, Any]]] = []

        def collect(items: list[dict[str, Any]]) -> None:
            for st in items:
                kind = st["kind"]
                if kind == "var":
                    # A C-style for-init is rewritten to a var statement, and a
                    # for-in binding has no attribute position; both are exempt
                    # from the attribute requirement (the loop header itself is
                    # already an explicit binding site).
                    if not st.get("_destructured") and not st.get("loop_header"):
                        declared.append((st["name"], st))
                    collect_expr(st.get("init"))
                elif kind == "for_in":
                    # `for name in ...` has no place for a declaration
                    # attribute; use `for _ in ...` when the value is unused.
                    collect(st["body"])
                elif kind == "if":
                    collect(st["yes"])
                    collect(st["no"])
                elif kind == "while":
                    collect(st["body"])
                elif kind == "for":
                    collect(st.get("init", []))
                    collect(st.get("post", []))
                    collect(st["body"])
                elif kind == "block":
                    collect(st["body"])

        def collect_expr(value: Any) -> None:
            if isinstance(value, dict):
                for child in value.values():
                    collect_expr(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    collect_expr(child)

        collect(self.fn["body"])
        if not declared:
            return

        used: set[str] = set()
        declared_names = {name for name, _ in declared}

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                # Only expression references count; a declaration statement also
                # has kind "var" but no resolved `_type` of its own. A later
                # read or plain write both prove the binding is used.
                if value.get("kind") == "var" and "_type" in value:
                    used.add(value["name"])
                # A pipeline step lowers `x |> f` to a call whose callee is
                # stored as a name string, so the binding reference is no
                # longer a `var` node. Count such calls as uses of a local.
                if value.get("kind") == "call":
                    name = value.get("name", "")
                    base = name.split("::")[-1]
                    if base in declared_names:
                        used.add(base)
                for child in value.values():
                    walk(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child)

        walk(self.fn["body"])
        for name, declaration in declared:
            if name.startswith("_"):
                continue
            marked = "unused" in (declaration.get("attributes") or [])
            if name in used:
                if marked:
                    emit_warning(
                        f"function {self.name}: @unused on local variable {name!r} "
                        "is unnecessary; the binding is used",
                        code="W0101",
                    )
                continue
            if marked or self.owner.allow_unused:
                continue
            raise ProteaError(
                f"function {self.name}: local variable {name!r} is never used; "
                "mark its declaration @unused"
            )

    def _check_unreachable(self) -> None:
        """Warn about statements that follow an unconditional jump.

        Only the statement list that contains the jump is inspected: a `ret`
        inside one branch of an `if` does not make the code after the `if`
        unreachable, so nested lists are checked on their own.
        """
        terminal = {"ret", "break", "skip"}

        def walk(items: list[dict[str, Any]]) -> None:
            for index, st in enumerate(items):
                if st.get("kind") in terminal and index + 1 < len(items):
                    following = items[index + 1]
                    emit_warning(
                        f"function {self.name}: statement after `{st['kind']}` "
                        "is unreachable",
                        path=following.get("path"),
                        line=following.get("line"),
                        col=following.get("col"),
                        code="W0301",
                    )
                    break
                if st.get("kind") == "if":
                    walk(st["yes"])
                    walk(st["no"])
                elif st.get("kind") in ("while", "block", "for_in"):
                    walk(st["body"])
                elif st.get("kind") == "for":
                    walk(st.get("init", []))
                    walk(st["body"])
                    walk(st.get("post", []))

        walk(self.fn["body"])

    def _find_decl(self, name: str) -> dict[str, Any] | None:
        def walk(items: list[dict[str, Any]]) -> dict[str, Any] | None:
            for st in items:
                if st["kind"] == "var" and st["name"] == name:
                    return st
                if st["kind"] == "if":
                    found = walk(st["yes"]) or walk(st["no"])
                    if found:
                        return found
                elif st["kind"] in ("while", "block", "for", "for_in"):
                    if st["kind"] == "for":
                        found = walk(st.get("init", []))
                        if found:
                            return found
                    found = walk(st["body"])
                    if found:
                        return found
            return None

        return walk(self.fn["body"])

    def _in_unsafe_context(self) -> bool:
        """Whether unchecked operations are allowed in the current function.

        A function is an unsafe context when it is marked @unsafe, or when it
        comes from the trusted standard-library source tree.
        """
        return (
            bool(self.fn.get("_trusted_uninit"))
            or "unsafe" in (self.fn.get("attributes") or [])
            or self._unsafe_depth > 0
        )

    def _check_experimental_f16(self, typ: Any, where: str) -> None:
        """Reject inferred f16 types in functions that did not opt in.

        The parser gates f16 written in signatures, local types, literals, and
        casts; this catches types inferred from calls such as
        `array::new_f16(2)`.
        """
        if self._f16_allowed:
            return
        if "f16" in type_name(typ):
            raise ProteaError(
                f"function {self.name}: {where} uses f16, which is experimental; "
                "mark the function @experimental_f16 to opt in"
            )

    def _check_unsafe_signature(
        self, signature: dict[str, Any], verb: str = "call to"
    ) -> None:
        if not signature.get("unsafe"):
            return
        if self._in_unsafe_context():
            return
        source_name = signature.get("source_name", signature["name"])
        raise ProteaError(
            f"function {self.name}: {verb} unsafe function "
            f"{source_name!r} requires the caller to be marked @unsafe"
        )

    def _parse_braced_format(
        self, template: str, label: str
    ) -> tuple[list[str], list[int], bool]:
        """Split a `{}`/`{N}` template into literal parts and argument indices."""
        parts: list[str] = []
        arg_indices: list[int] = []
        current: list[str] = []
        index = 0
        implicit_index = 0
        saw_explicit_index = False
        while index < len(template):
            char = template[index]
            if char == "{" and index + 1 < len(template) and template[index + 1] == "{":
                current.append("{")
                index += 2
            elif char == "}" and index + 1 < len(template) and template[index + 1] == "}":
                current.append("}")
                index += 2
            elif char == "{":
                end = template.find("}", index + 1)
                if end < 0:
                    raise ProteaError(
                        f"function {self.name}: {label} supports only {{}} placeholders and positional {{N}} references, plus escaped {{{{ or }}}}"
                    )
                placeholder = template[index + 1:end]
                if placeholder == "":
                    arg_index = implicit_index
                    implicit_index += 1
                elif placeholder.isdigit():
                    arg_index = int(placeholder)
                    saw_explicit_index = True
                else:
                    raise ProteaError(
                        f"function {self.name}: {label} supports only {{}} placeholders and positional {{N}} references, plus escaped {{{{ or }}}}"
                    )
                parts.append("".join(current))
                current = []
                arg_indices.append(arg_index)
                index = end + 1
            elif char == "}":
                raise ProteaError(
                    f"function {self.name}: {label} supports only {{}} placeholders and positional {{N}} references, plus escaped {{{{ or }}}}"
                )
            else:
                current.append(char)
                index += 1
        parts.append("".join(current))
        return parts, arg_indices, saw_explicit_index

    def _expand_braced_printf_args(
        self, node: dict[str, Any], descriptor: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Lower `printf("a={} b={}", x, y)` into display arguments."""
        args = node["args"]
        label = f"{descriptor.get('module', 'display')}::printf"
        if not args or args[0].get("kind") != "string":
            raise ProteaError(
                f"function {self.name}: {label} requires a string literal as its first argument"
            )
        self.expr_type(args[0])
        parts, arg_indices, saw_explicit_index = self._parse_braced_format(
            args[0]["value"], label
        )
        format_args = args[1:]
        if not saw_explicit_index and len(format_args) != len(parts) - 1:
            raise ProteaError(
                f"function {self.name}: {label} has {len(parts) - 1} placeholders but received {len(format_args)} values"
            )
        for arg_index in arg_indices:
            if arg_index >= len(format_args):
                raise ProteaError(
                    f"function {self.name}: {label} references argument {arg_index} but received {len(format_args)} values"
                )
        used_indices = set(arg_indices)
        if len(used_indices) != len(format_args):
            unused = next(
                index for index in range(len(format_args))
                if index not in used_indices
            )
            raise ProteaError(
                f"function {self.name}: {label} argument {unused} is never used"
            )
        expanded: list[dict[str, Any]] = []
        for index, part in enumerate(parts):
            if part:
                expanded.append({"kind": "string", "value": part})
            if index < len(arg_indices):
                expanded.append(format_args[arg_indices[index]])
        return expanded

    _ARRAY_NEW_SCALAR_SUFFIXES = frozenset({
        "i8", "u8", "i16", "u16", "i32", "u32", "i64", "u64",
        "f16", "f32", "f64", "bool", "char", "error",
    })

    def _is_array_new_name(self, name: str) -> bool:
        if name in ("array::new", "std::array::new") or name.endswith("::array::new"):
            return True
        # Mangled module form produced by module resolution.
        return name.endswith("__new") and "array" in name

    def _rewrite_array_new(self, node: dict[str, Any]) -> None:
        """Rewrite `array::new<T>(capacity)` to the concrete constructor.

        The runtime still has one constructor per scalar element type, so the
        generic spelling is lowered to the matching `array::new_<T>` call
        instead of introducing a generic template with a per-type body.
        """
        type_args = node.get("type_args") or []
        if len(type_args) != 1:
            raise ProteaError(
                f"function {self.name}: array::new requires exactly one type "
                f"argument, e.g. array::new<i64>(capacity)"
            )
        elem = self.owner._resolve_type(type_args[0])
        from .typesys import type_name as _type_name
        suffix = _type_name(elem)
        if isinstance(elem, NullableType) and elem.element == "error":
            # The runtime constructor is shared with `error[]`; nullability is
            # carried by the source-level element type.
            suffix = "error"
        if isinstance(elem, StructType):
            raise ProteaError(
                f"function {self.name}: dynamic arrays of named-field types are "
                f"not supported yet; store {suffix} values in a fixed array or "
                f"a struct field instead"
            )
        if suffix not in self._ARRAY_NEW_SCALAR_SUFFIXES:
            raise ProteaError(
                f"function {self.name}: array::new does not support element "
                f"type {suffix}"
            )
        node["name"] = f"{node['name']}_{suffix}"
        node["type_args"] = None

    def _is_map_get_name(self, name: str) -> bool:
        if name in ("map::get", "std::map::get") or name.endswith("::map::get"):
            return True
        # Mangled module form; `hashmap` also contains "map" and is not this.
        return name.endswith("__get") and "map" in name and "hashmap" not in name

    _MAP_GET_SUFFIXES = {
        "i64": "i64",
        "f64": "f64",
        "bool": "bool",
        "String": "str",
    }

    def _rewrite_map_get(self, node: dict[str, Any]) -> None:
        """Lower `map::get<T>(map, key)` to the concrete typed getter.

        The return types differ (`(i64, error?)`, `(f64, error?)`, ...), so a
        plain `get` cannot be overloaded on the result type. The generic
        spelling names `T` explicitly and picks the existing function; like
        `array::new<T>`, no per-type body is generated.
        """
        type_args = node.get("type_args") or []
        if len(type_args) != 1:
            raise ProteaError(
                f"function {self.name}: map::get requires exactly one type "
                f"argument, e.g. map::get<i64>(&map, key)"
            )
        raw = type_args[0]
        suffix = self._MAP_GET_SUFFIXES.get(raw) if isinstance(raw, str) else None
        if suffix is None:
            raise ProteaError(
                f"function {self.name}: map::get supports i64, f64, bool and "
                f"String, not {raw}"
            )
        node["name"] = f"{node['name']}_{suffix}"
        node["type_args"] = None

    def _pool_method_signature(
        self, array_type: DynamicArrayType, method: str
    ) -> dict[str, Any]:
        """Type a method on a named-field pool array.

        Pools are layout-aware and their push/copy sequence is emitted inline
        by code generation, so they have no generic trait implementation in
        std::array. The signatures here are the compile-time contract used to
        rewrite the method call into a marked call node.
        """
        element = array_type.element
        if method == "push":
            return {
                "name": "__protea_pool_push",
                "params": [("self", array_type), ("value", element)],
                "ret": ReferenceType("&mut " + element.name),
            }
        if method == "len":
            return {
                "name": "__protea_pool_len",
                "params": [("self", array_type)],
                "ret": "i64",
            }
        if method == "clear":
            return {
                "name": "__protea_pool_clear",
                "params": [("self", array_type)],
                "ret": "void",
            }
        if method == "as_ptr":
            return {
                "name": "__protea_pool_ptr",
                "params": [("self", array_type)],
                "ret": "*" + element.name,
            }
        if method == "push_uninit":
            return {
                "name": "__protea_pool_uninit",
                "params": [("self", array_type)],
                "ret": ReferenceType("&mut " + element.name),
            }
        if method == "push_uninit_indexed":
            # The index and the slot address come from one header read. The
            # slot is a raw pointer so the unsafe contract stays explicit and
            # destructuring does not need reference-specific rules.
            return {
                "name": "__protea_pool_uninit_indexed",
                "params": [("self", array_type)],
                "ret": MultiReturnType(("i64", "*" + element.name)),
            }
        raise ProteaError(
            f"function {self.name}: no method {method!r} for a pool array of "
            f"{element.name}; supported methods are push, push_uninit, "
            "push_uninit_indexed, len, clear, and as_ptr"
        )

    def _check_member_access(
        self, declaration: dict[str, Any], description: str
    ) -> None:
        """Enforce source-module visibility for a method or field.

        Unannotated members are priv to their defining source module,
        `prot` is visible to the compilation unit, and `pub` is exported.
        A method is also limited by its class block, so exposing it requires
        explicit visibility on both the class and the method. Native manifest
        APIs have no source path and remain public.
        """
        rank = {"priv": 0, "prot": 1, "pub": 2}
        member_visibility = declaration.get("visibility", "pub")
        class_visibility = declaration.get("class_visibility", "pub")
        visibility = min(
            member_visibility, class_visibility, key=lambda value: rank.get(value, 2)
        )
        if visibility in ("pub", "prot"):
            return
        if declaration.get("path") is None or self.fn.get("path") is None:
            return
        if declaration.get("path") == self.fn.get("path"):
            return
        if declaration.get("method_owner") and declaration.get(
            "method_owner"
        ) == self.fn.get("method_owner"):
            return
        if class_visibility == "priv":
            raise ProteaError(
                f"function {self.name}: {description} is priv because its "
                "`class` block is priv; mark the class `pub` or `prot` and "
                "the method `pub` or `prot`"
            )
        raise ProteaError(
            f"function {self.name}: {description} is priv to its module; "
            "mark it `pub` or `prot`"
        )

    def _check_field_access(self, type_name: str, field_name: str) -> None:
        visibility = self.owner.field_visibilities.get(type_name, {}).get(
            field_name, "pub"
        )
        if visibility in ("pub", "prot"):
            return
        type_path = self.owner.type_paths.get(type_name)
        if type_path is None or self.fn.get("path") is None:
            return
        if type_path == self.fn.get("path"):
            return
        if self.fn.get("method_owner") == type_name:
            return
        raise ProteaError(
            f"function {self.name}: field {type_name}.{field_name} is priv "
            "to its module; mark it `pub` or `prot`"
        )

    def expr_type(self, node: dict[str, Any]) -> Any:
        kind = node["kind"]
        if kind == "fn_ref":
            signature = self.owner.signature(node["name"])
            if signature is None:
                raise ProteaError(
                    f"function {self.name}: unknown function reference {node['name']!r}",
                    hint=suggest_name(
                        node["name"],
                        set(self.owner.functions) | set(self.owner.externs),
                    ),
                )
            self._check_unsafe_signature(signature, "reference to")
            typ = FunctionType(
                tuple(param_type for _param_name, param_type in signature["params"]),
                signature["ret"],
                "thread_entry" in (signature.get("attributes") or []),
            )
        elif kind == "struct_lit":
            struct_type = self.owner.struct_types.get(node["name"])
            if struct_type is None:
                resolved_alias = self.owner._resolve_type(node["name"])
                if isinstance(resolved_alias, StructType):
                    struct_type = resolved_alias
            if struct_type is None:
                raise ProteaError(
                    f"function {self.name}: unknown declared type {node['name']!r}",
                    hint=suggest_name(node["name"], self.owner.struct_types),
                )
            supplied: dict[str, dict[str, Any]] = {}
            for field_name, value in node["fields"]:
                if field_name in supplied:
                    raise ProteaError(
                        f"function {self.name}: duplicate initializer for {node['name']}.{field_name}"
                    )
                field_info = struct_type.field(field_name)
                if field_info is None:
                    raise ProteaError(
                        f"function {self.name}: type {node['name']} has no field {field_name!r}",
                        hint=suggest_name(
                            field_name,
                            [field[0] for field in struct_type.fields],
                        ),
                    )
                self._check_field_access(struct_type.name, field_name)
                field_type, _offset = field_info
                self.check_expected(
                    self.expr_type(value),
                    field_type,
                    f"initializer for {node['name']}.{field_name}",
                    value,
                )
                supplied[field_name] = value
            missing = [
                field_name
                for field_name, _field_type, _offset in struct_type.fields
                if field_name not in supplied
            ]
            if missing:
                raise ProteaError(
                    f"function {self.name}: missing fields for type {node['name']}: {', '.join(missing)}",
                    hint="add the missing field(s): " + ", ".join(missing),
                )
            node["_field_values"] = [
                supplied[field_name]
                for field_name, _field_type, _offset in struct_type.fields
            ]
            typ = struct_type
        elif kind == "member":
            base_type = self.expr_type(node["base"])
            if is_ref_type(base_type) or is_raw_pointer_type(base_type):
                base_name = pointee_type(base_type)
                base_type = self.owner.struct_types.get(base_name, base_type)
            if not isinstance(base_type, (StructType, RangeType)):
                raise ProteaError(
                    f"function {self.name}: field access requires a declared type or range, got {type_name(base_type)}"
                )
            field = base_type.field(node["name"])
            if field is None:
                owner_name = (
                    "Range"
                    if isinstance(base_type, RangeType)
                    else f"type {base_type.name}"
                )
                raise ProteaError(
                    f"function {self.name}: {owner_name} has no field {node['name']!r}",
                    hint=suggest_name(
                        node["name"],
                        [field[0] for field in base_type.fields],
                    ),
                )
            if isinstance(base_type, StructType):
                self._check_field_access(base_type.name, node["name"])
            typ, node["_field_offset"] = field
            node["_struct_type"] = base_type
        elif kind == "method_call":
            receiver = node["receiver"]
            receiver_type = self.expr_type(receiver)
            array_receiver_type = receiver_type
            if is_ref_type(array_receiver_type):
                array_receiver_type = self.owner._resolve_type(
                    pointee_type(array_receiver_type), self.fn.get("method_owner")
                )
            if isinstance(array_receiver_type, DynamicArrayType):
                method = node.get("method")
                if array_receiver_type.growth == "grow" and method in (
                    "pop", "remove", "clear",
                ):
                    raise ProteaError(
                        f"function {self.name}: {method} is not allowed on a grow-only dynamic array {type_name(array_receiver_type)}"
                    )
                if array_receiver_type.growth == "shrink" and method in (
                    "push", "insert",
                ):
                    raise ProteaError(
                        f"function {self.name}: {method} is not allowed on a shrink-only dynamic array {type_name(array_receiver_type)}"
                    )
            if is_ref_type(receiver_type):
                receiver_name = pointee_type(receiver_type)
            elif isinstance(receiver_type, StructType):
                receiver_name = receiver_type.name
            else:
                receiver_name = type_name(receiver_type)
            type_args = node.get("type_args") or []
            if type_args:
                template = self.owner.generic_methods.get(
                    (receiver_name, node["method"])
                )
                if template is None:
                    if (receiver_name, node["method"]) in self.owner.method_signatures:
                        raise ProteaError(
                            f"function {self.name}: method {node['method']!r} does not accept type arguments"
                        )
                    raise ProteaError(
                        f"function {self.name}: no generic method {node['method']!r} for {receiver_name}"
                    )
                signature = self.owner._specialize_generic_method(template, type_args)
            else:
                if (receiver_name, node["method"]) in self.owner.generic_methods:
                    raise ProteaError(
                        f"function {self.name}: generic method {node['method']!r} requires explicit type arguments"
                    )
                signature = self.owner.method_signatures.get(
                    (receiver_name, node["method"])
                )
                if (
                    signature is None
                    and isinstance(receiver_type, DynamicArrayType)
                    and isinstance(receiver_type.element, StructType)
                ):
                    signature = self._pool_method_signature(
                        receiver_type, node["method"]
                    )
            # Resolve methods through a bounded Deref chain. Each successful
            # step wraps the receiver in the implementation's deref call,
            # preserving the actual conversion for code generation.
            deref_seen = {receiver_name}
            for _ in range(32):
                if signature is not None:
                    break
                deref_signature = self.owner.method_signatures.get(
                    (receiver_name, "deref")
                )
                deref_impl = next(
                    (
                        implementation
                        for implementation in self.owner.program.get("impls", [])
                        if implementation.get("trait") == "Deref"
                        and type_name(
                            implementation.get("_target_type", implementation.get("target"))
                        ) == receiver_name
                    ),
                    None,
                )
                if deref_impl is None or deref_signature is None:
                    break
                target_name = deref_impl.get("associated_types", {}).get("Target")
                if not target_name:
                    break
                target_name = type_name(self.owner._resolve_type(target_name))
                if target_name in deref_seen:
                    break
                receiver = {
                    "kind": "call",
                    "name": deref_signature["name"],
                    "args": [receiver],
                    "_method": True,
                    "_method_name": "deref",
                    "_deref_coercion": True,
                }
                receiver_type = self.expr_type(receiver)
                receiver_name = (
                    pointee_type(receiver_type)
                    if is_ref_type(receiver_type)
                    else type_name(receiver_type)
                )
                deref_seen.add(target_name)
                # Deref<Target = T> returns &T, so method implementations
                # may be registered against either T or its borrowed form.
                candidate_names = [receiver_name]
                if target_name not in candidate_names:
                    candidate_names.append(target_name)
                borrowed_target = f"&{target_name}"
                if borrowed_target not in candidate_names:
                    candidate_names.append(borrowed_target)
                if receiver_name not in (target_name, borrowed_target):
                    break
                signature = next(
                    (
                        self.owner.method_signatures.get((candidate, node["method"]))
                        for candidate in candidate_names
                        if self.owner.method_signatures.get((candidate, node["method"]))
                        is not None
                    ),
                    None,
                )
            if signature is None:
                methods = {
                    method
                    for owner, method in self.owner.method_signatures
                    if owner
                    in (
                        receiver_name,
                        f"&{receiver_name}",
                        f"&mut {receiver_name}",
                    )
                }
                if not methods:
                    methods = {
                        method for _owner, method in self.owner.method_signatures
                    }
                raise ProteaError(
                    f"function {self.name}: no method {node['method']!r} for {receiver_name}",
                    hint=suggest_name(node["method"], methods),
                )
            self._check_member_access(
                signature,
                f"method {signature.get('method_owner', receiver_name)}.{node['method']}",
            )
            args = list(node["args"])
            if not signature["params"]:
                raise ProteaError(
                    f"method {receiver_name}.{node['method']} must declare a receiver as its first parameter"
                )
            expected_receiver = signature["params"][0][1]
            if isinstance(receiver_type, StructType) and is_ref_type(expected_receiver):
                borrow_op = "&mut" if is_mut_ref_type(expected_receiver) else "&"
                receiver = {"kind": "unary", "op": borrow_op, "value": receiver}
            elif (
                is_ref_type(receiver_type)
                and not is_ref_type(expected_receiver)
                and type_name(self.owner._resolve_type(pointee_type(receiver_type)))
                == type_name(expected_receiver)
            ):
                # Method calls on borrowed values may use an implementation
                # whose receiver is the value type (rather than &Value).
                # Load the referenced handle/value before dispatching. This
                # also enables String methods through &String.
                receiver = {"kind": "unary", "op": "*", "value": receiver}
            method_name = node["method"]
            node.clear()
            node.update(
                {
                    "kind": "call",
                    "name": signature["name"],
                    "args": [receiver, *args],
                    "_method": True,
                    "_method_name": method_name,
                }
            )
            native_method_spec = self.owner.native_call_specs.get(
                signature["name"], {}
            )
            if native_method_spec.get("lowering") == "string_append":
                node["_native_lowering"] = "string_append"
            typ = self.expr_type(node)
        elif kind == "cast":
            target_type = node["target"]
            # `literal as T[N]` is a typed array constructor, not a runtime
            # cast. Apply the target type recursively before inferring a
            # default element type, so mixed numeric literals are coerced
            # directly to their final storage representation.
            if isinstance(target_type, ArrayType) and node["value"].get("kind") == "arraylit":
                value = node["value"]
                self.check_expected(
                    target_type, target_type,
                    "typed array literal construction", value,
                )
                node.clear()
                node.update(value)
                node["_type"] = target_type
                node["_array_literal_constructor"] = True
                typ = target_type
            else:
                source_type = self.expr_type(node["value"])
                if isinstance(target_type, ArrayType) and isinstance(source_type, RangeType):
                    value = node["value"]
                    if not is_integer_type(target_type.element):
                        raise ProteaError(
                            f"function {self.name}: range elements cannot initialize fixed array element type {type_name(target_type.element)}"
                        )

                    # A named Range<T> is a runtime descriptor, not a range AST
                    # literal. Preserve the cast for codegen, which validates
                    # the descriptor length and materializes its elements.
                    if value.get("kind") == "var":
                        if source_type.element != target_type.element:
                            raise ProteaError(
                                f"function {self.name}: runtime range-to-array casts require matching element types, got {type_name(source_type.element)} and {type_name(target_type.element)}"
                            )
                        node["_source_type"] = source_type
                        node["_range_to_array"] = True
                        node["_type"] = target_type
                        typ = target_type
                    elif value.get("kind") == "range":
                        start = _const_int(value["start"])
                        end = _const_int(value["end"])
                        if start is None or end is None:
                            raise ProteaError(
                                f"function {self.name}: range-to-fixed-array casts require constant bounds or a named Range<T> value"
                            )
                        stop = end + (1 if value.get("inclusive") else 0)
                        if stop < start:
                            raise ProteaError(
                                f"function {self.name}: descending ranges cannot initialize fixed arrays"
                            )
                        count = stop - start
                        if count != target_type.count:
                            raise ProteaError(
                                f"function {self.name}: range contains {count} elements but target array {type_name(target_type)} requires {target_type.count}"
                            )
                        items = []
                        for item_value in range(start, stop):
                            item = {"kind": "int", "value": item_value, "_coerce_to": target_type.element}
                            self.check_expected(
                                "i64", target_type.element,
                                "range-to-fixed-array element", item,
                            )
                            self.expr_type(item)
                            items.append(item)
                        node.clear()
                        node.update({"kind": "arraylit", "items": items, "_type": target_type, "_range_cast": True})
                        typ = target_type
                    else:
                        raise ProteaError(
                            f"function {self.name}: range-to-fixed-array cast requires a range literal or named Range<T> value"
                        )
                elif isinstance(source_type, SliceType) and isinstance(target_type, SliceType):
                    if target_type.mutable and not source_type.mutable:
                        raise ProteaError(
                            f"function {self.name}: cannot cast {type_name(source_type)} to {type_name(target_type)}"
                        )
                    if source_type.element != target_type.element or source_type.step != target_type.step:
                        raise ProteaError(
                            f"function {self.name}: `as` cast between slices requires the same element type, "
                            f"got {type_name(source_type)} as {type_name(target_type)}"
                        )
                    node["_source_type"] = source_type
                    typ = target_type
                elif is_raw_pointer_type(source_type) and is_raw_pointer_type(target_type):
                    # Raw-pointer casts only reinterpret the address; creating and
                    # copying pointers is safe, so no `@unsafe` is required.
                    node["_source_type"] = source_type
                    node["_pointer_cast"] = True
                    typ = target_type
                elif is_raw_pointer_type(source_type) and is_integer_type(target_type) and scalar_size(target_type) == 8:
                    # Pointer -> integer (usize): reinterpret the address as i64/u64.
                    node["_source_type"] = source_type
                    node["_pointer_cast"] = True
                    typ = target_type
                elif is_integer_type(source_type) and scalar_size(source_type) == 8 and is_raw_pointer_type(target_type):
                    # Integer -> pointer (usize): reinterpret the integer as an address.
                    node["_source_type"] = source_type
                    node["_pointer_cast"] = True
                    typ = target_type
                elif isinstance(source_type, FunctionType) and is_raw_pointer_type(target_type):
                    # Function reference -> raw pointer (its code address).
                    node["_source_type"] = source_type
                    node["_pointer_cast"] = True
                    typ = target_type
                elif is_raw_pointer_type(source_type) and isinstance(target_type, FunctionType):
                    # Raw pointer -> function pointer (caller guarantees the address).
                    node["_source_type"] = source_type
                    node["_pointer_cast"] = True
                    typ = target_type
                else:
                    scalar_cast_types = {"bool"}
                    if not (
                        (is_numeric(source_type) or source_type in scalar_cast_types)
                        and (is_numeric(target_type) or target_type in scalar_cast_types)
                    ):
                        raise ProteaError(
                            f"function {self.name}: `as` casts require numeric, bool, or raw pointer scalar types, "
                            f"got {type_name(source_type)} as {type_name(target_type)}"
                        )
                    node["_source_type"] = source_type
                    typ = target_type
        elif kind == "try":
            inner = self.expr_type(node["value"])
            if isinstance(inner, MultiReturnType):
                if len(inner.items) != 2:
                    raise ProteaError(
                        f"function {self.name}: `?` requires exactly two values, got {type_name(inner)}"
                    )
                result_type = inner.items[0]
                second = inner.items[1]
                second_is_error = second == "error" or (
                    is_nullable_type(second) and nullable_element(second) == "error"
                )
                second_is_absence = second == "bool"
                if not second_is_error and not second_is_absence:
                    raise ProteaError(
                        f"function {self.name}: `?` requires a (T, error), (T, error?), or (T, bool) result, got {type_name(inner)}"
                    )
                if not (
                    is_numeric(result_type)
                    or result_type in ("bool", "char", "error")
                    or is_raw_pointer_type(result_type)
                    or is_nullable_type(result_type)
                ):
                    raise ProteaError(
                        f"function {self.name}: `?` cannot propagate a {type_name(result_type)} value yet; "
                        "use an explicit two-value assignment"
                    )
                declared = self.fn["ret"]
                if second_is_error:
                    declared_ok = declared == "error" or (
                        isinstance(declared, NullableType) and declared.element == "error"
                    ) or (
                        isinstance(declared, MultiReturnType)
                        and len(declared.items) == 2
                        and (
                            declared.items[1] == "error"
                            or (is_nullable_type(declared.items[1]) and nullable_element(declared.items[1]) == "error")
                        )
                        and can_coerce(result_type, declared.items[0], None)
                    )
                    if not declared_ok:
                        raise ProteaError(
                            f"function {self.name}: `?` on a (T, error) result requires the enclosing function to return `error`, `error?`, or `({type_name(result_type)}, error?)`"
                        )
                    node["_propagates_pair"] = True
                else:
                    # `(T, bool)` is the channel/lookup shape: false means the
                    # value is absent. Propagate that absence, not an error.
                    declared_ok = declared == "bool" or (
                        isinstance(declared, MultiReturnType)
                        and len(declared.items) == 2
                        and declared.items[1] == "bool"
                        and can_coerce(result_type, declared.items[0], None)
                    )
                    if not declared_ok:
                        raise ProteaError(
                            f"function {self.name}: `?` on a (T, bool) result requires the enclosing function to return `bool` or `({type_name(result_type)}, bool)`"
                        )
                    node["_propagates_absence"] = True
                typ = result_type
            elif inner == "error" or (is_nullable_type(inner) and nullable_element(inner) == "error"):
                if not (
                    self.fn["ret"] == "error"
                    or (isinstance(self.fn["ret"], NullableType) and self.fn["ret"].element == "error")
                ):
                    raise ProteaError(
                        f"function {self.name}: `?` requires the enclosing function to return `error` or `error?`"
                    )
                typ = inner
            elif isinstance(inner, NullableType):
                # Rust's `?` on Option<T>: a null value leaves the enclosing
                # function early with null, otherwise the payload is yielded.
                declared = self.fn["ret"]
                if not (
                    isinstance(declared, NullableType)
                    and declared.element == inner.element
                ):
                    raise ProteaError(
                        f"function {self.name}: `?` on a {type_name(inner)} value requires "
                        f"the enclosing function to return {type_name(inner)}"
                    )
                node["_propagates_null"] = True
                typ = inner.element
            else:
                raise ProteaError(
                    f"function {self.name}: `?` requires an `error` or (T, error) expression, got {type_name(inner)}"
                )
        elif kind == "int":
            suffix = node.get("_suffix")
            if suffix in INTEGER_TYPES:
                _check_suffixed_literal(node, suffix, self.name)
            typ = suffix if suffix in INTEGER_TYPES else "i64"
        elif kind == "float":
            suffix = node.get("_suffix")
            if suffix not in FLOAT_TYPES:
                suffix = "f64"
            _check_suffixed_literal(node, suffix, self.name)
            typ = suffix
        elif kind == "range":
            start_type = self.expr_type(node["start"])
            end_type = self.expr_type(node["end"])
            if not is_integer_type(start_type) or not is_integer_type(end_type):
                raise ProteaError(
                    f"function {self.name}: range endpoints must be integer or char values"
                )
            if start_type != end_type:
                if start_type == "i64" and can_coerce(
                    start_type, end_type, node["start"]
                ):
                    node["start"]["_coerce_to"] = end_type
                    start_type = end_type
                elif end_type == "i64" and can_coerce(
                    end_type, start_type, node["end"]
                ):
                    node["end"]["_coerce_to"] = start_type
                    end_type = start_type
                else:
                    raise ProteaError(
                        f"function {self.name}: range endpoints must have the same integer type"
                    )
            contextual_element = node.get("_coerce_element")
            if contextual_element is not None:
                self.check_expected(
                    start_type,
                    contextual_element,
                    "range start endpoint",
                    node["start"],
                )
                self.check_expected(
                    end_type, contextual_element, "range end endpoint", node["end"]
                )
                start_type = contextual_element
            node["_element_type"] = start_type
            typ = RangeType(start_type)
        elif kind == "bool":
            typ = "bool"
        elif kind == "null":
            typ = "null"
        elif kind == "char":
            typ = "char"
        elif kind == "string":
            typ = "&str"
        elif kind == "bytes":
            typ = SliceType("u8", False)
        elif kind == "var":
            if "::" in node["name"]:
                enum_name, variant_name = node["name"].split("::", 1)
                enum_type = self.owner.enum_types.get(enum_name)
                if enum_type is None:
                    resolved_alias = self.owner._resolve_type(enum_name)
                    if isinstance(resolved_alias, EnumType):
                        enum_type = resolved_alias
                if enum_type is not None and variant_name in enum_type.variants:
                    node["_enum_type"] = enum_type
                    node["_enum_value"] = enum_type.variants.index(variant_name)
                    typ = enum_type
                else:
                    candidates = (
                        [f"{enum_name}::{variant}" for variant in enum_type.variants]
                        if enum_type is not None
                        else [
                            f"{name}::{variant}"
                            for name, typ in self.owner.enum_types.items()
                            for variant in typ.variants
                        ]
                    )
                    raise ProteaError(
                        f"function {self.name}: unknown enum variant {node['name']!r}",
                        hint=suggest_name(node["name"], candidates),
                    )
            else:
                info = self.symbols.get(node["name"])
                if info is None:
                    # Generic free function referenced as a value: specialize it
                    # first so its signature becomes available.
                    type_args = node.get("type_args")
                    if type_args and node["name"] in self.owner.generic_funcs:
                        template = self.owner.generic_funcs[node["name"]]
                        specialized = self.owner._specialize_generic_func(
                            template, type_args
                        )
                        node["name"] = specialized["name"]
                        node["type_args"] = None
                    signature = self.owner.signature(node["name"])
                    if signature is None:
                        raise ProteaError(
                            f"function {self.name}: unknown variable {node['name']!r}",
                            hint=suggest_name(node["name"], self.symbols),
                        )
                    self._check_unsafe_signature(signature, "reference to")
                    node["kind"] = "fn_ref"
                    typ = FunctionType(
                        tuple(
                            param_type
                            for _param_name, param_type in signature["params"]
                        ),
                        signature["ret"],
                        thread_entry="thread_entry" in (signature.get("attributes") or []),
                    )
                else:
                    if (
                        info.get("loop_header")
                        and node["name"] not in self.active_loop_headers
                    ):
                        raise ProteaError(
                            f"function {self.name}: loop initializer variable {node['name']!r} is only available inside its for-loop"
                        )
                    typ = info["type"]
                    if info.get("external_global"):
                        node["_external_global"] = True
        elif kind == "tuple_lit":
            if "_type" in node and "_field_values" in node:
                typ = node["_type"]
            else:
                items = node.get("items", [])
                if len(items) < 2:
                    raise ProteaError(
                        f"function {self.name}: a tuple literal needs at least two elements"
                    )
                item_types = tuple(self.expr_type(item) for item in items)
                typ = make_tuple_type(item_types)
                node["_type"] = typ
                node["_field_values"] = items
        elif kind == "arraylit":
            typ = node.get("_type")
            if typ is None:
                items = node.get("items", [])
                repeat = node.get("repeat_count")
                if repeat is not None:
                    count_type = self.expr_type(repeat)
                    count = _const_int(repeat)
                    if (
                        count is None
                        or count < 0
                        or not is_integer_type(count_type)
                    ):
                        raise ProteaError(
                            f"function {self.name}: array repeat count must be a nonnegative compile-time integer"
                        )
                    if len(items) != 1:
                        raise ProteaError(
                            f"function {self.name}: an array repeat literal requires exactly one element"
                        )
                    element_type = self.expr_type(items[0])
                    if isinstance(element_type, ArrayType):
                        raise ProteaError(
                            f"function {self.name}: array repeat literals require scalar elements; write the rows explicitly"
                        )
                    typ = ArrayType(element_type, count)
                    node["_type"] = typ
                    node["_repeat_count"] = count
                elif not items:
                    raise ProteaError(
                        f"function {self.name}: an empty array literal needs an explicit fixed-array type"
                    )
                else:
                    element_types = [self.expr_type(item) for item in items]
                    element_type = element_types[0]
                    if any(item_type != element_type for item_type in element_types[1:]):
                        rendered = ", ".join(type_name(item_type) for item_type in element_types)
                        raise ProteaError(
                            f"function {self.name}: array literal elements must have one type (got {rendered}); "
                            "use `as` with an explicit array type to coerce numeric literals"
                        )
                    typ = ArrayType(element_type, len(items))
                    node["_type"] = typ
        elif kind == "slice_expr":
            base_type = self.expr_type(node["base"])
            if self._is_text_type(base_type):
                # Text slices follow Python: negative bounds count from the
                # end, out-of-range bounds clamp, and the result is a new owned
                # String. The runtime walks UTF-8 code points, not bytes.
                step = 1
                if node.get("step") is not None:
                    step_type = self.expr_type(node["step"])
                    if step_type != "i64":
                        raise ProteaError(
                            f"function {self.name}: slice step must be i64, got {type_name(step_type)}"
                        )
                    constant_step = _const_int(node["step"])
                    if constant_step is None:
                        raise ProteaError(
                            f"function {self.name}: slice step must be a compile-time integer"
                        )
                    step = constant_step
                if step != 1:
                    raise ProteaError(
                        f"function {self.name}: string slices support only a step of 1"
                    )
                for part in ("start", "stop"):
                    if node.get(part) is not None:
                        part_type = self.expr_type(node[part])
                        if part_type != "i64":
                            raise ProteaError(
                                f"function {self.name}: slice {part} must be i64, got {type_name(part_type)}"
                            )
                base = node["base"]
                start_node = node.get("start")
                stop_node = node.get("stop")
                literal = (
                    base["value"] if base.get("kind") == "string" else None
                )
                start_constant = (
                    0 if start_node is None else _const_int(start_node)
                )
                stop_constant = (
                    len(literal)
                    if literal is not None and stop_node is None
                    else (None if stop_node is None else _const_int(stop_node))
                )
                if (
                    literal is not None
                    and start_constant is not None
                    and stop_constant is not None
                ):
                    # `"text"[1:3]` and `""[:]` are compile-time text: no call,
                    # no allocation and no UTF-8 scan at run time.
                    node.clear()
                    node.update(
                        {
                            "kind": "string",
                            "value": literal[start_constant:stop_constant],
                        }
                    )
                else:
                    self._require_string_helper("slice_text")
                    self.check_expected(base_type, "&str", "text slice", base)
                    start = start_node
                    stop = stop_node
                    if start is None:
                        start = {"kind": "int", "value": 0, "_type": "i64"}
                    if stop is None:
                        stop = {
                            "kind": "int",
                            "value": 9223372036854775807,
                            "_type": "i64",
                        }
                    node.clear()
                    node.update(
                        {
                            "kind": "call",
                            "name": "__protea_mod_std__string__slice_text",
                            "args": [base, start, stop],
                        }
                    )
                # A folded literal is `&str`; a runtime slice is an owned
                # String. Keeping String here would make codegen treat the
                # literal's bytes as an array handle and crash.
                typ = (
                    "&str"
                    if node.get("kind") == "string"
                    else DynamicArrayType("i8")
                )
            else:
                base_type = self.expr_type(node["base"])
                if not isinstance(base_type, (ArrayType, DynamicArrayType, SliceType)):
                    raise ProteaError(
                        f"function {self.name}: slicing requires an array or slice, got {type_name(base_type)}"
                    )
                element = base_type.element
                if not isinstance(element, str) or not (
                    is_numeric(element) or element in ("bool", "char", "error", "&str")
                ):
                    raise ProteaError(
                        f"function {self.name}: slice element type {type_name(element)} is not a supported scalar"
                    )
                for part in ("start", "stop"):
                    if node.get(part) is not None:
                        part_type = self.expr_type(node[part])
                        if part_type != "i64":
                            raise ProteaError(
                                f"function {self.name}: slice {part} must be i64, got {type_name(part_type)}"
                            )
                step = 1
                if node.get("step") is not None:
                    step_type = self.expr_type(node["step"])
                    if step_type != "i64":
                        raise ProteaError(
                            f"function {self.name}: slice step must be i64, got {type_name(step_type)}"
                        )
                    constant_step = _const_int(node["step"])
                    if constant_step is None:
                        raise ProteaError(
                            f"function {self.name}: slice step must be a compile-time integer"
                        )
                    step = constant_step
                if step == 0:
                    raise ProteaError(f"function {self.name}: slice step cannot be zero")
                base_step = base_type.step if isinstance(base_type, SliceType) else 1
                node["_slice_step"] = step
                node["_slice_base_step"] = base_step
                typ = SliceType(element, False, base_step * step)
        elif kind == "index":
            base_type = self.expr_type(node["base"])
            idx_type = self.expr_type(node["index"])
            json_call = self._json_index_call(node, base_type, idx_type)
            if json_call is not None:
                # `m["key"]` and `m["items"][0]` return a borrowed raw JSON
                # view: map::at/at_index slice the existing text, so the
                # operation allocates nothing.
                node.clear()
                node.update(json_call)
                typ = "&str"
            elif self._is_text_type(base_type) and not node.get("_byte_index"):
                # Python-style text index: `text[i]` is a `char`, negative
                # indexes count from the end, and out-of-range yields '\0'.
                if idx_type != "i64":
                    raise ProteaError(
                        f"function {self.name}: text index must be i64, got {type_name(idx_type)}"
                    )
                base_node = node["base"]
                index_node = node["index"]
                literal = (
                    base_node["value"]
                    if base_node.get("kind") == "string"
                    else None
                )
                constant_index = _const_int(index_node)
                if literal is not None and constant_index is not None:
                    # A literal subscript is a compile-time char. This also
                    # keeps `"text"[0]` free of a runtime call and of the
                    # `use std::string;` requirement.
                    position = constant_index
                    if position < 0:
                        position += len(literal)
                    code = 0
                    if 0 <= position < len(literal):
                        code = ord(literal[position])
                    node.clear()
                    node.update({"kind": "char", "value": code})
                else:
                    self._require_string_helper("char_at")
                    self.check_expected(
                        base_type, "&str", "text index", base_node
                    )
                    node.clear()
                    node.update(
                        {
                            "kind": "call",
                            "name": "__protea_mod_std__string__char_at",
                            "args": [base_node, index_node],
                        }
                    )
                typ = "char"
            elif isinstance(base_type, (ArrayType, DynamicArrayType)):
                typ = base_type.element
                if isinstance(base_type, DynamicArrayType):
                    node["_dynamic_array"] = True
            elif isinstance(base_type, SliceType):
                typ = base_type.element
                node["_slice_index"] = True
            elif is_raw_pointer_type(base_type):
                if not self._in_unsafe_context():
                    raise ProteaError(
                        f"function {self.name}: raw-pointer indexing is unsafe; "
                        "mark the function @unsafe"
                    )
                # Raw pointers keep their pointee as a spelling; resolve it so
                # indexing a *NamedField pointer yields the declared type and
                # supports field access.
                typ = self.owner._resolve_type(pointee_type(base_type))
            else:
                raise ProteaError(
                    f"function {self.name}: indexing requires an array or raw pointer, got {type_name(base_type)}"
                )
            if json_call is not None:
                pass
            elif idx_type != "i64":
                raise ProteaError(
                    f"function {self.name}: array index must be i64, got {type_name(idx_type)}"
                )
            if json_call is None and isinstance(base_type, ArrayType):
                constant_index = _const_int(node["index"])
                if (
                    constant_index is not None
                    and not -base_type.count <= constant_index < base_type.count
                ):
                    raise ProteaError(
                        f"function {self.name}: constant array index {constant_index} is outside -{base_type.count}..{base_type.count - 1}"
                    )
        elif kind == "unary":
            op = node["op"]
            if op in ("&", "&mut", "&raw"):
                place = node["value"]
                if isinstance(place, dict) and place.get("kind") == "index":
                    # A borrow needs an address, so keep text indexing on the
                    # underlying i8 element: `&raw s[0]` stays a `*i8` pointer
                    # into the buffer instead of lowering to `char_at`.
                    place["_byte_index"] = True
            inner = self.expr_type(node["value"])
            if op in ("&", "&mut", "&raw"):
                place = node["value"]
                # Borrowing a named-field call result is allowed: codegen
                # materializes the aggregate into a hidden frame slot, so the
                # reference is valid for the enclosing expression. This is
                # what lets `/pattern/` be passed directly to a `&Regex`
                # parameter instead of requiring a named local.
                aggregate_call_place = (
                    op == "&"
                    and place.get("kind") == "call"
                    and isinstance(inner, StructType)
                )
                array_literal_slice = (
                    op == "&"
                    and place.get("kind") == "arraylit"
                    and isinstance(inner, ArrayType)
                )
                if not self.is_lvalue(place) and not aggregate_call_place and not array_literal_slice:
                    raise ProteaError(
                        f"function {self.name}: {op} requires an assignable variable or array element"
                    )
                # A raw pointer dereference/index is not a trustworthy source
                # for a safe reference: non-null does not imply live, aligned,
                # in-bounds, or uniquely borrowed. Keep that operation raw.
                raw_pointer_place = (
                    place.get("kind") == "unary"
                    and place.get("op") == "*"
                    and is_raw_pointer_type(self.expr_type(place["value"]))
                ) or (
                    place.get("kind") == "index"
                    and is_raw_pointer_type(self.expr_type(place["base"]))
                )
                if op in ("&", "&mut") and raw_pointer_place:
                    raise ProteaError(
                        f"function {self.name}: cannot create a safe reference from a raw-pointer dereference; "
                        "keep it as a raw pointer"
                    )
                if isinstance(inner, ArrayType):
                    if op == "&raw":
                        raise ProteaError(
                            f"function {self.name}: use a slice view for a fixed-size array"
                        )
                    element = inner.element
                    if not isinstance(element, str) or not (
                        is_numeric(element) or element in ("bool", "char", "error", "&str")
                    ):
                        raise ProteaError(
                            f"function {self.name}: slice element type {type_name(element)} is not a supported scalar"
                        )
                    node["_slice_fixed"] = True
                    node["_slice_count"] = inner.count
                    typ = SliceType(element, op == "&mut")
                elif inner == "void" or inner == "&str":
                    raise ProteaError(
                        f"function {self.name}: cannot take a reference to {type_name(inner)}"
                    )
                elif op == "&":
                    typ = "&" + type_name(inner)
                elif op == "&mut":
                    typ = "&mut " + type_name(inner)
                else:
                    typ = "*" + type_name(inner)
            elif op == "*":
                if not is_address_type(inner):
                    raise ProteaError(
                        f"function {self.name}: cannot dereference non-pointer type {type_name(inner)}"
                    )
                if is_raw_pointer_type(inner) and not self._in_unsafe_context():
                    raise ProteaError(
                        f"function {self.name}: raw-pointer dereference is unsafe; "
                        "mark the function @unsafe"
                    )
                typ = self.owner._resolve_type(
                    pointee_type(inner), self.fn.get("method_owner")
                )
            elif op == "!":
                if inner != "bool":
                    raise ProteaError(
                        f"function {self.name}: logical ! requires bool, got {type_name(inner)}"
                    )
                typ = "bool"
            elif op == "~":
                if not is_integer_type(inner):
                    raise ProteaError(
                        f"function {self.name}: bitwise ~ requires an integer, got {type_name(inner)}"
                    )
                typ = inner
            elif op == "+":
                if not is_numeric(inner):
                    raise ProteaError(
                        f"function {self.name}: unary + requires a numeric value, got {type_name(inner)}"
                    )
                typ = inner
            else:
                if not is_numeric(inner):
                    raise ProteaError(
                        f"function {self.name}: unary - requires a numeric value, got {type_name(inner)}"
                    )
                if _is_unsigned_type := (inner.startswith("u") or inner == "char"):
                    raise ProteaError(
                        f"function {self.name}: unary - is not defined for unsigned type {type_name(inner)}"
                    )
                typ = inner
        elif kind == "call":
            indirect_info = self.symbols.get(node["name"])
            if node["name"] in (
                "__protea_pool_push",
                "__protea_pool_uninit",
                "__protea_pool_uninit_indexed",
                "__protea_pool_len",
                "__protea_pool_clear",
                "__protea_pool_ptr",
            ):
                if not node["args"]:
                    raise ProteaError(
                        f"function {self.name}: pool method call lost its receiver"
                    )
                receiver_type = self.expr_type(node["args"][0])
                if not (
                    isinstance(receiver_type, DynamicArrayType)
                    and isinstance(receiver_type.element, StructType)
                ):
                    raise ProteaError(
                        f"function {self.name}: pool methods require a named-field "
                        "pool array receiver"
                    )
                element = receiver_type.element
                if node["name"] == "__protea_pool_push":
                    if len(node["args"]) != 2:
                        raise ProteaError(
                            f"function {self.name}: pool push expects exactly one value"
                        )
                    self.check_expected(
                        self.expr_type(node["args"][1]),
                        element,
                        "pool push value",
                        node["args"][1],
                    )
                    node["_pool_op"] = "push"
                    node["_pool_element"] = element
                    typ = ReferenceType("&mut " + element.name)
                elif node["name"] == "__protea_pool_len":
                    if len(node["args"]) != 1:
                        raise ProteaError(
                            f"function {self.name}: pool len expects no arguments"
                        )
                    node["_pool_op"] = "len"
                    typ = "i64"
                elif node["name"] == "__protea_pool_ptr":
                    if len(node["args"]) != 1:
                        raise ProteaError(
                            f"function {self.name}: pool as_ptr expects no arguments"
                        )
                    node["_pool_op"] = "ptr"
                    typ = "*" + element.name
                elif node["name"] == "__protea_pool_uninit":
                    if len(node["args"]) != 1:
                        raise ProteaError(
                            f"function {self.name}: pool push_uninit expects no arguments"
                        )
                    if not self._in_unsafe_context():
                        raise ProteaError(
                            f"function {self.name}: pool push_uninit leaves the element "
                            "uninitialized; mark the function @unsafe"
                        )
                    node["_pool_op"] = "uninit"
                    node["_pool_element"] = element
                    typ = ReferenceType("&mut " + element.name)
                elif node["name"] == "__protea_pool_uninit_indexed":
                    if len(node["args"]) != 1:
                        raise ProteaError(
                            f"function {self.name}: pool push_uninit_indexed expects no arguments"
                        )
                    if not self._in_unsafe_context():
                        raise ProteaError(
                            f"function {self.name}: pool push_uninit_indexed leaves the element "
                            "uninitialized; mark the function @unsafe"
                        )
                    node["_pool_op"] = "uninit_indexed"
                    node["_pool_element"] = element
                    typ = MultiReturnType(("i64", "*" + element.name))
                else:
                    if len(node["args"]) != 1:
                        raise ProteaError(
                            f"function {self.name}: pool clear expects no arguments"
                        )
                    node["_pool_op"] = "clear"
                    typ = "void"
            elif indirect_info is not None and isinstance(
                indirect_info.get("type"), FunctionType
            ):
                function_type = indirect_info["type"]
                if len(node["args"]) != len(function_type.params):
                    params = ", ".join(
                        type_name(param) for param in function_type.params
                    )
                    raise ProteaError(
                        f"function {self.name}: function value expects {len(function_type.params)} arguments, got {len(node['args'])}",
                        hint=(
                            f"signature: fn({params}) -> "
                            f"{type_name(function_type.ret)}"
                        ),
                    )
                for arg, param_type in zip(node["args"], function_type.params, strict=False):
                    self.check_expected(
                        self.expr_type(arg), param_type, "function value argument", arg
                    )
                node["_indirect"] = True
                node["_function_type"] = function_type
                typ = function_type.ret
            elif node["name"] == "error":
                if len(node["args"]) != 1 or node["args"][0].get("kind") != "string":
                    raise ProteaError(
                        f"function {self.name}: error() expects exactly one string literal; errors are static"
                    )
                message = node["args"][0]["value"]
                if "\x00" in message:
                    raise ProteaError(
                        f"function {self.name}: error message cannot contain a NUL byte"
                    )
                self.expr_type(
                    node["args"][0]
                )  # Annotate the nested literal for typed IR.
                node["_error_literal"] = True
                typ = "error"
            elif node.get("_native_lowering") == "format":
                if not node.get("args") or node["args"][0].get("kind") != "string":
                    raise ProteaError(
                        f"function {self.name}: string::fmt requires a string literal as its first argument"
                    )
                self.expr_type(node["args"][0])
                template = node["args"][0]["value"]
                parts, arg_indices, saw_explicit_index = self._parse_braced_format(
                    template, "string::fmt"
                )
                format_args = node["args"][1:]
                if not saw_explicit_index and len(format_args) != len(parts) - 1:
                    raise ProteaError(
                        f"function {self.name}: string::fmt has {len(parts) - 1} placeholders but received {len(format_args)} values"
                    )
                for arg_index in arg_indices:
                    if arg_index >= len(format_args):
                        raise ProteaError(
                            f"function {self.name}: string::fmt references argument {arg_index} but received {len(format_args)} values"
                        )
                used_indices = set(arg_indices)
                if len(used_indices) != len(format_args):
                    unused = next(
                        index for index in range(len(format_args))
                        if index not in used_indices
                    )
                    raise ProteaError(
                        f"function {self.name}: string::fmt argument {unused} is never used"
                    )
                arg_types = []
                for arg in format_args:
                    arg_type = self.expr_type(arg)
                    storage = nullable_element(arg_type)
                    is_borrowed_string = storage == "&i8[]"
                    if storage not in ("&str", "i64", "u8", "bool", "char", "error") and not is_borrowed_string:
                        raise ProteaError(
                            f"function {self.name}: string::fmt does not support values of type {type_name(arg_type)}"
                        )
                    arg_types.append(storage)
                node["_format_parts"] = parts
                node["_format_arg_indices"] = arg_indices
                node["_format_types"] = arg_types
                typ = DynamicArrayType("i8")
            elif node.get("_native_lowering") == "display":
                descriptor = node.get("_native_descriptor", {})
                if descriptor.get("format") == "braces":
                    node["args"] = self._expand_braced_printf_args(node, descriptor)
                arg_types = []
                for arg in node["args"]:
                    raw_type = self.expr_type(arg)
                    arg_type = nullable_element(raw_type)
                    if descriptor.get("error_only"):
                        supported = is_error_type(arg_type) or arg_type == "&str"
                    elif isinstance(arg_type, ArrayType):
                        leaf_type = arg_type
                        while isinstance(leaf_type, ArrayType):
                            leaf_type = leaf_type.element
                        # Fixed arrays are printed from their static shape. The
                        # compiler expands nested dimensions and dispatches each
                        # leaf through the ordinary scalar formatter.
                        supported = type_name(leaf_type) in descriptor.get("formatters", {})
                    elif isinstance(arg_type, DynamicArrayType):
                        supported = str(arg_type.element) in descriptor.get(
                            "array_formatters", {}
                        )
                    elif isinstance(arg_type, RangeType):
                        # Ranges are displayed as their source-level bounds
                        # (`start..end` or `start..=end`) using the endpoint's
                        # ordinary scalar formatter.
                        supported = type_name(arg_type.element) in descriptor.get(
                            "formatters", {}
                        ) and not descriptor.get("error_only")
                    else:
                        # Unrecognized scalar types fall back to printing their
                        # type name, so `io::print`/`println` accept any value.
                        supported = True
                    if not supported:
                        raise ProteaError(
                            f"function {self.name}: {descriptor.get('module', 'display')} formatter "
                            f"does not support {type_name(arg_type)}"
                        )
                    (
                        isinstance(arg_type, DynamicArrayType)
                        and arg_type.element == "i8"
                        and arg.get("kind") == "call"
                        and arg.get("_native_lowering") == "format"
                    )
                    arg_types.append(arg_type)
                if descriptor.get("error_only") and len(arg_types) != 1:
                    raise ProteaError(
                        f"function {self.name}: this formatter expects exactly one error value"
                    )
                node["_format_types"] = arg_types
                node["_format_newline"] = bool(descriptor.get("newline", False))
                node["_format_stream"] = descriptor.get("stream", "stdout")
                typ = "void"
            elif node["name"] == "type":
                if len(node["args"]) != 1:
                    raise ProteaError(
                        f"function {self.name}: {node['name']} expects exactly one argument"
                    )
                arg_type = self.expr_type(node["args"][0])
                node["_type_display"] = type_name(arg_type)
                typ = "&str"
            elif node["name"] == "len":
                if len(node["args"]) != 1:
                    raise ProteaError(
                        f"function {self.name}: len expects exactly one array argument"
                    )
                array_type = self.expr_type(node["args"][0])
                if not isinstance(array_type, (ArrayType, DynamicArrayType, SliceType)):
                    raise ProteaError(
                        f"function {self.name}: len expects a fixed-size or dynamic array or slice, got {type_name(array_type)}"
                    )
                node["_len_type"] = array_type
                typ = "i64"
            elif node["name"] in ("as_slice", "as_mut_slice"):
                if len(node["args"]) != 1:
                    raise ProteaError(
                        f"function {self.name}: {node['name']} expects exactly one dynamic-array reference"
                    )
                source_type = self.expr_type(node["args"][0])
                if source_type not in ("&u8[]", "&mut u8[]"):
                    raise ProteaError(
                        f"function {self.name}: {node['name']} expects a &u8[] or &mut u8[], got {type_name(source_type)}"
                    )
                node["_slice_from_array"] = True
                typ = SliceType("u8", node["name"] == "as_mut_slice")
            elif node["name"] == "assert":
                if len(node["args"]) != 1:
                    raise ProteaError(
                        f"function {self.name}: assert expects exactly one bool argument"
                    )
                if self.expr_type(node["args"][0]) != "bool":
                    raise ProteaError(
                        f"function {self.name}: assert expects bool, got {type_name(self.expr_type(node['args'][0]))}"
                    )
                node["_assert_intrinsic"] = True
                typ = "void"
            elif node["name"] == "panic":
                if len(node["args"]) != 1:
                    raise ProteaError(
                        f"function {self.name}: panic expects exactly one &str argument"
                    )
                if self.expr_type(node["args"][0]) != "&str":
                    raise ProteaError(
                        f"function {self.name}: panic expects &str, got {type_name(self.expr_type(node['args'][0]))}"
                    )
                arg = node["args"][0]
                if isinstance(arg, dict) and arg.get("kind") == "string":
                    location = f"{self.owner.program.get('_source_path', '')}:{self.fn.get('line', node.get('line', 0))}"
                    arg = dict(arg)
                    arg["value"] = f"{location}: {arg.get('value', '')}"
                    node["args"][0] = arg
                node["_panic_intrinsic"] = True
                typ = "void"
            elif node["name"] in ROUNDING_INTRINSICS:
                if len(node["args"]) != 1:
                    raise ProteaError(
                        f"function {self.name}: intrinsic {node['name']} expects exactly one argument"
                    )
                self.check_expected(
                    self.expr_type(node["args"][0]),
                    "f64",
                    f"argument to {node['name']}",
                    node["args"][0],
                )
                typ = "f64"
            elif node["name"] in FMA_INTRINSICS:
                param_types, ret_type = FMA_INTRINSICS[node["name"]]
                if len(node["args"]) != len(param_types):
                    raise ProteaError(
                        f"function {self.name}: intrinsic {node['name']} expects exactly "
                        f"{len(param_types)} arguments"
                    )
                for index, (arg, param_type) in enumerate(zip(node["args"], param_types, strict=True)):
                    self.check_expected(
                        self.expr_type(arg),
                        param_type,
                        f"argument {index + 1} to {node['name']}",
                        arg,
                    )
                typ = ret_type
            elif node["name"] in FLOAT_INTRINSICS:
                param_type, ret_type = FLOAT_INTRINSICS[node["name"]]
                if len(node["args"]) != 1:
                    raise ProteaError(
                        f"function {self.name}: intrinsic {node['name']} expects exactly one argument"
                    )
                self.check_expected(
                    self.expr_type(node["args"][0]),
                    param_type,
                    f"argument to {node['name']}",
                    node["args"][0],
                )
                typ = ret_type
            elif node["name"] in ("size_of", "align_of"):
                if len(node["args"]) != 1:
                    raise ProteaError(
                        f"function {self.name}: {node['name']} expects exactly one value argument"
                    )
                layout_type = self.expr_type(node["args"][0])
                node["_layout_value"] = (
                    type_size(layout_type)
                    if node["name"] == "size_of"
                    else type_align(layout_type)
                )
                typ = "i64"
            elif node["name"] == "union_tag":
                if len(node["args"]) != 1:
                    raise ProteaError(
                        f"function {self.name}: union_tag expects exactly one argument"
                    )
                arg_type = self.expr_type(node["args"][0])
                if not isinstance(arg_type, UnionType):
                    raise ProteaError(
                        f"function {self.name}: union_tag expects a union value, got {type_name(arg_type)}"
                    )
                typ = "i64"
            elif node["name"] == "offset_of":
                if len(node["args"]) != 2:
                    raise ProteaError(
                        f"function {self.name}: offset_of expects a value and a field-name string"
                    )
                layout_type = self.expr_type(node["args"][0])
                if not isinstance(layout_type, (StructType, RangeType)):
                    raise ProteaError(
                        f"function {self.name}: offset_of expects a declared type or Range<T>, got {type_name(layout_type)}"
                    )
                field_node = node["args"][1]
                if field_node.get("kind") != "string":
                    raise ProteaError(
                        f"function {self.name}: offset_of field name must be a string literal"
                    )
                self.expr_type(field_node)
                field_info = layout_type.field(field_node["value"])
                if field_info is None:
                    raise ProteaError(
                        f"function {self.name}: type {type_name(layout_type)} has no field {field_node['value']!r}",
                        hint=suggest_name(
                            field_node["value"],
                            [field[0] for field in layout_type.fields],
                        ),
                    )
                node["_layout_value"] = field_info[1]
                typ = "i64"
            elif node["name"] == "unreachable":
                if node["args"]:
                    raise ProteaError(
                        f"function {self.name}: unreachable expects no arguments"
                    )
                node["_unreachable"] = True
                typ = "void"
            elif node["name"] in INTRINSICS:
                param_types, typ, _feature = INTRINSICS[node["name"]]
                if len(node["args"]) != len(param_types):
                    raise ProteaError(
                        f"function {self.name}: intrinsic {node['name']} expects {len(param_types)} arguments, got {len(node['args'])}",
                        hint="expected parameter types: "
                        + ", ".join(type_name(param) for param in param_types),
                    )
                for arg, param_type in zip(node["args"], param_types, strict=False):
                    self.check_expected(
                        self.expr_type(arg),
                        param_type,
                        f"argument to {node['name']}",
                        arg,
                    )
            elif node["name"] in SIMD_INTRINSICS:
                spec = SIMD_INTRINSICS[node["name"]]
                param_types = spec["params"]
                if len(node["args"]) != len(param_types):
                    raise ProteaError(
                        f"function {self.name}: intrinsic {node['name']} expects {len(param_types)} arguments, got {len(node['args'])}",
                        hint="expected parameter types: "
                        + ", ".join(type_name(param) for param in param_types),
                    )
                for arg, param_type in zip(node["args"], param_types, strict=False):
                    self.check_expected(
                        self.expr_type(arg),
                        param_type,
                        f"argument to {node['name']}",
                        arg,
                    )
                # These routines access four i64 elements through each pointer.
                # The caller intentionally opts into raw-pointer semantics.
                node["_simd_intrinsic"] = True
                typ = spec["ret"]
            elif node["name"] in AVX2_COMPARE_INTRINSICS:
                spec = AVX2_COMPARE_INTRINSICS[node["name"]]
                param_types = spec["params"]
                if len(node["args"]) != len(param_types):
                    raise ProteaError(
                        f"function {self.name}: intrinsic {node['name']} expects {len(param_types)} arguments, got {len(node['args'])}",
                        hint="expected parameter types: "
                        + ", ".join(type_name(param) for param in param_types),
                    )
                for arg, param_type in zip(node["args"], param_types, strict=False):
                    self.check_expected(
                        self.expr_type(arg),
                        param_type,
                        f"argument to {node['name']}",
                        arg,
                    )
                node["_simd_intrinsic"] = True
                typ = spec["ret"]
            else:
                type_args = node.get("type_args")
                if node["name"] in self.owner.generic_funcs:
                    template = self.owner.generic_funcs[node["name"]]
                    if not type_args:
                        # Infer type arguments from the call arguments when every
                        # type parameter appears (by name) as a parameter type.
                        type_params = template.get("type_params") or []
                        inferred: dict[str, Any] = {}
                        if len(node["args"]) == len(template.get("params", [])):
                            inferred = _infer_generic_arguments(
                                [ptype for _pname, ptype in template["params"]],
                                [self.expr_type(arg) for arg in node["args"]],
                                type_params,
                            )
                        if len(inferred) == len(type_params) and type_params:
                            type_args = [inferred[tp] for tp in type_params]
                    if type_args:
                        specialized = self.owner._specialize_generic_func(
                            template, type_args
                        )
                        node["name"] = specialized["name"]
                        # The call now names a concrete function; keep later
                        # type-resolution passes from specializing it again.
                        node["type_args"] = None
                    else:
                        raise ProteaError(
                            f"function {self.name}: generic function {node['name']!r} requires explicit type arguments"
                        )
                elif type_args and self._is_array_new_name(node["name"]):
                    self._rewrite_array_new(node)
                elif type_args and self._is_map_get_name(node["name"]):
                    self._rewrite_map_get(node)
                elif type_args:
                    raise ProteaError(
                        f"function {self.name}: {node['name']!r} is not a generic function"
                    )
                sig = self.owner.signature(node["name"])
                if sig is None:
                    if self._is_array_new_name(node["name"]):
                        raise ProteaError(
                            f"function {self.name}: array::new requires explicit "
                            f"type arguments, e.g. array::new<i64>(capacity)"
                        )
                    if self._is_map_get_name(node["name"]):
                        raise ProteaError(
                            f"function {self.name}: map::get requires explicit "
                            f"type arguments, e.g. map::get<i64>(&map, key)"
                        )
                    element = str(node["name"]).removeprefix("array::new_")
                    if node["name"].startswith("array::new_") and element in self.owner.struct_types:
                        raise ProteaError(
                            f"function {self.name}: dynamic arrays of named-field types are not supported yet; "
                            f"store {element} values in a fixed array or a struct field instead"
                        )
                    hint = suggest_name(
                        node["name"],
                        set(self.owner.functions) | set(self.owner.externs),
                    )
                    if node.get("_pipeline"):
                        extra = (
                            "a pipeline needs a function name; for a method write "
                            "`value.method(...)` or `Type::method(...)`"
                        )
                        hint = f"{hint}\n{extra}" if hint else extra
                    raise ProteaError(
                        f"function {self.name}: unknown function {node['name']!r}",
                        hint=hint,
                    )
                if node.get("_ufcs_trait"):
                    declared = (
                        self.owner.functions.get(node["name"])
                        or self.owner.externs.get(node["name"])
                    )
                    if (
                        declared is None
                        or declared.get("trait_name") != node["_ufcs_trait"]
                    ):
                        raise ProteaError(
                            f"function {self.name}: {node['name']} does not implement iface "
                            f"{node['_ufcs_trait']}"
                        )
                if len(node["args"]) != len(sig["params"]):
                    params = ", ".join(
                        f"{param_name}: {type_name(param_type)}"
                        for param_name, param_type in sig["params"]
                    )
                    raise ProteaError(
                        f"function {self.name}: {node['name']} expects {len(sig['params'])} arguments, got {len(node['args'])}",
                        hint=(
                            f"signature: fn {node['name']}({params}) -> "
                            f"{type_name(sig['ret'])}"
                        ),
                    )
                for index, (arg, (_param_name, param_type)) in enumerate(
                    zip(node["args"], sig["params"], strict=False)
                ):
                    got = self.expr_type(arg)
                    # A `/pattern/` literal is a Regex value. Borrow it when
                    # the parameter wants &Regex so it can be passed directly
                    # instead of requiring a named local just to take `&`.
                    if (
                        arg.get("_regex_literal")
                        and is_ref_type(param_type)
                        and not is_mut_ref_type(param_type)
                        and isinstance(got, StructType)
                        and got.name == "Regex"
                    ):
                        arg = {"kind": "unary", "op": "&", "value": arg}
                        node["args"][index] = arg
                        got = self.expr_type(arg)
                    self.check_expected(
                        got, param_type, f"argument to {node['name']}", arg
                    )
                self._check_unsafe_signature(sig)
                native_spec = self.owner.native_call_specs.get(node["name"], {})
                external_sig = self.owner.externs.get(node["name"], {})
                external_link = external_sig.get("link_name", node["name"])
                self._check_thread_entry_call(node, sig, external_link)
                legacy_array_mutator = _is_array_mutating_symbol(external_link)
                if native_spec.get("mutates_first_arg") or legacy_array_mutator:
                    target = node["args"][0] if node["args"] else None
                    if isinstance(target, dict) and target.get("kind") == "var":
                        target_info = self.lookup(target["name"])
                        if (
                            not isinstance(target_info["type"], DynamicArrayType)
                            or not target_info["mutable"]
                        ):
                            raise ProteaError(
                                f"function {self.name}: {node['name']} requires a mutable dynamic array declared with var or an exclusive reference"
                            )
                    elif (
                        isinstance(target, dict)
                        and target.get("kind") == "unary"
                        and target.get("op") == "*"
                        and target.get("value", {}).get("kind") == "var"
                    ):
                        reference_info = self.lookup(target["value"]["name"])
                        reference_type = reference_info["type"]
                        if not is_mut_ref_type(
                            reference_type
                        ) or self.owner._resolve_type(
                            pointee_type(reference_type), self.fn.get("method_owner")
                        ) != self.expr_type(target):
                            raise ProteaError(
                                f"function {self.name}: {node['name']} requires an exclusive reference to a dynamic array"
                            )
                    elif (
                        isinstance(target, dict)
                        and target.get("kind") == "member"
                        and isinstance(self.expr_type(target), DynamicArrayType)
                    ):
                        # A dynamic-array field is mutable when its owning
                        # struct place is mutable. `check_member_write`
                        # applies the same rule recursively through fields or
                        # an exclusive struct reference.
                        def check_member_write(place: dict[str, Any]) -> None:
                            if place.get("kind") == "member":
                                check_member_write(place["base"])
                            elif place.get("kind") == "var":
                                info = self.lookup(place["name"])
                                if is_ref_type(info["type"]):
                                    if not is_mut_ref_type(info["type"]):
                                        raise ProteaError(
                                            f"function {self.name}: {node['name']} requires a mutable type reference"
                                        )
                                elif not info["mutable"]:
                                    raise ProteaError(
                                        f"function {self.name}: {node['name']} requires a mutable type binding"
                                    )
                            elif place.get("kind") == "unary" and place.get("op") == "*":
                                ref_type = self.expr_type(place["value"])
                                if not is_mut_ref_type(ref_type):
                                    raise ProteaError(
                                        f"function {self.name}: {node['name']} requires a mutable type reference"
                                    )

                        check_member_write(target["base"])
                    else:
                        raise ProteaError(
                            f"function {self.name}: {node['name']} requires a named mutable array or an exclusive reference as its first argument"
                        )
                typ = sig["ret"]
        elif kind == "compare_chain":
            operands = node["operands"]
            if len(operands) < 2 or len(node.get("ops", [])) != len(operands) - 1:
                raise ProteaError(f"function {self.name}: malformed chained comparison")
            operand_types = [self.expr_type(item) for item in operands]
            fixed_types = [
                value_type
                for item, value_type in zip(operands, operand_types, strict=False)
                if not is_numeric_literal_expression(item)
            ]
            if fixed_types:
                first_type = fixed_types[0]
                if any(value_type != first_type for value_type in fixed_types[1:]):
                    raise ProteaError(
                        f"function {self.name}: chained comparisons require operands of one numeric/character type"
                    )
            else:
                first_type = (
                    "f64"
                    if any(is_float_type(value_type) for value_type in operand_types)
                    else operand_types[0]
                )
            if not is_numeric(first_type) and first_type != "char":
                raise ProteaError(
                    f"function {self.name}: chained comparisons require operands of one ordered numeric/character type"
                )
            for item, value_type in zip(operands, operand_types, strict=False):
                if value_type != first_type:
                    if not can_coerce(value_type, first_type, item):
                        raise ProteaError(
                            f"function {self.name}: chained comparisons require operands of one numeric/character type"
                        )
                    self.check_expected(
                        value_type, first_type, "chained comparison", item
                    )
            typ = "bool"
        elif kind == "binary":
            op = node["op"]
            left = self.expr_type(node["left"])
            right = self.expr_type(node["right"])
            if op in ("&&", "||", "and", "or"):
                if left != "bool" or right != "bool":
                    raise ProteaError(
                        f"function {self.name}: {op} requires bool operands"
                    )
                typ = "bool"
            elif op == "in":
                if isinstance(right, RangeType):
                    if node["right"].get("kind") != "var":
                        raise ProteaError(
                            f"function {self.name}: 'in' with a range currently requires a named Range value"
                        )
                    self.check_expected(
                        left, right.element, "left operand of 'in'", node["left"]
                    )
                    typ = "bool"
                    node["_range_in"] = True
                elif not isinstance(right, (ArrayType, DynamicArrayType)):
                    raise ProteaError(
                        f"function {self.name}: right operand of 'in' must be a fixed-size array, dynamic array, or Range"
                    )
                else:
                    if node["right"].get("kind") != "var":
                        raise ProteaError(
                            f"function {self.name}: 'in' currently requires a named array"
                        )
                    if is_str_type(right.element):
                        raise ProteaError(
                            f"function {self.name}: string-slice array membership is not supported; use a for-in loop"
                        )
                    self.check_expected(
                        left, right.element, "left operand of 'in'", node["left"]
                    )
                    typ = "bool"
                    node["_array_type"] = right
            elif op in (
                "+",
                "-",
                "*",
                "/",
                "%",
                "&",
                "|",
                "^",
                "<<",
                ">>",
                ">>>",
                "**",
            ):
                # Unsuffixed numeric literals may adopt the type of the other
                # operand. All non-literal operands remain strictly typed.
                if left != right:
                    if is_numeric_literal_expression(node["right"]) and can_coerce(
                        right, left, node["right"]
                    ):
                        self.check_expected(
                            right, left, f"right operand of {op}", node["right"]
                        )
                        right = left
                    elif is_numeric_literal_expression(node["left"]) and can_coerce(
                        left, right, node["left"]
                    ):
                        self.check_expected(
                            left, right, f"left operand of {op}", node["left"]
                        )
                        left = right
                if left != right or not is_numeric(left):
                    raise ProteaError(
                        f"function {self.name}: operator {op} requires operands of the same numeric type"
                    )
                if op in ("&", "|", "^", "<<", ">>", ">>>") and not is_integer_type(
                    left
                ):
                    raise ProteaError(
                        f"function {self.name}: operator {op} requires integer operands"
                    )
                if op == "%" and not is_integer_type(left):
                    raise ProteaError(
                        f"function {self.name}: remainder requires integer operands"
                    )
                if op == "**" and left != "i64":
                    raise ProteaError(
                        f"function {self.name}: exponentiation currently requires i64 operands"
                    )
                if op == "**":
                    exponent = _const_int(node["right"])
                    if exponent is not None and exponent < 0:
                        raise ProteaError(
                            f"function {self.name}: integer exponent cannot be negative"
                        )
                if op in ("/", "%") and _const_int(node["right"]) == 0:
                    raise ProteaError(
                        f"function {self.name}: division or remainder by zero is a compile-time error"
                    )
                if is_signed_integer(left) and op in ("/", "%"):
                    bits = integer_bits(left)
                    if (
                        _const_int(node["left"]) == -(1 << (bits - 1))
                        and _const_int(node["right"]) == -1
                    ):
                        message = (
                            "INT64_MIN divided by -1"
                            if left == "i64"
                            else f"minimum {left} divided by -1"
                        )
                        raise ProteaError(
                            f"function {self.name}: {message} overflows {left}"
                        )
                typ = left
            else:
                pointer_comparison = op in ("==", "!=") and (
                    (is_raw_pointer_type(left) and right == "null")
                    or (left == "null" and is_raw_pointer_type(right))
                    or (is_raw_pointer_type(left) and left == right)
                    or (isinstance(left, DynamicArrayType) and right == "null")
                    or (left == "null" and isinstance(right, DynamicArrayType))
                    or (
                        isinstance(left, DynamicArrayType)
                        and left == right
                        and left != DynamicArrayType("i8")
                    )
                    or (is_error_type(left) and is_error_type(right) and left == right)
                    or (
                        is_nullable_type(left)
                        and nullable_element(left) == "error"
                        and (
                            is_error_type(right)
                            or (is_nullable_type(right) and nullable_element(right) == "error")
                            or right == "null"
                        )
                    )
                    or (
                        is_nullable_type(right)
                        and nullable_element(right) == "error"
                        and (is_error_type(left) or left == "null")
                    )
                    # A nullable value and its payload share the same ABI, so
                    # `x == null` checks absence and `x == 0` compares the
                    # stored value. For scalars absence is the zero value; for
                    # pointers and structs it is the null pointer.
                    or (
                        op in ("==", "!=")
                        and is_nullable_type(left)
                        and (right == "null" or right == nullable_element(left))
                    )
                    or (
                        op in ("==", "!=")
                        and is_nullable_type(right)
                        and (left == "null" or left == nullable_element(right))
                    )
                    or (
                        op in ("==", "!=")
                        and is_nullable_type(left)
                        and is_nullable_type(right)
                        and left == right
                    )
                )
                if (
                    left == DynamicArrayType("i8")
                    and right == DynamicArrayType("i8")
                    and op in ("==", "!=")
                ):
                    self.check_expected(
                        left, "&str", "left string comparison operand", node["left"]
                    )
                    self.check_expected(
                        right, "&str", "right string comparison operand", node["right"]
                    )
                    left = right = "&str"
                if not pointer_comparison and left != right:
                    if (
                        left == DynamicArrayType("i8")
                        and is_str_type(right)
                        and op in ("==", "!=")
                    ):
                        self.check_expected(
                            left, right, "left string comparison operand", node["left"]
                        )
                        left = right
                    elif (
                        right == DynamicArrayType("i8")
                        and is_str_type(left)
                        and op in ("==", "!=")
                    ):
                        self.check_expected(
                            right, left, "right string comparison operand", node["right"]
                        )
                        right = left
                    elif is_numeric_literal_expression(node["right"]) and can_coerce(
                        right, left, node["right"]
                    ):
                        self.check_expected(
                            right, left, "right comparison operand", node["right"]
                        )
                        right = left
                    elif is_numeric_literal_expression(node["left"]) and can_coerce(
                        left, right, node["left"]
                    ):
                        self.check_expected(
                            left, right, "left comparison operand", node["left"]
                        )
                        left = right
                enum_comparison = (
                    isinstance(left, EnumType) and left == right and op in ("==", "!=")
                )
                if (
                    not pointer_comparison
                    and not enum_comparison
                    and (
                        left != right
                        or not (
                            is_numeric(left)
                            or left in ("char", "bool")
                            or (is_str_type(left) and op in ("==", "!="))
                        )
                    )
                ):
                    raise ProteaError(
                        f"function {self.name}: cannot compare {type_name(left)} with {type_name(right)}"
                    )
                if op not in ("==", "!=") and not (is_numeric(left) or left == "char"):
                    raise ProteaError(
                        f"function {self.name}: ordered comparisons are not defined for {type_name(left)}"
                    )
                typ = "bool"
        elif kind == "postfix":
            target = node["target"]
            typ = self.expr_type(target)
            if target.get("kind") != "var" or not is_integer_type(typ):
                raise ProteaError(
                    f"function {self.name}: {node['op']} requires an integer variable"
                )
            info = self.lookup(target["name"])
            if not info["mutable"]:
                raise ProteaError(
                    f"function {self.name}: cannot modify immutable binding {target['name']!r}"
                )
        elif kind == "match":
            value_type = self.expr_type(node["value"])
            # Type patterns dispatch on the union tag, so any union whose
            # arms are all type/wildcard/binding patterns is supported.
            all_type_patterns = isinstance(value_type, UnionType) and all(
                p.get("pattern_kind") in ("type", "wildcard", "binding")
                for arm in node["arms"]
                for p in arm["patterns"]
            )
            if not (
                is_integer_type(value_type)
                or is_integer_union(value_type)
                or value_type == "bool"
                or isinstance(value_type, NullableType)
                or isinstance(value_type, EnumType)
                or (
                    isinstance(value_type, UnionType)
                    and (
                        all_type_patterns
                        or all(
                            is_integer_type(m)
                            or m == "bool"
                            or isinstance(m, EnumType)
                            for m in value_type.members
                        )
                    )
                )
            ):
                raise ProteaError(
                    f"function {self.name}: match does not support {type_name(value_type)}"
                )
            wildcard = False
            bool_values: set[bool] = set()
            seen_literals: set[tuple[str, int | bool]] = set()
            arm_types: list[Any] = []
            for arm in node["arms"]:
                patterns = arm["patterns"]
                binding_patterns = [
                    p for p in patterns if p["pattern_kind"] == "binding"
                ]
                if binding_patterns and (
                    len(patterns) != 1 or len(binding_patterns) != 1
                ):
                    raise ProteaError(
                        f"function {self.name}: a match binding must be the only pattern in its arm"
                    )
                binding_name = None
                if binding_patterns:
                    binding_name = binding_patterns[0]["name"]
                    if binding_name in self.symbols:
                        raise ProteaError(
                            f"function {self.name}: match binding {binding_name!r} conflicts with an existing variable"
                        )
                    # A binding on a nullable value names the unwrapped payload;
                    # the `null` arm is what catches absence.
                    binding_type = (
                        nullable_element(value_type)
                        if isinstance(value_type, NullableType)
                        else value_type
                    )
                    previous_type = self.match_binding_types.get(binding_name)
                    if previous_type is not None and previous_type != binding_type:
                        raise ProteaError(
                            f"function {self.name}: match binding {binding_name!r} is reused with a different type"
                        )
                    self.match_binding_types[binding_name] = binding_type
                    self.symbols[binding_name] = {
                        "type": binding_type,
                        "mutable": False,
                        "param": False,
                        "match_binding": True,
                    }
                    arm["_binding"] = binding_name
                    arm["_binding_type"] = binding_type
                    binding_patterns[0]["_type"] = binding_type

                # Literal and range patterns on `T?` match the unwrapped
                # payload; the `null` pattern handles absence.
                pattern_type = nullable_element(value_type)
                try:
                    for pattern in patterns:
                        pk = pattern["pattern_kind"]
                        if pk in ("wildcard", "binding"):
                            if arm.get("guard") is None:
                                if wildcard:
                                    raise ProteaError(
                                        f"function {self.name}: duplicate wildcard/binding match arm"
                                    )
                                wildcard = True
                        elif pk == "null":
                            if not isinstance(value_type, NullableType):
                                raise ProteaError(
                                    f"function {self.name}: null pattern used with non-optional value {type_name(value_type)}"
                                )
                            key = ("null", 0)
                            if arm.get("guard") is None:
                                if key in seen_literals:
                                    raise ProteaError(
                                        f"function {self.name}: duplicate null match pattern"
                                    )
                                seen_literals.add(key)
                        elif pk == "type":
                            if not isinstance(value_type, UnionType):
                                raise ProteaError(
                                    f"function {self.name}: type pattern used with non-union value {type_name(value_type)}"
                                )
                            type_name_pat = pattern["type_name"]
                            member_index = None
                            for index, member in enumerate(value_type.members):
                                if type_name(member) == type_name_pat or (
                                    isinstance(member, str) and member == type_name_pat
                                ):
                                    member_index = index
                                    break
                            if member_index is None:
                                raise ProteaError(
                                    f"function {self.name}: {type_name_pat} is not a member of {type_name(value_type)}"
                                )
                            pattern["_type_index"] = member_index
                            key = ("type", member_index)
                            if arm.get("guard") is None:
                                if key in seen_literals:
                                    raise ProteaError(
                                        f"function {self.name}: duplicate match pattern {type_name_pat!r}"
                                    )
                                seen_literals.add(key)
                        elif pk == "enum_variant":
                            if not isinstance(value_type, EnumType):
                                raise ProteaError(
                                    f"function {self.name}: enum variant pattern used with non-enum value"
                                )
                            enum_name, variant_name = pattern["name"].split("::", 1)
                            if (
                                enum_name != value_type.name
                                or variant_name not in value_type.variants
                            ):
                                raise ProteaError(
                                    f"function {self.name}: enum pattern {pattern['name']!r} does not match {type_name(value_type)}",
                                    hint=suggest_name(
                                        pattern["name"],
                                        [
                                            f"{value_type.name}::{variant}"
                                            for variant in value_type.variants
                                        ],
                                    ),
                                )
                            pattern["value"] = value_type.variants.index(variant_name)
                            key = (pk, pattern["value"])
                            if arm.get("guard") is None:
                                if key in seen_literals:
                                    raise ProteaError(
                                        f"function {self.name}: duplicate enum pattern {pattern['name']!r}"
                                    )
                                seen_literals.add(key)
                        elif pk == "range":
                            if not (
                                is_integer_type(pattern_type)
                                or is_integer_union(pattern_type)
                            ):
                                raise ProteaError(
                                    f"function {self.name}: ranges are supported only for integer and char matches"
                                )
                            if pattern["end"] < pattern["start"]:
                                raise ProteaError(
                                    f"function {self.name}: match range end precedes its start"
                                )
                            if pattern_type == "char" and (
                                pattern["start"] < 0
                                or pattern["end"] > 0x10FFFF
                                or 0xD800 <= pattern["start"] <= 0xDFFF
                                or 0xD800 <= pattern["end"] <= 0xDFFF
                            ):
                                raise ProteaError(
                                    f"function {self.name}: char match range must contain Unicode scalar values"
                                )
                        elif is_integer_type(pattern_type) or is_integer_union(pattern_type):
                            _match_int_type = (
                                max(pattern_type.members, key=lambda m: integer_bits(m))
                                if isinstance(pattern_type, UnionType)
                                else pattern_type
                            )
                            bits = integer_bits(_match_int_type)
                            low = (
                                -(1 << (bits - 1))
                                if is_signed_integer(_match_int_type)
                                else 0
                            )
                            high = (
                                (1 << (bits - 1)) - 1
                                if is_signed_integer(_match_int_type)
                                else (1 << bits) - 1
                            )
                            if not low <= pattern["value"] <= high:
                                raise ProteaError(
                                    f"function {self.name}: {type_name(pattern_type)} match pattern is out of range"
                                )
                        else:
                            expected_kind = "bool" if pattern_type == "bool" else "char"
                            if pk != expected_kind:
                                raise ProteaError(
                                    f"function {self.name}: match pattern type does not match {type_name(value_type)}"
                                )
                            key = (pk, pattern["value"])
                            if arm.get("guard") is None:
                                if key in seen_literals:
                                    raise ProteaError(
                                        f"function {self.name}: duplicate match pattern {pattern['value']!r}"
                                    )
                                seen_literals.add(key)
                                if pk == "bool":
                                    bool_values.add(bool(pattern["value"]))
                    if (
                        arm.get("guard") is not None
                        and self.expr_type(arm["guard"]) != "bool"
                    ):
                        raise ProteaError(
                            f"function {self.name}: match guard must have type bool"
                        )
                    if arm.get("block") is not None:
                        arm_types.append(
                            self._check_value_block(
                                arm["block"], "match arm block", allow_void=True
                            )
                        )
                    else:
                        arm_types.append(self.expr_type(arm["value"]))
                finally:
                    if binding_name is not None:
                        self.symbols.pop(binding_name, None)
            if value_type == "bool" and not wildcard and bool_values != {True, False}:
                missing_values = sorted({True, False} - bool_values)
                raise ProteaError(
                    f"function {self.name}: non-exhaustive bool match; add the missing value or '_' arm",
                    hint="add the missing arm for "
                    + ", ".join(str(value).lower() for value in missing_values),
                )
            if isinstance(value_type, EnumType) and not wildcard:
                matched = {
                    pattern.get("value")
                    for arm in node["arms"]
                    if arm.get("guard") is None
                    for pattern in arm["patterns"]
                    if pattern.get("pattern_kind") == "enum_variant"
                }
                if matched != set(range(len(value_type.variants))):
                    missing_variants = [
                        value_type.variants[index]
                        for index in range(len(value_type.variants))
                        if index not in matched
                    ]
                    raise ProteaError(
                        f"function {self.name}: non-exhaustive {value_type.name} match; cover every variant or add '_'",
                        hint="add arms for: "
                        + ", ".join(
                            f"{value_type.name}::{variant}"
                            for variant in missing_variants
                        ),
                    )
            if (
                value_type != "bool"
                and not isinstance(value_type, EnumType)
                and not wildcard
            ):
                raise ProteaError(
                    f"function {self.name}: non-exhaustive match; add a '_' arm"
                )
            if any(t != arm_types[0] for t in arm_types[1:]):
                raise ProteaError(
                    f"function {self.name}: all match arms must ret the same type"
                )
            typ = arm_types[0]
        elif kind == "if_expr":
            if self.expr_type(node["cond"]) != "bool":
                raise ProteaError(
                    f"function {self.name}: if expression condition must be bool"
                )
            yes_type = self._check_value_block(node["yes"], "if true branch")
            no_type = self._check_value_block(node["no"], "if false branch")
            if yes_type != no_type:
                raise ProteaError(
                    f"function {self.name}: if expression branches have different types ({type_name(yes_type)} and {type_name(no_type)})"
                )
            typ = yes_type
        else:
            raise ProteaError(f"function {self.name}: unknown expression kind {kind}")
        node["_type"] = typ
        return typ

    def _check_value_block(
        self, block: list[dict[str, Any]], where: str, *, allow_void: bool = False
    ) -> Any:
        if not block or block[-1]["kind"] != "tail":
            if not allow_void:
                raise ProteaError(
                    f"function {self.name}: {where} must end with a value expression"
                )
            for st in block:
                self._check_stmt_types(st)
            return "void"
        for st in block[:-1]:
            self._check_stmt_types(st)
        tail = block[-1]
        if tail.get("values") is not None:
            return MultiReturnType(
                tuple(self.expr_type(value) for value in tail["values"])
            )
        return self.expr_type(tail["value"])

    def lookup(self, name: str) -> dict[str, Any]:
        if name not in self.symbols:
            raise ProteaError(
                f"function {self.name}: unknown variable {name!r}",
                hint=suggest_name(name, self.symbols),
            )
        return self.symbols[name]

    def check_expected(
        self, got: Any, expected: Any, where: str, node: dict[str, Any] | None = None
    ) -> None:
        if (
            node is not None
            and node.get("kind") == "tuple_lit"
            and isinstance(expected, TupleType)
        ):
            items = node.get("items", [])
            if len(items) != len(expected.fields):
                raise ProteaError(
                    f"function {self.name}: {where} expects {type_name(expected)}, got a {len(items)}-element tuple"
                )
            for index, (item, (_name, field_type, _offset)) in enumerate(
                zip(items, expected.fields, strict=False)
            ):
                self.check_expected(
                    self.expr_type(item),
                    field_type,
                    f"element {index} of {where}",
                    item,
                )
            node["_type"] = expected
            node["_field_values"] = items
            return
        if node is not None and node.get("kind") == "arraylit" and isinstance(expected, ArrayType):
            items = node.get("items", [])
            repeat = node.get("repeat_count")
            if repeat is not None:
                count_type = self.expr_type(repeat)
                count = _const_int(repeat)
                if (
                    count is None
                    or count < 0
                    or not is_integer_type(count_type)
                ):
                    raise ProteaError(
                        f"function {self.name}: {where} repeat count must be a nonnegative compile-time integer"
                    )
                if count != expected.count:
                    raise ProteaError(
                        f"function {self.name}: {where} repeats {count} elements but {type_name(expected)} requires {expected.count}"
                    )
                if isinstance(expected.element, ArrayType):
                    raise ProteaError(
                        f"function {self.name}: {where} cannot repeat array elements; write the rows explicitly"
                    )
                if len(items) != 1:
                    raise ProteaError(
                        f"function {self.name}: {where} has an invalid repeated literal"
                    )
                self.check_expected(
                    self.expr_type(items[0]), expected.element,
                    f"repeated element of {where}", items[0],
                )
                node["_type"] = expected
                node["_repeat_count"] = count
                return
            if len(items) != expected.count:
                raise ProteaError(
                    f"function {self.name}: {where} requires {expected.count} array elements, got {len(items)}"
                )
            for index, item in enumerate(items):
                # Do not infer a nested literal before applying its expected
                # array shape and leaf type. This permits contextual typing of
                # mixed numeric leaves such as [[1, 2.5], [3, 4.5]] as
                # f32[2][2] without first constructing intermediate arrays.
                item_type = (
                    expected.element
                    if isinstance(expected.element, ArrayType)
                    and item.get("kind") == "arraylit"
                    else self.expr_type(item)
                )
                self.check_expected(
                    item_type, expected.element,
                    f"element {index} of {where}", item,
                )
            node["_type"] = expected
            return
        if (
            node is not None
            and node.get("kind") == "range"
            and isinstance(expected, RangeType)
        ):
            self.check_expected(
                self.expr_type(node["start"]),
                expected.element,
                f"start endpoint of {where}",
                node["start"],
            )
            self.check_expected(
                self.expr_type(node["end"]),
                expected.element,
                f"end endpoint of {where}",
                node["end"],
            )
            node["_coerce_element"] = expected.element
            node["_type"] = expected
            return
        if not can_coerce(got, expected, node):
            raise ProteaError(
                f"function {self.name}: {where} expects {type_name(expected)}, got {type_name(got)}"
            )
        if node is not None and got != expected:
            node["_coerce_to"] = expected
            if got == DynamicArrayType("i8") and expected == "&str":
                node["_string_to_str_view"] = True
            if (
                is_float_type(expected)
                and node.get("kind") == "unary"
                and node.get("op") in ("+", "-")
            ):
                self._mark_float_literal_coercion(node["value"], expected)

    @staticmethod
    def _mark_float_literal_coercion(node: dict[str, Any], expected: Any) -> None:
        if node.get("kind") == "float":
            node["_coerce_to"] = expected
        elif node.get("kind") == "unary" and node.get("op") in ("+", "-"):
            FunctionSemantics._mark_float_literal_coercion(node["value"], expected)

    @staticmethod
    def is_lvalue(node: dict[str, Any]) -> bool:
        return node["kind"] in ("var", "index", "member") or (
            node["kind"] == "unary" and node["op"] == "*"
        )

    @staticmethod
    def _is_map_initializer(node: dict[str, Any]) -> bool:
        """Whether a call constructs JSON map text."""
        if node.get("kind") != "call":
            return False
        name = str(node.get("name", ""))
        if "map" not in name:
            return False
        leaf = name.rsplit("::", 1)[-1]
        if "__" in leaf:
            leaf = leaf.rsplit("__", 1)[-1]
        return leaf in (
            "new",
            "new_static",
            "from_literal",
            "keys_json",
        )

    def _mark_import_used(self, path: str) -> None:
        """Keep an import that sema reached only through synthesized code."""
        unused = self.owner.program.get("_unused_imports")
        if unused:
            self.owner.program["_unused_imports"] = [
                item for item in unused if item.get("path") != path
            ]

    def _require_map_index_helper(self, leaf: str) -> None:
        name = f"__protea_mod_std__map__{leaf}"
        if not self.owner.signature(name):
            raise ProteaError(
                f"function {self.name}: map indexing requires `use std::map;`"
            )
        self._mark_import_used("std::map")

    @staticmethod
    def _is_text_type(typ: Any) -> bool:
        """Whether a value is text for Python-style indexing and slicing.

        `String` is `i8[]` in the backend, so byte buffers spelled `i8[]` get
        the same treatment; `u8[]` remains the numeric byte buffer.
        """
        return typ == "&str" or (
            isinstance(typ, DynamicArrayType) and typ.element == "i8"
        )

    def _require_string_helper(self, leaf: str) -> None:
        name = f"__protea_mod_std__string__{leaf}"
        if not self.owner.signature(name):
            raise ProteaError(
                f"function {self.name}: text indexing requires `use std::string;`"
            )
        self._mark_import_used("std::string")

    def _json_index_call(
        self, node: dict[str, Any], base_type: Any, index_type: Any
    ) -> dict[str, Any] | None:
        """Lower `text[key]` to a borrowed JSON view when it is a map access.

                A String/`&str` indexed by a string is a JSON member lookup. An integer
        index is a JSON array element only for a map-typed binding or a value
        already produced by one of these views; otherwise a String is text and
        indexes by code point (Python-style) down in the index branch.
        """
        base = node["base"]
        if isinstance(base_type, StructType) and base_type.name == "Map":
            # `Map` is its own type: an object index is the `at` method, which
            # borrows the map and returns a `&str` view into its text.
            key_is_text = index_type == "&str" or (
                isinstance(index_type, DynamicArrayType)
                and index_type.element == "i8"
            )
            if not key_is_text:
                return None
            owner = None
            if base.get("kind") == "var":
                owner = base["name"]
            elif base.get("kind") == "call":
                owner = base.get("_view_owner")
            lowered = {
                "kind": "method_call",
                "method": "at",
                "receiver": base,
                "args": [node["index"]],
            }
            if self.expr_type(lowered) != "&str":
                return None
            lowered["_json_view"] = True
            if owner is not None:
                lowered["_view_owner"] = owner
            return lowered
        base_is_string = isinstance(base_type, DynamicArrayType) and base_type.element == "i8"
        base_is_view = base_type == "&str"
        if not (base_is_string or base_is_view):
            return None
        key_is_string = index_type == "&str" or (
            isinstance(index_type, DynamicArrayType) and index_type.element == "i8"
        )
        view_owner = None
        if base.get("kind") == "var":
            view_owner = base["name"]
        elif base.get("kind") == "call":
            view_owner = base.get("_view_owner")
        if key_is_string:
            self._require_map_index_helper("at")
            self.check_expected(base_type, "&str", "map index", base)
            self.check_expected(index_type, "&str", "map index key", node["index"])
            lowered = {
                "kind": "call",
                "name": "__protea_mod_std__map__at",
                "args": [base, node["index"]],
                "_json_view": True,
            }
            if view_owner is not None:
                lowered["_view_owner"] = view_owner
            return lowered
        if index_type != "i64":
            return None
        if base_is_view:
            if not base.get("_json_view"):
                return None
        elif base_is_string and not base.get("_json_view"):
            if base.get("kind") != "var":
                return None
            info = self.symbols.get(base.get("name"), {})
            if not info.get("json_map"):
                return None
        self._require_map_index_helper("at_index")
        self.check_expected(base_type, "&str", "map array index", base)
        lowered = {
            "kind": "call",
            "name": "__protea_mod_std__map__at_index",
            "args": [base, node["index"]],
            "_json_view": True,
        }
        if view_owner is not None:
            lowered["_view_owner"] = view_owner
        return lowered

    def _check_stmt_types(self, st: dict[str, Any]) -> None:
        try:
            self._check_stmt_types_impl(st)
        except ProteaError as exc:
            exc.add_location(
                path=st.get("_path", self.fn.get("path")),
                line=st.get("_line"),
                col=st.get("_col"),
            )
            raise

    def _check_stmt_types_impl(self, st: dict[str, Any]) -> None:
        kind = st["kind"]
        if kind == "var":
            if st.get("_destructure_type") is not None:
                base_type = self.expr_type(st["_destructure_base"])
                resolved_base = base_type
                if is_ref_type(resolved_base) or is_raw_pointer_type(resolved_base):
                    resolved_base = self.owner.struct_types.get(
                        pointee_type(resolved_base), resolved_base
                    )
                expected = self.owner._resolve_type(st["_destructure_type"])
                if not isinstance(expected, StructType):
                    raise ProteaError(
                        f"function {self.name}: struct pattern requires a named-field type, got {type_name(expected)}"
                    )
                if not isinstance(resolved_base, StructType):
                    raise ProteaError(
                        f"function {self.name}: cannot destructure {type_name(base_type)} as {expected.name}"
                    )
                if resolved_base.name != expected.name:
                    raise ProteaError(
                        f"function {self.name}: cannot destructure {resolved_base.name} with pattern {expected.name}"
                    )
                bound_fields = st["_destructure_fields"]
                for field_name in bound_fields:
                    if resolved_base.field(field_name) is None:
                        raise ProteaError(
                            f"function {self.name}: type {resolved_base.name} has no field {field_name!r}",
                            hint=suggest_name(
                                field_name,
                                [field[0] for field in resolved_base.fields],
                            ),
                        )
                if not st["_destructure_rest"]:
                    missing = [
                        field[0]
                        for field in resolved_base.fields
                        if field[0] not in bound_fields
                    ]
                    if missing:
                        raise ProteaError(
                            f"function {self.name}: struct pattern for {resolved_base.name} is missing field(s): {', '.join(missing)}",
                            hint="bind every field or add '..' to ignore the rest",
                        )
            if st.get("_destructure_array"):
                base_type = self.expr_type(st["_destructure_base"])
                if not isinstance(base_type, ArrayType):
                    raise ProteaError(
                        f"function {self.name}: array destructuring requires a fixed-size array, got {type_name(base_type)}"
                    )
                count = base_type.count
                bindings = st["_destructure_bindings"]
                if st["_destructure_rest"]:
                    if count < bindings:
                        raise ProteaError(
                            f"function {self.name}: array pattern binds {bindings} elements from an array of {count}"
                        )
                elif count != bindings:
                    raise ProteaError(
                        f"function {self.name}: array pattern binds {bindings} elements but the array has {count}",
                        hint="use '..' to ignore the remaining elements",
                    )
            typ, init = st["type"], st["init"]
            if typ == "infer":
                if init is None:
                    raise ProteaError(
                        f"function {self.name}: inferred variable {st['name']} requires an initializer"
                    )
                typ = self.expr_type(init)
                if isinstance(typ, MultiReturnType):
                    raise ProteaError(
                        f"function {self.name}: a multi-ret call must be assigned to two explicit variables"
                    )
                if typ in ("void", "arraylit", "null"):
                    detail = (
                        "null; add an explicit raw-pointer type such as *i64"
                        if typ == "null"
                        else type_name(typ)
                    )
                    raise ProteaError(
                        f"function {self.name}: cannot infer a variable type from {detail}"
                    )
                st["type"] = typ
                self.symbols[st["name"]]["type"] = typ
            self._check_experimental_f16(typ, f"variable {st['name']}")
            if "uninit" in (st.get("attributes") or []):
                if not isinstance(typ, ArrayType):
                    raise ProteaError(
                        f"function {self.name}: attribute @uninit is only valid on fixed-size array variables"
                    )
                if init is not None:
                    raise ProteaError(
                        f"function {self.name}: attribute @uninit cannot be combined with an initializer"
                    )
                if not self._in_unsafe_context():
                    raise ProteaError(
                        f"function {self.name}: @uninit is unsafe because reading an "
                        "element before writing it exposes uninitialized memory; mark the "
                        "function @unsafe or use a zero-initialized array"
                    )
            if isinstance(typ, ArrayType):
                if init is not None:
                    if init.get("kind") == "arraylit":
                        self.check_expected(
                            typ, typ,
                            f"array initializer for {st['name']}", init,
                        )
                    else:
                        # Fixed arrays are value types: initializing one from
                        # another copies all elements, provided the complete
                        # nested shape and leaf type match.
                        self.check_expected(
                            self.expr_type(init), typ,
                            f"initializer for fixed array {st['name']}", init,
                        )
                        if not isinstance(self.expr_type(init), ArrayType):
                            raise ProteaError(
                                f"function {self.name}: fixed array {st['name']} must be initialized with an array literal or another fixed array of type {type_name(typ)}"
                            )
            elif isinstance(typ, DynamicArrayType):
                if init is not None:
                    if init.get("kind") == "arraylit":
                        element = typ.element
                        if (
                            init.get("items")
                            or init.get("repeat_count") is not None
                            or not isinstance(element, StructType)
                        ):
                            raise ProteaError(
                                f"function {self.name}: dynamic array {st['name']} must be initialized with a dynamic-array constructor"
                            )
                        if self.owner.type_needs_drop(element):
                            raise ProteaError(
                                f"function {self.name}: pool arrays cannot store Drop-managed "
                                f"type {element.name}; store plain data fields instead"
                            )
                        init["_type"] = typ
                        init["_pool_new"] = True
                    else:
                        self.check_expected(
                            self.expr_type(init), typ, f"initializer for {st['name']}", init
                        )
            elif isinstance(typ, RangeType):
                if init is not None:
                    if init.get("kind") not in ("range", "var", "call"):
                        raise ProteaError(
                            f"function {self.name}: Range<T> must be initialized from a range expression, another range value, or a call"
                        )
                    self.check_expected(
                        self.expr_type(init), typ, f"initializer for {st['name']}", init
                    )
            elif init is not None:
                self.check_expected(
                    self.expr_type(init), typ, f"initializer for {st['name']}", init
                )
            if (
                typ == "&str"
                and init is not None
                and init.get("kind") == "call"
                and "_view_owner" not in init
            ):
                # A `&str`-returning call borrows one of its text arguments
                # (`s.as_str()`, `s.strip_prefix(...)`, an identity helper).
                # Remember the owner so `_borrow_check` can reject mutating it
                # while the view is used. Map views already carry the field.
                def text_argument_owner(value: Any) -> str | None:
                    if not isinstance(value, dict):
                        return None
                    kind = value.get("kind")
                    if kind == "unary" and value.get("op") in ("&", "&mut"):
                        return text_argument_owner(value.get("value"))
                    if kind == "var":
                        if self._is_text_type(self.expr_type(value)):
                            return value["name"]
                        return None
                    if kind == "call":
                        for argument in value.get("args", []):
                            owner = text_argument_owner(argument)
                            if owner is not None:
                                return owner
                    return None

                for argument in init.get("args", []):
                    owner = text_argument_owner(argument)
                    if owner is not None:
                        init["_view_owner"] = owner
                        break
            if (
                isinstance(typ, DynamicArrayType)
                and typ.element == "i8"
                and init is not None
                and self._is_map_initializer(init)
            ):
                # A map literal/constructor produces JSON text. Remember that
                # so `m[0]` can mean a JSON array element instead of the i8
                # byte that a plain String index yields.
                self.symbols[st["name"]]["json_map"] = True
            # A reference with a 'static lifetime is not tied to a borrow of a
            # local place: it may name a string/byte literal or another value
            # whose storage lives for the whole program.  Such references can
            # therefore be produced by calls and expressions, not only by a
            # direct `&place`/`&mut place`, without creating a tracked loan.
            ref_lifetime = getattr(typ, "lifetime", None)
            if is_ref_type(typ) and ref_lifetime != "static" and (
                init is None
                or init["kind"] != "unary"
                or init["op"] not in ("&", "&mut")
            ) and not (
                init is not None
                and init.get("kind") == "call"
                and init.get("_pool_op") in ("push", "uninit")
            ):
                raise ProteaError(
                    f"function {self.name}: safe reference {st['name']} must be initialized directly from &place or &mut place"
                )
        elif kind == "discard":
            init = st["init"]
            got = self.expr_type(init)
            if isinstance(got, MultiReturnType):
                raise ProteaError(
                    f"function {self.name}: a multi-ret call must be assigned to two explicit variables"
                )
            declared = st.get("type", "infer")
            if declared != "infer":
                self.check_expected(
                    got, declared, "value discarded by let _", init
                )
            st["_type"] = got
        elif kind == "assign":
            if (
                isinstance(st["target"], dict)
                and st["target"].get("kind") == "index"
            ):
                # Assignment writes an element, so keep the underlying i8 byte
                # element (a Python string is immutable and cannot be indexed
                # for assignment, but byte buffers still can).
                st["target"]["_byte_index"] = True
            target_type = self.expr_type(st["target"])
            op = st.get("op", "=")
            if (
                op == "="
                and isinstance(target_type, DynamicArrayType)
                and isinstance(target_type.element, StructType)
                and st["value"].get("kind") == "arraylit"
                and not st["value"].get("items")
                and st["value"].get("repeat_count") is None
            ):
                # `pool = []` replaces a pool-handle binding (including a
                # global) with a fresh reserved pool.
                st["value"]["_type"] = target_type
                st["value"]["_pool_new"] = True
                value_type = target_type
            else:
                value_type = self.expr_type(st["value"])
            if op == "=":
                self.check_expected(value_type, target_type, "assignment", st["value"])
                if (
                    isinstance(target_type, DynamicArrayType)
                    and st["target"].get("kind") != "var"
                ):
                    raise ProteaError(
                        f"function {self.name}: owned dynamic arrays can only be replaced through an owning variable binding"
                    )
            else:
                binary_op = op[:-1]
                if (
                    target_type != value_type
                    and is_numeric(target_type)
                    and can_coerce(value_type, target_type, st["value"])
                    and not isinstance(value_type, (ArrayType, SliceType, StructType, DynamicArrayType))
                ):
                    st["value"]["_coerce_to"] = target_type
                    value_type = target_type
                if (
                    target_type != value_type
                    or not is_numeric(target_type)
                    or binary_op
                    not in ("+", "-", "*", "/", "%", "&", "|", "^", "<<", ">>", ">>>")
                    or (
                        binary_op in ("&", "|", "^", "<<", ">>", ">>>", "%")
                        and not is_integer_type(target_type)
                    )
                ):
                    raise ProteaError(
                        f"function {self.name}: compound assignment {op} requires matching numeric operands"
                    )
                if binary_op in ("/", "%") and _const_int(st["value"]) == 0:
                    raise ProteaError(
                        f"function {self.name}: division or remainder by zero is a compile-time error"
                    )
            if st["target"]["kind"] == "var":
                info = self.lookup(st["target"]["name"])
                if not info.get("reassignable", info.get("mutable", False)):
                    raise ProteaError(
                        f"function {self.name}: cannot assign to immutable binding {st['target']['name']!r}; declare it with var"
                    )
                if is_ref_type(info["type"]):
                    raise ProteaError(
                        f"function {self.name}: reference bindings cannot be reassigned"
                    )
            elif st["target"]["kind"] == "unary" and st["target"]["op"] == "*":
                ref_type = self.expr_type(st["target"]["value"])
                if is_ref_type(ref_type) and not is_mut_ref_type(ref_type):
                    raise ProteaError(
                        f"function {self.name}: cannot write through an immutable reference"
                    )
            elif (
                st["target"]["kind"] == "index"
                and isinstance(self.expr_type(st["target"]["base"]), SliceType)
            ):
                if not self.expr_type(st["target"]["base"]).mutable:
                    raise ProteaError(
                        f"function {self.name}: cannot modify elements of an immutable slice"
                    )
            elif (
                st["target"]["kind"] == "index"
                and st["target"]["base"]["kind"] == "var"
            ):
                base_name = st["target"]["base"]["name"]
                base_info = self.lookup(base_name)
                if (
                    isinstance(base_info["type"], (ArrayType, DynamicArrayType))
                    and not base_info["mutable"]
                ):
                    raise ProteaError(
                        f"function {self.name}: cannot modify elements of immutable array {base_name!r}"
                    )
                if is_ref_type(base_info["type"]) and not is_mut_ref_type(
                    base_info["type"]
                ):
                    raise ProteaError(
                        f"function {self.name}: cannot modify through an immutable reference"
                    )
            elif st["target"]["kind"] == "member":

                def check_member_write(place: dict[str, Any]) -> None:
                    if place.get("kind") == "member":
                        check_member_write(place["base"])
                    elif place.get("kind") == "var":
                        info = self.lookup(place["name"])
                        if is_ref_type(info["type"]):
                            if not is_mut_ref_type(info["type"]):
                                raise ProteaError(
                                    f"function {self.name}: cannot modify through an immutable reference"
                                )
                        elif not info["mutable"]:
                            raise ProteaError(
                                f"function {self.name}: cannot modify a field of immutable binding {place['name']!r}"
                            )
                    elif place.get("kind") == "unary" and place.get("op") == "*":
                        ref_type = self.expr_type(place["value"])
                        if is_ref_type(ref_type) and not is_mut_ref_type(ref_type):
                            raise ProteaError(
                                f"function {self.name}: cannot modify through an immutable reference"
                            )

                check_member_write(st["target"]["base"])
        elif kind == "assign_multi":
            value_type = self.expr_type(st["value"])
            if not isinstance(value_type, MultiReturnType):
                raise ProteaError(
                    f"function {self.name}: multiple assignment requires a function returning multiple values"
                )
            if len(st["targets"]) != len(value_type.items):
                raise ProteaError(
                    f"function {self.name}: multiple assignment has {len(st['targets'])} destinations "
                    f"but the call returns {len(value_type.items)} values"
                )
            seen: set[str] = set()
            for target, result_type in zip(st["targets"], value_type.items, strict=False):
                if target.get("kind") != "var":
                    raise ProteaError(
                        f"function {self.name}: multiple assignment destinations must be local variables or '_' "
                    )
                name = target["name"]
                if name == "_":
                    target["_type"] = result_type
                    continue
                if name in seen:
                    raise ProteaError(
                        f"function {self.name}: duplicate destination {name!r} in multiple assignment"
                    )
                seen.add(name)
                info = self.lookup(name)
                if (
                    not st.get("_destructure_init")
                    and not info.get("reassignable", info.get("mutable", False))
                ):
                    raise ProteaError(
                        f"function {self.name}: cannot assign to immutable binding {name!r}; declare it with var"
                    )
                self.check_expected(
                    result_type, info["type"], f"result assigned to {name}"
                )
                target["_type"] = info["type"]
            if st["value"].get("kind") != "call":
                raise ProteaError(
                    f"function {self.name}: multiple assignment right-hand side must be a function call"
                )
        elif kind == "expr":
            result_type = self.expr_type(st["value"])
            if isinstance(result_type, MultiReturnType):
                raise ProteaError(
                    f"function {self.name}: cannot discard a multi-ret call; assign both results"
                )
        elif kind == "tail":
            values = st.get("values")
            if values is not None:
                declared = self.fn["ret"]
                if not isinstance(declared, MultiReturnType):
                    raise ProteaError(
                        f"function {self.name}: multiple implicit ret values require an explicit multi-value ret signature"
                    )
                if len(values) != len(declared.items):
                    raise ProteaError(
                        f"function {self.name}: expected {len(declared.items)} return values, got {len(values)}"
                    )
                for index, (value, expected) in enumerate(
                    zip(values, declared.items, strict=False), 1
                ):
                    self.check_expected(
                        self.expr_type(value),
                        expected,
                        f"implicit ret value {index} from {self.name}",
                        value,
                    )
                    self._check_reference_escape(value)
            else:
                got = self.expr_type(st["value"])
                is_discarded_void_tail = False
                if self.name == "main" and self.fn["ret"] == "void":
                    if isinstance(got, MultiReturnType):
                        raise ProteaError(
                            "function main: cannot discard a multi-ret call; assign both results"
                        )
                    # A final expression in a void main is evaluated for its side
                    # effects and its value is discarded.
                elif isinstance(self.fn["ret"], MultiReturnType):
                    if got != self.fn["ret"]:
                        raise ProteaError(
                            f"function {self.name}: implicit ret requires {type_name(self.fn['ret'])}, got {type_name(got)}; use `ret value, err;`"
                        )
                else:
                    is_discarded_void_tail = type_name(got) == "void" and type_name(self.fn["ret"]) in ("void", "error?")
                    if not is_discarded_void_tail:
                        self.check_expected(
                            got,
                            self.fn["ret"],
                            f"implicit return from {self.name}",
                            st["value"],
                        )
                if not (self.name == "main" and self.fn["ret"] == "void"):
                    self._check_reference_escape(st["value"])
        elif kind == "ret":
            declared = self.fn["ret"]
            values = st.get("values")
            if values is None:
                value = st.get("value")
                if value is None:
                    if declared != "void":
                        raise ProteaError(
                            f"function {self.name}: ret value of type {type_name(declared)} is required"
                        )
                else:
                    got = self.expr_type(value)
                    is_discarded_main_return = (
                        self.name == "main" and declared == "void"
                    )
                    if is_discarded_main_return:
                        if isinstance(got, MultiReturnType):
                            raise ProteaError(
                                "function main: cannot discard a multi-ret call; assign both results"
                            )
                    elif isinstance(declared, MultiReturnType):
                        if got != declared:
                            raise ProteaError(
                                f"function {self.name}: returning one expression requires a {type_name(declared)} function call"
                            )
                    else:
                        self.check_expected(
                            got, declared, f"return from {self.name}", value
                        )
                    if not is_discarded_main_return:
                        self._check_reference_escape(value)
            else:
                if not isinstance(declared, MultiReturnType):
                    raise ProteaError(
                        f"function {self.name}: multiple ret values require an explicit multi-value ret signature"
                    )
                if len(values) != len(declared.items):
                    raise ProteaError(
                        f"function {self.name}: expected {len(declared.items)} return values, got {len(values)}"
                    )
                for index, (value, expected) in enumerate(
                    zip(values, declared.items, strict=False), 1
                ):
                    self.check_expected(
                        self.expr_type(value),
                        expected,
                        f"ret value {index} from {self.name}",
                        value,
                    )
                    self._check_reference_escape(value)
        elif kind == "if":
            if self.expr_type(st["cond"]) != "bool":
                raise ProteaError(f"function {self.name}: if condition must be bool")
            for child in st["yes"] + st["no"]:
                self._check_stmt_types(child)
        elif kind == "while":
            if self.expr_type(st["cond"]) != "bool":
                raise ProteaError(f"function {self.name}: while condition must be bool")
            self.loop_depth += 1
            self.loop_labels.append(st.get("label"))
            try:
                for child in st["body"]:
                    self._check_stmt_types(child)
            finally:
                self.loop_labels.pop()
                self.loop_depth -= 1
        elif kind == "for":
            header_names = {
                item["name"]
                for item in st.get("init", [])
                if item["kind"] == "var" and item.get("loop_header")
            }
            previous_active = set(self.active_loop_headers)
            self.active_loop_headers.update(header_names)
            try:
                for item in st.get("init", []):
                    self._check_stmt_types(item)
                if self.expr_type(st["cond"]) != "bool":
                    raise ProteaError(
                        f"function {self.name}: for-loop condition must be bool"
                    )
                for item in st.get("post", []):
                    self._check_stmt_types(item)
                self.loop_depth += 1
                self.loop_labels.append(st.get("label"))
                try:
                    for child in st["body"]:
                        self._check_stmt_types(child)
                finally:
                    self.loop_labels.pop()
                    self.loop_depth -= 1
            finally:
                self.active_loop_headers = previous_active
        elif kind == "for_in":
            iterable_type = self.expr_type(st["iterable"])
            if isinstance(iterable_type, RangeType):
                if st.get("user_index"):
                    raise ProteaError(
                        f"function {self.name}: indexed for-in requires an array or slice; ranges already yield their value"
                    )
                st["_range_type"] = iterable_type
                st["_element_type"] = iterable_type.element
                if not st.get("discard"):
                    self.symbols[st["name"]]["type"] = iterable_type.element
            elif isinstance(iterable_type, (ArrayType, DynamicArrayType, SliceType)):
                if st["iterable"].get("kind") != "var":
                    raise ProteaError(
                        f"function {self.name}: array/slice for-in currently requires a named value"
                    )
                st["_element_type"] = iterable_type.element
                if not st.get("discard"):
                    self.symbols[st["name"]]["type"] = iterable_type.element
                if st.get("user_index"):
                    self.symbols[st["index_name"]]["type"] = "i64"
            else:
                raise ProteaError(
                    f"function {self.name}: for-in requires an array, slice, or integer range"
                )
            self.loop_depth += 1
            self.loop_labels.append(st.get("label"))
            try:
                for child in st["body"]:
                    self._check_stmt_types(child)
            finally:
                self.loop_labels.pop()
                self.loop_depth -= 1
        elif kind in ("break", "skip"):
            if not self.loop_labels:
                raise ProteaError(
                    f"function {self.name}: {kind} is only valid inside a loop"
                )
            label = st.get("label")
            if label is not None and label not in self.loop_labels:
                raise ProteaError(
                    f"function {self.name}: unknown loop label '{label}'"
                )
        elif kind == "block":
            was_unsafe = bool(st.get("unsafe"))
            if was_unsafe:
                self._unsafe_depth += 1
            try:
                for child in st["body"]:
                    self._check_stmt_types(child)
            finally:
                if was_unsafe:
                    self._unsafe_depth -= 1

    def _read_expr(self, node: dict[str, Any], initialized: set[str]) -> None:
        kind = node["kind"]
        if kind == "var":
            if "_enum_value" in node:
                return
            name = node["name"]
            if self.symbols.get(name, {}).get("external_global"):
                return
            if name not in initialized:
                raise ProteaError(
                    f"function {self.name}: variable {name!r} may be read before it is initialized"
                )
        elif kind in ("unary", "cast"):
            self._read_expr(node["value"], initialized)
        elif kind == "range":
            self._read_expr(node["start"], initialized)
            self._read_expr(node["end"], initialized)
        elif kind == "postfix":
            self._read_expr(node["target"], initialized)
        elif kind == "if_expr":
            self._read_expr(node["cond"], initialized)
            for branch in (node["yes"], node["no"]):
                for st in branch:
                    if st["kind"] == "tail":
                        if st.get("values") is not None:
                            for value in st["values"]:
                                self._read_expr(value, initialized)
                        else:
                            self._read_expr(st["value"], initialized)
                    else:
                        self._read_stmt_reads(st, initialized)
        elif kind == "match":
            self._read_expr(node["value"], initialized)
            for arm in node["arms"]:
                arm_state = set(initialized)
                if arm.get("_binding"):
                    arm_state.add(arm["_binding"])
                if arm.get("guard") is not None:
                    self._read_expr(arm["guard"], arm_state)
                if arm.get("block") is not None:
                    arm_state, _ = self._definite_init_block(arm["block"], arm_state)
                else:
                    self._read_expr(arm["value"], arm_state)
        elif kind == "compare_chain":
            for operand in node["operands"]:
                self._read_expr(operand, initialized)
        elif kind == "binary":
            self._read_expr(node["left"], initialized)
            if (
                node["op"] in ("&&", "and")
                and node["left"].get("kind") == "bool"
                and not node["left"]["value"]
            ):
                return
            if (
                node["op"] in ("||", "or")
                and node["left"].get("kind") == "bool"
                and node["left"]["value"]
            ):
                return
            self._read_expr(node["right"], initialized)
        elif kind == "call":
            for arg in node["args"]:
                self._read_expr(arg, initialized)
        elif kind == "index":
            self._read_expr(node["base"], initialized)
            self._read_expr(node["index"], initialized)
        elif kind == "member":
            self._read_expr(node["base"], initialized)
        elif kind == "struct_lit":
            for _name, value in node["fields"]:
                self._read_expr(value, initialized)
        elif kind == "tuple_lit":
            for item in node.get("items", []):
                self._read_expr(item, initialized)
        elif kind == "arraylit":
            for item in node["items"]:
                self._read_expr(item, initialized)

    def _read_stmt_reads(self, st: dict[str, Any], initialized: set[str]) -> None:
        kind = st["kind"]
        if kind == "var" and st.get("init") is not None:
            self._read_expr(st["init"], initialized)
        elif kind == "assign":
            if st.get("op", "=") != "=" or st["target"].get("kind") != "var":
                self._read_expr(st["target"], initialized)
            self._read_expr(st["value"], initialized)
        elif kind == "discard":
            self._read_expr(st["init"], initialized)
        elif kind in ("assign_multi", "expr", "tail"):
            if st.get("values") is not None:
                for value in st["values"]:
                    self._read_expr(value, initialized)
            else:
                self._read_expr(st["value"], initialized)
        elif kind == "ret":
            if st.get("values") is not None:
                for value in st["values"]:
                    self._read_expr(value, initialized)
            elif st.get("value") is not None:
                self._read_expr(st["value"], initialized)
        elif kind == "if":
            self._read_expr(st["cond"], initialized)
        elif kind in ("while", "for"):
            if st.get("cond") is not None:
                self._read_expr(st["cond"], initialized)
        elif kind == "for_in":
            self._read_expr(st["iterable"], initialized)

    def _definite_init_block(
        self, statements: list[dict[str, Any]], initialized: set[str]
    ) -> tuple[set[str], bool]:
        state = set(initialized)
        reachable = True
        for st in statements:
            if not reachable:
                break
            kind = st["kind"]
            if kind == "var":
                init = st["init"]
                if init is not None:
                    if isinstance(st["type"], ArrayType) and init.get("kind") == "arraylit":
                        for item in init["items"]:
                            self._read_expr(item, state)
                    else:
                        self._read_expr(init, state)
                    state.add(st["name"])
                elif isinstance(st["type"], ArrayType):
                    state.add(
                        st["name"]
                    )  # Arrays without an initializer are zero-filled.
            elif kind == "assign":
                target = st["target"]
                if target["kind"] == "var":
                    if st.get("op", "=") != "=":
                        self._read_expr(target, state)
                    self._read_expr(st["value"], state)
                    state.add(target["name"])
                else:
                    if target["kind"] == "index":
                        self._read_expr(target["base"], state)
                        self._read_expr(target["index"], state)
                    elif target["kind"] == "unary":
                        self._read_expr(target["value"], state)
                    self._read_expr(st["value"], state)
            elif kind == "assign_multi":
                self._read_expr(st["value"], state)
                for target in st["targets"]:
                    if target["name"] != "_":
                        state.add(target["name"])
            elif kind == "expr":
                self._read_expr(st["value"], state)
            elif kind == "discard":
                self._read_expr(st["init"], state)
            elif kind == "tail":
                if st.get("values") is not None:
                    for value in st["values"]:
                        self._read_expr(value, state)
                else:
                    self._read_expr(st["value"], state)
                reachable = False
            elif kind == "ret":
                if st.get("values") is not None:
                    for value in st["values"]:
                        self._read_expr(value, state)
                elif st.get("value") is not None:
                    self._read_expr(st["value"], state)
                reachable = False
            elif kind == "if":
                self._read_expr(st["cond"], state)
                known = _const_bool(st["cond"])
                if known is not None:
                    chosen = st["yes"] if known else st["no"]
                    state, reachable = self._definite_init_block(chosen, state)
                else:
                    yes_state, yes_reachable = self._definite_init_block(
                        st["yes"], set(state)
                    )
                    no_state, no_reachable = self._definite_init_block(
                        st["no"], set(state)
                    )
                    if yes_reachable and no_reachable:
                        state = yes_state & no_state
                    elif yes_reachable:
                        state = yes_state
                    elif no_reachable:
                        state = no_state
                    else:
                        reachable = False
            elif kind == "while":
                self._read_expr(st["cond"], state)
                known = _const_bool(st["cond"])
                if known is not False:
                    self._definite_init_block(st["body"], set(state))
                if known is True:
                    reachable = False
            elif kind == "for":
                for item in st.get("init", []):
                    state, _ = self._definite_init_block([item], state)
                self._read_expr(st["cond"], state)
                body_state, _ = self._definite_init_block(st["body"], set(state))
                post_state = set(body_state)
                for item in st.get("post", []):
                    post_state, _ = self._definite_init_block([item], post_state)
            elif kind == "for_in":
                self._read_expr(st["iterable"], state)
                body_state = set(state)
                if not st.get("discard"):
                    body_state.add(st["name"])
                if st.get("user_index"):
                    body_state.add(st["index_name"])
                self._definite_init_block(st["body"], body_state)
            elif kind in ("break", "skip"):
                pass
            elif kind == "block":
                state, reachable = self._definite_init_block(st["body"], state)
        return state, reachable

    def _check_reference_escape(self, value: dict[str, Any]) -> None:
        if isinstance(self.fn["ret"], SliceType):
            if value.get("kind") == "var":
                info = self.symbols.get(value["name"])
                if (
                    info is not None
                    and info.get("param")
                    and isinstance(info["type"], SliceType)
                ):
                    return
            raise ProteaError(
                f"function {self.name}: a returned slice must come from a slice parameter; "
                "a view of a local array would outlive its storage"
            )
        if not is_ref_type(self.fn["ret"]):
            return
        # Returning `&local` (including an address of a parameter's stack slot) is
        # never valid. Returning an existing reference parameter is a safe passthrough.
        if value.get("kind") == "unary" and value.get("op") in ("&", "&mut"):
            root = self._borrow_root(value["value"])
            place = root or "temporary"
            raise ProteaError(
                f"function {self.name}: cannot ret a reference created from {place!r}; ret a reference parameter instead"
            )
        if value.get("kind") == "var":
            name = value["name"]
            info = self.symbols.get(name)
            if info and info["param"] and is_ref_type(info["type"]):
                return
            if info and not info["param"]:
                raise ProteaError(
                    f"function {self.name}: returning a reference to local binding {name!r} would outlive its stack storage"
                )
        raise ProteaError(
            f"function {self.name}: reference ret must ret an existing reference parameter"
        )

    def _ownership_check(self) -> None:
        """Check move-only ownership for arrays and Drop-bearing structs.

        Reads borrow resources; local initialization, assignment, by-value array
        calls, and returns transfer ownership. Drop-bearing structs are movable
        between local bindings, but remain reference-passed at function boundaries.
        """

        def is_owned_type(typ: Any) -> bool:
            return (
                isinstance(typ, DynamicArrayType) and not is_str_type(typ.element)
            ) or self.owner.type_needs_drop(typ)

        owned = {
            name
            for name, info in self.symbols.items()
            if is_owned_type(info.get("type"))
        }
        # Even a function with no owned local handles must be checked when it
        # returns an owning array: returning `*borrowed_ref` would otherwise
        # turn a borrowed pointer into an owning handle and cause a dangling
        # reference or double free in the caller.
        has_resource_borrow = any(
            is_ref_type(info.get("type"))
            and is_owned_type(
                self.owner._resolve_type(
                    pointee_type(info["type"]), self.fn.get("method_owner")
                )
            )
            for info in self.symbols.values()
        )
        if (
            not owned
            and not has_resource_borrow
            and not is_owned_type(self.fn.get("ret"))
        ):
            return

        unavailable: set[str] = {
            name
            for name in owned
            if not self.symbols[name].get("param")
            and not self.symbols[name].get("external_global")
        }

        def require_available(node: dict[str, Any], state: set[str]) -> str | None:
            name = node.get("name")
            if name not in owned:
                return None
            if name in state:
                typ = self.symbols[name].get("type")
                noun = (
                    "dynamic array"
                    if isinstance(typ, DynamicArrayType)
                    else "Drop-managed value"
                )
                raise ProteaError(
                    f"function {self.name}: use of {noun} {name!r} after it was moved or freed"
                )
            return name

        def borrowed_pool_param(typ: Any) -> bool:
            # A grow-only pool of named-field values is shared by handle: the
            # callee may push into it, but it never takes ownership or frees
            # it. This is what lets recursive builders pass one pool around.
            return (
                isinstance(typ, DynamicArrayType)
                and isinstance(typ.element, StructType)
                and typ.growth == "grow"
            )

        def call_consumes(node: dict[str, Any]) -> set[int]:
            if node.get("_method"):
                # Array methods borrow their receiver, except free(), which
                # consumes the handle and ends its ownership.
                return {0} if node.get("_method_name") == "free" else set()
            if node.get("_native_lowering") == "display":
                return set()
            if node.get("_indirect"):
                function_type = node.get("_function_type")
                params = getattr(function_type, "params", ())
                return {
                    i
                    for i, typ in enumerate(params)
                    if (
                        isinstance(typ, DynamicArrayType)
                        and not is_str_type(typ.element)
                        and not borrowed_pool_param(typ)
                    )
                    or (isinstance(typ, StructType) and self.owner.type_needs_drop(typ))
                }
            signature = self.owner.functions.get(node.get("name"))
            if signature is not None:
                return {
                    i
                    for i, (_param, typ) in enumerate(signature.get("params", []))
                    if isinstance(typ, DynamicArrayType)
                    and not borrowed_pool_param(typ)
                }
            signature = self.owner.externs.get(node.get("name"))
            if signature is not None:
                dynamic_positions = {
                    i
                    for i, (_param, typ) in enumerate(signature.get("params", []))
                    if isinstance(typ, DynamicArrayType)
                    and not is_str_type(typ.element)
                }
                if dynamic_positions:
                    link_name = signature.get("link_name", node.get("name", ""))
                    # The bundled low-level array ABI is a trusted borrowing
                    # interface. Its free primitive consumes the owning handle;
                    # other array_* routines borrow it (mutating functions are
                    # additionally checked below by the borrow checker).
                    if link_name == "array_free":
                        return dynamic_positions
                    if _is_array_runtime_symbol(link_name):
                        return set()
                    raise ProteaError(
                        f"function {self.name}: extern function {node['name']} cannot take ownership of a dynamic array implicitly; "
                        "use a reference parameter or a safe Array method"
                    )
            return set()

        def visit_expr(node: Any, state: set[str], *, consume: bool = False) -> None:
            if not isinstance(node, dict) or "kind" not in node:
                return
            kind = node["kind"]
            if kind == "var":
                name = require_available(node, state)
                if name is not None and consume:
                    node["_move_out"] = True
                    state.add(name)
                return
            if kind == "call":
                consumed = call_consumes(node)
                for index, arg in enumerate(node.get("args", [])):
                    visit_expr(arg, state, consume=index in consumed)
                return
            if kind in ("struct_lit", "tuple_lit"):
                struct_type = self.expr_type(node)
                if not isinstance(struct_type, StructType):
                    raise ProteaError(
                        f"function {self.name}: internal error: type literal has a non-record type"
                    )
                for (_field_name, field_type, _offset), value in zip(
                    struct_type.fields, node.get("_field_values", []), strict=False
                ):
                    # Constructing an owning struct transfers each owning
                    # field into the new value. Scalar fields remain ordinary
                    # copies; dynamic arrays and Drop-managed nested structs
                    # become owned by the containing struct.
                    visit_expr(value, state, consume=is_owned_type(field_type))
                return
            if kind == "member":
                member_type = self.expr_type(node)
                if consume and is_owned_type(member_type):
                    raise ProteaError(
                        f"function {self.name}: moving a Drop-managed field out of its type is not supported yet"
                    )
                visit_expr(node.get("base"), state)
                return
            if kind == "unary":
                # Dereferencing a borrowed array handle does not transfer its
                # ownership. Reject attempts to consume it by value (including
                # returning it, passing it to an owning parameter, or freeing
                # it through the reference); callers must clone explicitly.
                consumed_type = self.expr_type(node)
                if consume and isinstance(consumed_type, DynamicArrayType):
                    raise ProteaError(
                        f"function {self.name}: cannot transfer a borrowed dynamic array; use clone() to create an owner"
                    )
                if consume and self.owner.type_needs_drop(consumed_type):
                    raise ProteaError(
                        f"function {self.name}: cannot transfer a borrowed Drop-managed value; move an owning local binding instead"
                    )
                # Creating/dereferencing a reference otherwise borrows its place.
                visit_expr(node.get("value"), state)
                return
            if kind in ("int", "float", "bool", "char", "string", "null", "fn_ref"):
                return
            if kind == "if_expr":
                visit_expr(node.get("cond"), state)
                known_condition = _const_bool(node.get("cond", {}))
                branches = (
                    [node.get("yes", [])]
                    if known_condition is True
                    else [node.get("no", [])]
                    if known_condition is False
                    else [node.get("yes", []), node.get("no", [])]
                )
                branch_states: list[set[str]] = []
                for branch in branches:
                    if not branch or branch[-1].get("kind") != "tail":
                        raise ProteaError(
                            f"function {self.name}: malformed ownership-bearing if expression"
                        )
                    branch_state, branch_reachable = visit_block(
                        branch[:-1], set(state)
                    )
                    if branch_reachable:
                        tail = branch[-1]
                        if tail.get("values") is not None:
                            for value in tail["values"]:
                                visit_expr(value, branch_state)
                        else:
                            visit_expr(tail["value"], branch_state, consume=consume)
                        branch_states.append(branch_state)
                if branch_states:
                    state.update(join_states(*branch_states))
                return
            if kind == "match":
                visit_expr(node.get("value"), state)
                arm_states: list[set[str]] = []
                for arm in node.get("arms", []):
                    arm_state = set(state)
                    if arm.get("guard") is not None:
                        visit_expr(arm["guard"], arm_state)
                    visit_expr(arm.get("value"), arm_state, consume=consume)
                    arm_states.append(arm_state)
                if arm_states:
                    state.update(join_states(*arm_states))
                return
            for key, value in node.items():
                if key.startswith("_") or key in ("name", "type", "op", "inclusive"):
                    continue
                if isinstance(value, dict):
                    visit_expr(value, state)
                elif isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict) and "kind" in item:
                            visit_expr(item, state)
                        elif isinstance(item, tuple):
                            for part in item:
                                if isinstance(part, dict) and "kind" in part:
                                    visit_expr(part, state)

        def join_states(*states: set[str]) -> set[str]:
            result: set[str] = set()
            for state in states:
                result |= state
            return result

        def mutates_owner_in_block(
            items: list[dict[str, Any]], owner_name: str
        ) -> bool:
            def inspect(value: Any) -> bool:
                if isinstance(value, dict):
                    if value.get("kind") == "assign":
                        target = value.get("target", {})
                        if (
                            target.get("kind") == "var"
                            and target.get("name") == owner_name
                        ):
                            return True
                        if (
                            target.get("kind") == "index"
                            and target.get("base", {}).get("kind") == "var"
                            and target["base"].get("name") == owner_name
                        ):
                            return True
                    if (
                        value.get("kind") == "unary"
                        and value.get("op") == "&mut"
                        and self._borrow_root(value.get("value", {})) == owner_name
                    ):
                        # A mutable alias created in the loop body could mutate
                        # the iterated storage through another call.
                        return True
                    if value.get("kind") == "call" and value.get("args"):
                        target = value["args"][0]
                        target_name = (
                            target.get("name") if target.get("kind") == "var" else None
                        )
                        external = self.owner.externs.get(value.get("name"), {})
                        link_name = external.get("link_name", value.get("name", ""))
                        native_spec = self.owner.native_call_specs.get(
                            value.get("name"), {}
                        )
                        mutating = native_spec.get(
                            "mutates_first_arg"
                        ) or _is_array_mutating_symbol(link_name)
                        if mutating and target_name == owner_name:
                            return True
                        if (
                            value.get("_method_name") == "free"
                            and target_name == owner_name
                        ):
                            return True
                    return any(
                        inspect(child)
                        for key, child in value.items()
                        if not key.startswith("_")
                    )
                if isinstance(value, (list, tuple)):
                    return any(inspect(child) for child in value)
                return False

            return inspect(items)

        loop_depth = 0

        def visit_block(
            items: list[dict[str, Any]], state: set[str]
        ) -> tuple[set[str], bool]:
            nonlocal loop_depth
            state = set(state)
            reachable = True
            for st in items:
                if not reachable:
                    break
                kind = st["kind"]
                if kind == "var":
                    init = st.get("init")
                    name = st["name"]
                    if init is not None:
                        visit_expr(init, state, consume=is_owned_type(st.get("type")))
                    if name in owned:
                        if init is None:
                            state.add(name)
                        else:
                            state.discard(name)
                elif kind == "assign":
                    target = st["target"]
                    value = st["value"]
                    target_name = (
                        target.get("name") if target.get("kind") == "var" else None
                    )
                    target_owned = target_name in owned
                    target_type = self.expr_type(target)
                    if is_owned_type(target_type) and not target_owned:
                        noun = (
                            "dynamic array"
                            if isinstance(target_type, DynamicArrayType)
                            else "Drop-managed type"
                        )
                        raise ProteaError(
                            f"function {self.name}: replacing an owning {noun} through a reference or indirect place is not supported yet"
                        )
                    if (
                        target_owned
                        and isinstance(target_type, StructType)
                        and st.get("value", {}).get("kind") != "var"
                    ):
                        raise ProteaError(
                            f"function {self.name}: a Drop-managed type can only be replaced by moving another local binding"
                        )
                    visit_expr(value, state, consume=target_owned)
                    if target_owned:
                        state.discard(target_name)
                    else:
                        visit_expr(target, state)
                elif kind == "assign_multi":
                    value_type = self.expr_type(st["value"])
                    if isinstance(value_type, MultiReturnType) and any(
                        isinstance(item, DynamicArrayType) for item in value_type.items
                    ):
                        raise ProteaError(
                            f"function {self.name}: multi-ret ownership transfers are not supported; ret one owned value at a time"
                        )
                    visit_expr(st["value"], state)
                elif kind == "discard":
                    visit_expr(st["init"], state)
                elif kind in ("expr",):
                    visit_expr(st["value"], state)
                elif kind in ("tail", "ret"):
                    if kind == "tail":
                        if st.get("values") is not None:
                            for value in st["values"]:
                                visit_expr(value, state)
                        else:
                            value = st["value"]
                            visit_expr(
                                value, state, consume=is_owned_type(self.fn.get("ret"))
                            )
                    else:
                        values = st.get("values")
                        if values is not None:
                            if any(
                                isinstance(self.expr_type(value), DynamicArrayType)
                                for value in values
                            ):
                                raise ProteaError(
                                    f"function {self.name}: multi-ret ownership transfers are not supported; ret one owned value at a time"
                                )
                            for value in values:
                                visit_expr(value, state)
                        elif st.get("value") is not None:
                            value = st["value"]
                            visit_expr(
                                value, state, consume=is_owned_type(self.fn.get("ret"))
                            )
                    reachable = False
                elif kind == "if":
                    visit_expr(st["cond"], state)
                    known = _const_bool(st["cond"])
                    if known is True:
                        state, reachable = visit_block(st["yes"], state)
                    elif known is False:
                        state, reachable = visit_block(st["no"], state)
                    else:
                        yes_state, yes_reachable = visit_block(st["yes"], set(state))
                        no_state, no_reachable = visit_block(st["no"], set(state))
                        if yes_reachable and no_reachable:
                            state = join_states(yes_state, no_state)
                        elif yes_reachable:
                            state = yes_state
                        elif no_reachable:
                            state = no_state
                            reachable = True
                        else:
                            state = join_states(yes_state, no_state)
                            reachable = False
                elif kind in ("while", "for"):
                    loop_state = set(state)
                    if kind == "for":
                        for item in st.get("init", []):
                            loop_state, loop_reachable = visit_block([item], loop_state)
                            if not loop_reachable:
                                break
                    entry_state = set(loop_state)
                    # Iterate the abstract state to a fixed point. This catches
                    # a move on iteration one followed by a use on iteration two.
                    body_state = set(entry_state)
                    for _ in range(max(2, len(owned) + 2)):
                        iteration = set(body_state)
                        if st.get("cond") is not None:
                            visit_expr(st["cond"], iteration)
                        loop_depth += 1
                        try:
                            iteration, _body_reachable = visit_block(
                                st["body"], iteration
                            )
                        finally:
                            loop_depth -= 1
                        if kind == "for":
                            loop_depth += 1
                            try:
                                iteration, _ = visit_block(
                                    st.get("post", []), iteration
                                )
                            finally:
                                loop_depth -= 1
                        merged = join_states(entry_state, iteration)
                        if merged == body_state:
                            break
                        body_state = merged
                    state = join_states(entry_state, body_state)
                elif kind == "for_in":
                    visit_expr(st["iterable"], state)
                    iterable_name = (
                        st["iterable"].get("name")
                        if st["iterable"].get("kind") == "var"
                        else None
                    )
                    entry_state = set(state)
                    body_state = set(entry_state)
                    for _ in range(max(2, len(owned) + 2)):
                        loop_depth += 1
                        try:
                            body_state, _ = visit_block(st["body"], set(body_state))
                        finally:
                            loop_depth -= 1
                        if body_state == entry_state:
                            break
                        merged = join_states(entry_state, body_state)
                        if merged == body_state:
                            break
                        body_state = merged
                    if iterable_name in owned:
                        if iterable_name in body_state:
                            raise ProteaError(
                                f"function {self.name}: cannot move or free array {iterable_name!r} while iterating over it"
                            )
                        if mutates_owner_in_block(st["body"], iterable_name):
                            raise ProteaError(
                                f"function {self.name}: cannot mutate array {iterable_name!r} while iterating over it"
                            )
                    state = join_states(entry_state, body_state)
                elif kind == "block":
                    state, reachable = visit_block(st["body"], state)
                elif kind in ("break", "skip"):
                    pass
            return state, reachable

        visit_block(self.fn["body"], unavailable)

    def _resource_scope_check(self) -> None:
        """Annotate destructible locals and constrain resources/borrows to scopes.

        The backend emits deterministic cleanup at lexical scope boundaries.
        Owner handles and references therefore may not escape nested regions.
        """

        def is_resource_type(typ: Any) -> bool:
            return (
                isinstance(typ, DynamicArrayType) and not is_str_type(typ.element)
            ) or self.owner.type_needs_drop(typ)

        def annotate_and_collect(
            items: list[dict[str, Any]],
        ) -> tuple[set[str], set[str]]:
            resources: set[str] = set()
            references: set[str] = set()

            def walk(block: list[dict[str, Any]]) -> None:
                for statement in block:
                    if statement.get("kind") == "var":
                        typ = statement.get("type")
                        if is_resource_type(typ):
                            resources.add(statement["name"])
                        if self.owner.type_needs_drop(typ):
                            # Preserve construction through all optimizer levels:
                            # even an unread binding has an observable destructor.
                            statement["_needs_drop"] = True
                        if is_ref_type(typ):
                            references.add(statement["name"])
                    kind = statement.get("kind")
                    if kind == "if":
                        walk(statement.get("yes", []))
                        walk(statement.get("no", []))
                    elif kind in ("while", "for", "for_in", "block"):
                        if kind == "for":
                            walk(statement.get("init", []))
                        walk(statement.get("body", []))
                        if kind == "for":
                            walk(statement.get("post", []))

            walk(items)
            return resources, references

        # Top-level function locals also need the marker; only nested scopes are
        # cleanup boundaries, but function-exit Drop is just as observable.
        annotate_and_collect(self.fn.get("body", []))

        def check(items: list[dict[str, Any]]) -> None:
            # Computing the union of every later sibling for each statement is
            # quadratic in both statements and AST nodes. Large generated
            # functions (hundreds of statements in one block) spent most of
            # compilation there. Count all names once, then subtract each
            # statement as the forward walk reaches it.
            statement_names = [_names_used(statement) for statement in items]
            remaining: dict[str, int] = {}
            for names in statement_names:
                for name in names:
                    remaining[name] = remaining.get(name, 0) + 1

            def escaping(names: set[str]) -> set[str]:
                return {name for name in names if remaining.get(name, 0) > 0}

            for index, statement in enumerate(items):
                for name in statement_names[index]:
                    count = remaining.get(name, 0) - 1
                    if count > 0:
                        remaining[name] = count
                    else:
                        remaining.pop(name, None)
                kind = statement.get("kind")
                regions: list[tuple[str, list[dict[str, Any]]]] = []
                if kind == "if":
                    regions.extend(
                        (
                            ("if branch", statement.get("yes", [])),
                            ("if branch", statement.get("no", [])),
                        )
                    )
                elif kind in ("while", "for", "for_in"):
                    regions.append(("loop body", statement.get("body", [])))
                    if kind == "for":
                        init_resources, init_refs = annotate_and_collect(
                            statement.get("init", [])
                        )
                        body_uses = set().union(
                            *(_names_used(item) for item in statement.get("body", [])),
                            *(_names_used(item) for item in statement.get("post", [])),
                        )
                        escaping_init = escaping(init_resources)
                        if escaping_init:
                            name = sorted(escaping_init)[0]
                            raise ProteaError(
                                f"function {self.name}: owning resource {name!r} declared in a for initializer cannot be used after the loop"
                            )
                        escaping_refs = escaping(init_refs)
                        if escaping_refs:
                            name = sorted(escaping_refs)[0]
                            raise ProteaError(
                                f"function {self.name}: borrowed reference {name!r} cannot outlive its for initializer scope"
                            )
                        # Initializer resources/references remain valid across the
                        # condition, body and post clauses of this loop.
                        if init_resources & body_uses or init_refs & body_uses:
                            pass
                elif kind == "block":
                    regions.append(("block", statement.get("body", [])))

                for region_name, region in regions:
                    scoped_resources, scoped_refs = annotate_and_collect(region)
                    escaping_resources = escaping(scoped_resources)
                    if escaping_resources:
                        name = sorted(escaping_resources)[0]
                        raise ProteaError(
                            f"function {self.name}: owning resource {name!r} declared in a {region_name} cannot be used after that scope"
                        )
                    escaping_refs = escaping(scoped_refs)
                    if escaping_refs:
                        name = sorted(escaping_refs)[0]
                        raise ProteaError(
                            f"function {self.name}: borrowed reference {name!r} cannot outlive its {region_name}"
                        )
                    check(region)

        check(self.fn.get("body", []))

    def _borrow_check(self) -> None:
        # This first borrow checker deliberately supports direct local bindings such as
        # `let r: &mut i64 = &mut value;`. Raw pointers (`*T`, `&raw`) stay unchecked.
        flat: list[dict[str, Any]] = []

        def flatten(items: list[dict[str, Any]]) -> None:
            for st in items:
                flat.append(st)
                if st["kind"] == "if":
                    flatten(st["yes"])
                    flatten(st["no"])
                elif st["kind"] in ("while", "block", "for", "for_in"):
                    if st["kind"] == "for":
                        flatten(st.get("init", []))
                    flatten(st["body"])
                    if st["kind"] == "for":
                        flatten(st.get("post", []))

        flatten(self.fn["body"])

        decls: dict[
            str, tuple[int, str, bool, str | None, tuple[str, tuple[tuple[str, str], ...]]]
        ] = {}
        for idx, st in enumerate(flat):
            if (
                st["kind"] == "var"
                and st["type"] == "&str"
                and st.get("init") is not None
            ):
                # `&str` is not a general reference type, but a view is still a
                # loan of the text it points into: mutating or freeing that
                # owner while the view is live would leave it stale. Track it
                # with no runtime cost.
                init = st["init"]
                owner = init.get("_view_owner") if init.get("kind") == "call" else None
                if owner is None and init.get("kind") == "var":
                    source_name = init["name"]
                    if source_name in decls:
                        owner = decls[source_name][1]
                    elif self._is_text_type(self.lookup(source_name)["type"]):
                        owner = source_name
                if owner is not None:
                    decls[st["name"]] = (idx, owner, False, None, (owner, ()))
                    continue
            if st["kind"] == "var" and isinstance(st["type"], SliceType):
                # A slice is a borrowed (pointer, length) view. Track its loan
                # like a reference so growing or freeing the owner while the
                # view is still live is rejected instead of dangling. This is
                # a purely static analysis: generated code is unchanged.
                init = st.get("init")
                source_owner: str | None = None
                source_mutable = False
                source_place: tuple[str, tuple[tuple[str, str], ...]] | None = None
                if isinstance(init, dict):
                    if init.get("kind") == "call" and init.get("_slice_from_array"):
                        args = init.get("args", [])
                        if args:
                            argument = args[0]
                            if (
                                argument.get("kind") == "unary"
                                and argument.get("op") in ("&", "&mut")
                            ):
                                source_mutable = argument["op"] == "&mut"
                                target = argument.get("value", {})
                                if target.get("kind") == "var" and target["name"] in decls:
                                    record = decls[target["name"]]
                                    source_owner = record[1]
                                    source_place = record[4]
                                else:
                                    source_place = self._borrow_place(target)
                                    if source_place is not None:
                                        source_owner = source_place[0]
                            elif argument.get("kind") == "var":
                                name = argument["name"]
                                if name in decls:
                                    record = decls[name]
                                    source_owner = record[1]
                                    source_mutable = record[2]
                                    source_place = record[4]
                                else:
                                    info = self.symbols.get(name, {})
                                    if is_ref_type(info.get("type")):
                                        source_owner = f"@reference:{name}"
                                        source_mutable = is_mut_ref_type(info.get("type"))
                                        source_place = (source_owner, ())
                    elif init.get("kind") == "slice_expr":
                        target = init.get("base", {})
                        if target.get("kind") == "var" and target["name"] in decls:
                            record = decls[target["name"]]
                            source_owner = record[1]
                            source_place = record[4]
                        else:
                            source_place = self._borrow_place(target)
                            if source_place is not None:
                                source_owner = source_place[0]
                if source_owner is not None and source_place is not None:
                    decls[st["name"]] = (
                        idx,
                        source_owner,
                        source_mutable,
                        None,
                        source_place,
                    )
                    continue
            if st["kind"] == "var" and is_ref_type(st["type"]):
                init = st["init"]
                if init.get("kind") == "call" and init.get("_pool_op") in (
                    "push",
                    "uninit",
                ):
                    # A pool never reallocates, so the returned element reference
                    # stays valid and does not participate in local loan
                    # tracking (the pool itself remains usable by handle).
                    continue
                if (
                    init.get("kind") == "unary"
                    and init.get("op") in ("&", "&mut")
                    and self._borrow_place(init.get("value")) is None
                    and self._in_unsafe_context()
                ):
                    # A reference formed from raw memory has no tracked local
                    # place. In an @unsafe context that is the caller's
                    # responsibility, just like the raw dereference itself.
                    continue
                op = init["op"]
                parent_ref = self._borrow_reference_source(init["value"])
                if parent_ref is not None:
                    parent_info = self.lookup(parent_ref)
                    if op == "&mut" and not is_mut_ref_type(parent_info["type"]):
                        raise ProteaError(
                            f"function {self.name}: cannot mutably reborrow through shared reference {parent_ref!r}"
                        )
                    # A reference parameter has no local loan record, but still
                    # needs a stable identity for conflict checks.
                    owner = (
                        decls[parent_ref][1]
                        if parent_ref in decls
                        else f"@reference:{parent_ref}"
                    )
                else:
                    place = self._borrow_place(init["value"])
                    owner = place[0] if place is not None else None
                if parent_ref is not None:
                    source_place = self._borrow_place(init["value"])
                    if parent_ref in decls:
                        parent_place = decls[parent_ref][4]
                    else:
                        parent_place = (owner, ()) if owner is not None else None
                    suffix = source_place[1] if source_place is not None else ()
                    place = (
                        (parent_place[0], parent_place[1] + suffix)
                        if parent_place is not None
                        else None
                    )
                if owner is None:
                    raise ProteaError(
                        f"function {self.name}: references must borrow a local variable or array element"
                    )
                if (
                    op == "&mut"
                    and parent_ref is None
                    and not self.lookup(owner)["mutable"]
                ):
                    raise ProteaError(
                        f"function {self.name}: cannot mutably borrow immutable binding {owner!r}"
                    )
                assert place is not None
                decls[st["name"]] = (
                    idx,
                    owner,
                    op == "&mut",
                    parent_ref,
                    place,
                )

        ref_names = set(decls)

        def direct_expressions(st: dict[str, Any]) -> list[dict[str, Any]]:
            """Return expressions evaluated by this CFG node, excluding child blocks."""
            kind = st.get("kind")
            if kind in ("if", "while", "for"):
                return [st["cond"]]
            if kind == "for_in":
                return [st["iterable"]]
            if kind in ("block", "break", "skip"):
                return []
            if kind == "var":
                return [st["init"]] if st.get("init") is not None else []
            if kind == "discard":
                return [st["init"]]
            if kind == "assign":
                return [st["target"], st["value"]]
            if kind == "assign_multi":
                return [*st["targets"], st["value"]]
            if kind == "ret":
                return [st["value"]] if st.get("value") is not None else list(st.get("values", []))
            if kind in ("expr", "tail"):
                if st.get("values") is not None:
                    return list(st["values"])
                return [st["value"]]
            if kind == "for_init_candidate":
                return [st["init"]]
            return [st]

        def direct_uses(st: dict[str, Any]) -> set[str]:
            return set().union(
                *(_names_used(expr) for expr in direct_expressions(st))
            ) & ref_names

        def combine_name_paths(
            left: list[set[str]], right: list[set[str]]
        ) -> list[set[str]]:
            paths = [a | b for a in left for b in right]
            unique = list({frozenset(path) for path in paths})
            # Keep pathological nested conditional expressions from multiplying
            # checker work without bound. Merging is conservative: it can retain
            # a loan for an extra path, but cannot hide a conflict.
            if len(unique) > 256:
                return [set().union(*(set(path) for path in unique))]
            return [set(path) for path in unique]

        def expression_name_paths(expr: Any) -> list[set[str]]:
            if isinstance(expr, (list, tuple)):
                paths = [set()]
                for item in expr:
                    paths = combine_name_paths(paths, expression_name_paths(item))
                return paths
            if not isinstance(expr, dict):
                return [set()]

            kind = expr.get("kind")
            if kind == "var":
                return [{expr["name"]}]
            if kind in ("fn_ref", "lambda"):
                return [set()]
            if kind == "if_expr":
                condition = expression_name_paths(expr.get("cond"))
                yes_paths = expression_name_paths(expr.get("yes", []))
                no_paths = expression_name_paths(expr.get("no", []))
                return (
                    combine_name_paths(condition, yes_paths)
                    + combine_name_paths(condition, no_paths)
                )
            if kind == "match":
                value_paths = expression_name_paths(expr.get("value"))
                paths: list[set[str]] = []
                for arm in expr.get("arms", []):
                    arm_paths = expression_name_paths(arm.get("guard"))
                    arm_paths = combine_name_paths(
                        arm_paths, expression_name_paths(arm.get("value"))
                    )
                    paths.extend(combine_name_paths(value_paths, arm_paths))
                return paths
            if kind == "binary" and expr.get("op") in (
                "&&",
                "||",
                "and",
                "or",
            ):
                left_paths = expression_name_paths(expr.get("left"))
                right_paths = expression_name_paths(expr.get("right"))
                return left_paths + combine_name_paths(left_paths, right_paths)

            paths = [set()]
            for key, child in expr.items():
                if key in ("kind", "name", "type", "mutable", "op") or key.startswith("_"):
                    continue
                if isinstance(child, (dict, list, tuple)):
                    paths = combine_name_paths(paths, expression_name_paths(child))
            return paths

        def combine_effect_paths(
            left: list[tuple[set[str], list[dict[str, Any]], set[str]]],
            right: list[tuple[set[str], list[dict[str, Any]], set[str]]],
        ) -> list[tuple[set[str], list[dict[str, Any]], set[str]]]:
            paths = [
                (left_names | right_names, left_calls + right_calls, left_moves | right_moves)
                for left_names, left_calls, left_moves in left
                for right_names, right_calls, right_moves in right
            ]
            if len(paths) > 256:
                names: set[str] = set()
                calls: dict[int, dict[str, Any]] = {}
                moves: set[str] = set()
                for path_names, path_calls, path_moves in paths:
                    names.update(path_names)
                    calls.update((id(call), call) for call in path_calls)
                    moves.update(path_moves)
                return [(names, list(calls.values()), moves)]
            return paths

        def expression_effect_paths(
            expr: Any,
        ) -> list[tuple[set[str], list[dict[str, Any]], set[str]]]:
            empty = [ (set(), [], set()) ]
            if isinstance(expr, (list, tuple)):
                paths = empty
                for item in expr:
                    paths = combine_effect_paths(
                        paths, expression_effect_paths(item)
                    )
                return paths
            if not isinstance(expr, dict):
                return empty

            kind = expr.get("kind")
            if kind == "var":
                moves = {expr["name"]} if expr.get("_move_out") else set()
                return [({expr["name"]}, [], moves)]
            if kind in ("fn_ref", "lambda"):
                return empty
            if kind == "if_expr":
                condition = expression_effect_paths(expr.get("cond"))
                yes_paths = combine_effect_paths(
                    condition, expression_effect_paths(expr.get("yes", []))
                )
                no_paths = combine_effect_paths(
                    condition, expression_effect_paths(expr.get("no", []))
                )
                return yes_paths + no_paths
            if kind == "match":
                value_paths = expression_effect_paths(expr.get("value"))
                paths: list[tuple[set[str], list[dict[str, Any]], set[str]]] = []
                for arm in expr.get("arms", []):
                    arm_paths = combine_effect_paths(
                        expression_effect_paths(arm.get("guard")),
                        expression_effect_paths(arm.get("value")),
                    )
                    paths.extend(combine_effect_paths(value_paths, arm_paths))
                return paths
            if kind == "binary" and expr.get("op") in (
                "&&",
                "||",
                "and",
                "or",
            ):
                left_paths = expression_effect_paths(expr.get("left"))
                right_paths = expression_effect_paths(expr.get("right"))
                return left_paths + combine_effect_paths(left_paths, right_paths)

            paths = empty
            for key, child in expr.items():
                if key in ("kind", "name", "type", "mutable", "op") or key.startswith("_"):
                    continue
                if isinstance(child, (dict, list, tuple)):
                    paths = combine_effect_paths(
                        paths, expression_effect_paths(child)
                    )
            if kind in ("call", "method_call"):
                paths = [
                    (names, calls + [expr], moves)
                    for names, calls, moves in paths
                ]
            return paths

        def statement_effect_paths(
            st: dict[str, Any],
        ) -> list[tuple[set[str], list[dict[str, Any]], set[str]]]:
            paths = [ (set(), [], set()) ]
            for expr in direct_expressions(st):
                paths = combine_effect_paths(
                    paths, expression_effect_paths(expr)
                )
            return paths

        def active_for_path(
            st: dict[str, Any], path_names: set[str]
        ) -> dict[
            str,
            tuple[str, bool, int, str | None, tuple[str, tuple[tuple[str, str], ...]]],
        ]:
            live_refs = (live_out[id(st)] - direct_defs(st)) | (path_names & ref_names)
            return {
                name: (owner, mutable, decl_idx, parent_ref, place)
                for name, (decl_idx, owner, mutable, parent_ref, place) in decls.items()
                if name in live_refs
            }

        def statement_read_paths(st: dict[str, Any]) -> list[set[str]]:
            kind = st.get("kind")
            if kind == "assign":
                roots = [st["value"]]
                if st["target"].get("kind") != "var":
                    roots.append(st["target"])
            elif kind == "assign_multi":
                roots = [st["value"]]
            else:
                roots = direct_expressions(st)
            return expression_name_paths(roots)

        def direct_defs(st: dict[str, Any]) -> set[str]:
            if st.get("kind") == "var" and st.get("name") in ref_names:
                return {st["name"]}
            return set()

        successors: dict[int, set[int]] = {id(st): set() for st in flat}

        def link_sequence(
            items: list[dict[str, Any]],
            follow: int | None,
            break_target: int | None = None,
            continue_target: int | None = None,
        ) -> int | None:
            entry = follow
            for statement in reversed(items):
                entry = link_statement(
                    statement, entry, break_target, continue_target
                )
            return entry

        def link_statement(
            statement: dict[str, Any],
            follow: int | None,
            break_target: int | None,
            continue_target: int | None,
        ) -> int:
            node = id(statement)
            kind = statement.get("kind")
            if kind == "if":
                yes_entry = link_sequence(
                    statement.get("yes", []), follow, break_target, continue_target
                )
                no_entry = link_sequence(
                    statement.get("no", []), follow, break_target, continue_target
                )
                successors[node] = {
                    target
                    for target in (yes_entry, no_entry, follow)
                    if target is not None
                }
            elif kind == "block":
                body_entry = link_sequence(
                    statement.get("body", []), follow, break_target, continue_target
                )
                successors[node] = {
                    body_entry if body_entry is not None else follow
                } - {None}
            elif kind == "while":
                body_entry = link_sequence(
                    statement.get("body", []),
                    node,
                    follow,
                    node,
                )
                successors[node] = {
                    target
                    for target in (body_entry, follow)
                    if target is not None
                }
            elif kind == "for":
                post_entry = link_sequence(
                    statement.get("post", []), node, follow, node
                )
                body_entry = link_sequence(
                    statement.get("body", []),
                    post_entry,
                    follow,
                    post_entry,
                )
                successors[node] = {
                    target
                    for target in (body_entry, follow)
                    if target is not None
                }
                init_entry = link_sequence(statement.get("init", []), node)
                if init_entry is not None:
                    return init_entry
            elif kind == "for_in":
                body_entry = link_sequence(
                    statement.get("body", []), node, follow, node
                )
                successors[node] = {
                    target
                    for target in (body_entry, follow)
                    if target is not None
                }
            elif kind == "break":
                successors[node] = {target for target in (break_target,) if target is not None}
            elif kind == "skip":
                successors[node] = {
                    target for target in (continue_target,) if target is not None
                }
            elif kind in ("ret", "tail"):
                successors[node] = set()
            else:
                successors[node] = {follow} if follow is not None else set()
            return node

        link_sequence(self.fn["body"], None)
        live_in: dict[int, set[str]] = {id(st): set() for st in flat}
        live_out: dict[int, set[str]] = {id(st): set() for st in flat}
        changed = True
        while changed:
            changed = False
            for st in reversed(flat):
                node = id(st)
                next_live = set().union(
                    *(live_in[target] for target in successors[node])
                ) if successors[node] else set()
                incoming = direct_uses(st) | (next_live - direct_defs(st))
                if next_live != live_out[node] or incoming != live_in[node]:
                    live_out[node] = next_live
                    live_in[node] = incoming
                    changed = True

        for _idx, st in enumerate(flat):
            # A loan is active at a CFG node exactly while its reference binding
            # is live there. Derive this set from the fixed-point solution instead
            # of carrying a mutable set through the flattened source order; the
            # latter can mix loans from mutually exclusive branches.
            active: dict[
                str,
                tuple[
                    str,
                    bool,
                    int,
                    str | None,
                    tuple[str, tuple[tuple[str, str], ...]],
                ],
            ] = {
                name: (owner, mutable, decl_idx, parent_ref, place)
                for name, (
                    decl_idx,
                    owner,
                    mutable,
                    parent_ref,
                    place,
                ) in decls.items()
                if name in live_in[id(st)]
            }
            if st["kind"] == "var" and st["name"] in decls:
                _decl_idx, owner, mutable, parent_ref, place = decls[st["name"]]
                conflicts = [
                    (name, rec)
                    for name, rec in active.items()
                    if name != parent_ref
                    and self._borrow_places_overlap(rec[4], place)
                ]
                if parent_ref is not None and parent_ref in self.symbols:
                    parent_loan = active.get(parent_ref)
                    if parent_loan is None and not self.symbols[parent_ref].get(
                        "param"
                    ):
                        raise ProteaError(
                            f"function {self.name}: cannot reborrow inactive reference {parent_ref!r}"
                        )
                if mutable and conflicts:
                    raise ProteaError(
                        f"function {self.name}: cannot create mutable borrow of {owner!r} while another borrow is active"
                    )
                if not mutable and any(rec[1] for _name, rec in conflicts):
                    raise ProteaError(
                        f"function {self.name}: cannot create shared borrow of {owner!r} while a mutable borrow is active"
                    )
            if st["kind"] == "assign":
                target = st["target"]
                through_ref = (
                    target.get("kind") == "unary"
                    and target.get("op") == "*"
                    and target["value"].get("kind") == "var"
                )
                if through_ref:
                    ref_name = target["value"]["name"]
                    if ref_name in active and not active[ref_name][1]:
                        raise ProteaError(
                            f"function {self.name}: cannot mutate through shared reference {ref_name!r}"
                        )
                    if ref_name in active:
                        parent_ref = active[ref_name][3]
                        target_place = self._borrow_access_place(target, active)
                        if any(
                            name != ref_name
                            and name != parent_ref
                            and target_place is not None
                            and self._borrow_places_overlap(rec[4], target_place)
                            for name, rec in active.items()
                        ):
                            raise ProteaError(
                                f"function {self.name}: cannot use mutable reference {ref_name!r} while it is reborrowed"
                            )
                else:
                    target_place = self._borrow_access_place(target, active)
                    if target_place and any(
                        self._borrow_places_overlap(rec[4], target_place)
                        for rec in active.values()
                    ):
                        raise ProteaError(
                            f"function {self.name}: cannot modify {target_place[0]!r} while it is borrowed"
                        )
            elif st["kind"] == "assign_multi":
                for target in st["targets"]:
                    name = target.get("name")
                    if name and name != "_":
                        if is_ref_type(self.lookup(name)["type"]):
                            raise ProteaError(
                                f"function {self.name}: reference bindings cannot be reassigned"
                            )
                        target_place = (name, ())
                        if any(
                            self._borrow_places_overlap(rec[4], target_place)
                            for rec in active.values()
                        ):
                            raise ProteaError(
                                f"function {self.name}: cannot modify {name!r} while it is borrowed"
                            )

            effect_paths = statement_effect_paths(st)

            # Calls may create short-lived borrows directly in their argument list.
            # Keep calls in mutually exclusive expression arms on separate paths.
            for path_names, path_calls, _path_moves in effect_paths:
                path_active = active_for_path(st, path_names)
                for call_node in path_calls:
                    self._check_call_borrows(call_node, path_active, decls)
                    native_spec = self.owner.native_call_specs.get(
                        call_node.get("name"), {}
                    )
                    external = self.owner.externs.get(call_node.get("name"), {})
                    link_name = external.get("link_name", call_node.get("name", ""))
                    mutates_first = bool(
                        native_spec.get("mutates_first_arg")
                    ) or _is_array_mutating_symbol(link_name)
                    if mutates_first and call_node.get("args"):
                        receiver = call_node["args"][0]
                        if receiver.get("kind") == "var":
                            owner = receiver["name"]
                            if any(
                                rec[0] == owner for rec in path_active.values()
                            ):
                                raise ProteaError(
                                    f"function {self.name}: cannot mutate {owner!r} while it is borrowed"
                                )
                        elif (
                            receiver.get("kind") == "unary"
                            and receiver.get("op") == "*"
                            and receiver.get("value", {}).get("kind") == "var"
                        ):
                            reference_name = receiver["value"]["name"]
                            reference_type = self.lookup(reference_name)["type"]
                            if is_ref_type(reference_type) and not is_mut_ref_type(
                                reference_type
                            ):
                                raise ProteaError(
                                    f"function {self.name}: cannot mutate an array through shared reference {reference_name!r}"
                                )

            # Moving or freeing an owner while any reference to it is live is
            # forbidden. `_move_out` is attached by the ownership analysis.
            for path_names, _path_calls, moved_names in effect_paths:
                path_active = active_for_path(st, path_names)
                for moved_name in moved_names:
                    if any(rec[0] == moved_name for rec in path_active.values()):
                        raise ProteaError(
                            f"function {self.name}: cannot move or free {moved_name!r} while it is borrowed"
                        )

            # Reading the original owner while a mutable borrow is active is forbidden.
            ignored = set()
            if st["kind"] == "var" and st["name"] in decls:
                ignored.add(st["name"])
                ignored.add(decls[st["name"]][1])
                parent_ref = decls[st["name"]][3]
                if parent_ref is not None:
                    ignored.add(parent_ref)
            for path_names in statement_read_paths(st):
                reads = path_names - ignored
                path_active = active_for_path(st, path_names)
                for owner in {
                    rec[0] for rec in path_active.values() if rec[1]
                }:
                    if owner in reads:
                        # Access through the borrowed reference is not a read of the owner name.
                        raise ProteaError(
                            f"function {self.name}: cannot read {owner!r} while it is mutably borrowed"
                        )
                for ref_name, (
                    _owner,
                    _mutable,
                    _created,
                    parent_ref,
                    _place,
                ) in path_active.items():
                    if parent_ref is None:
                        continue
                    child = path_active.get(ref_name)
                    if child is not None and child[1] and parent_ref in reads and not (
                        st["kind"] == "var"
                        and st.get("name") in decls
                        and decls[st["name"]][3] == parent_ref
                    ):
                        raise ProteaError(
                            f"function {self.name}: cannot use mutable reference {parent_ref!r} while it is reborrowed"
                        )

    def _check_thread_entry_call(self, node, sig, link_name: str) -> None:
        """Require `@thread_entry` for directly named spawn targets.

        Indirect function pointers cannot carry the declaration marker, so
        they stay on the existing ABI path. The parameter shape (i64 versus
        *u8) is still checked by the normal function-pointer compatibility
        rules at the call site.
        """
        entry_positions = {
            "protea_thread_spawn": 0,
            "protea_thread_spawn_bytes": 0,
            "protea_thread_scope_spawn": 1,
            "protea_thread_scope": 0,
        }
        index = entry_positions.get(link_name)
        args = node.get("args", [])
        if index is None or index >= len(args):
            return
        target = args[index]
        if not isinstance(target, dict) or target.get("kind") not in ("var", "fn_ref"):
            return
        target_name = target.get("name")
        target_type = self.expr_type(target)
        if not (isinstance(target_type, FunctionType) and target_type.thread_entry):
            raise ProteaError(
                f"function {self.name}: {node.get('name')} requires a @thread_entry function; "
                f"mark {target_name!r} with @thread_entry"
            )

    def _check_call_borrows(
        self,
        call: dict[str, Any],
        active: dict[
            str, tuple[str, bool, int, str | None, tuple[str, tuple[tuple[str, str], ...]]]
        ],
        declarations: dict[
            str,
            tuple[
                int,
                str,
                bool,
                str | None,
                tuple[str, tuple[tuple[str, str], ...]],
            ],
        ],
    ) -> None:
        borrow_args: list[
            tuple[int, str, bool, tuple[str, tuple[tuple[str, str], ...]]]
        ] = []
        for index, arg in enumerate(call["args"]):
            if arg.get("kind") == "unary" and arg.get("op") in ("&", "&mut"):
                place = self._borrow_access_place(arg["value"], active)
                if place is not None:
                    borrow_args.append((index, place[0], arg["op"] == "&mut", place))
            elif arg.get("kind") == "var":
                name = arg["name"]
                if name in active:
                    owner, mutable, _decl, _parent, place = active[name]
                    borrow_args.append((index, owner, mutable, place))
                elif name in self.symbols and is_ref_type(self.symbols[name]["type"]):
                    place = (f"@reference:{name}", ())
                    borrow_args.append(
                        (
                            index,
                            place[0],
                            is_mut_ref_type(self.symbols[name]["type"]),
                            place,
                        )
                    )

        def consumes_dynamic_array_argument(index: int) -> bool:
            if call.get("_method"):
                return index == 0 and call.get("_method_name") == "free"
            if call.get("_indirect"):
                function_type = call.get("_function_type")
                params = getattr(function_type, "params", ())
                return index < len(params) and isinstance(
                    params[index], DynamicArrayType
                ) and not (
                    isinstance(params[index].element, StructType)
                    and params[index].growth == "grow"
                )
            signature = self.owner.functions.get(call.get("name"))
            if signature is not None:
                params = signature.get("params", [])
                return (
                    index < len(params)
                    and isinstance(params[index][1], DynamicArrayType)
                    and not (
                        isinstance(params[index][1].element, StructType)
                        and params[index][1].growth == "grow"
                    )
                )
            external = self.owner.externs.get(call.get("name"))
            if external is not None:
                params = external.get("params", [])
                if index >= len(params) or not isinstance(
                    params[index][1], DynamicArrayType
                ):
                    return False
                return external.get("link_name", call.get("name")) == "array_free"
            return False

        def argument_owner(arg: dict[str, Any]) -> str | None:
            if arg.get("kind") == "var":
                name = arg.get("name")
                if name in self.symbols and isinstance(
                    self.symbols[name].get("type"), DynamicArrayType
                ):
                    return name
                if name in active:
                    return active[name][0]
            if arg.get("kind") == "unary" and arg.get("op") == "*":
                ref = arg.get("value", {})
                if ref.get("kind") == "var" and ref.get("name") in active:
                    return active[ref["name"]][0]
            return None

        for position, owner, mutable, place in borrow_args:
            for other_index, other_arg in enumerate(call["args"]):
                if other_index == position or not consumes_dynamic_array_argument(
                    other_index
                ):
                    continue
                if argument_owner(other_arg) == owner:
                    raise ProteaError(
                        f"function {self.name}: call to {call['name']} borrows and transfers ownership of {owner!r} at the same time"
                    )
            for other_position, _other_owner, other_mutable, other_place in borrow_args:
                if position >= other_position or not self._borrow_places_overlap(
                    place, other_place
                ):
                    continue
                if mutable or other_mutable:
                    raise ProteaError(
                        f"function {self.name}: call to {call['name']} passes conflicting borrows of {owner!r}"
                    )
            for other_index, arg in enumerate(call["args"]):
                if other_index == position:
                    continue
                if mutable and owner in _names_used(arg):
                    raise ProteaError(
                        f"function {self.name}: call to {call['name']} reads {owner!r} while passing it as a mutable borrow"
                    )
            passed_refs = {
                arg["name"] for arg in call["args"] if arg.get("kind") == "var"
            }
            for ref_name, (
                borrowed_owner,
                active_mutable,
                _created,
                _parent_ref,
                _place,
            ) in active.items():
                if (
                    borrowed_owner == owner
                    and ref_name not in passed_refs
                    and (mutable or active_mutable)
                ):
                    raise ProteaError(
                        f"function {self.name}: call to {call['name']} creates a conflicting borrow of {owner!r} while another borrow is active"
                    )

    def _borrow_root(self, node: dict[str, Any]) -> str | None:
        """Return the owning local behind a directly addressable place.

        This root-only helper remains for ownership and escape diagnostics;
        ``_borrow_place`` below performs the field-sensitive loan checks.
        """
        if node["kind"] == "var":
            return node["name"]
        if node["kind"] in ("index", "member"):
            return self._borrow_root(node["base"])
        return None

    def _borrow_reference_source(self, node: dict[str, Any]) -> str | None:
        """Return the safe reference used as the base of a reborrow place."""
        if node.get("kind") == "unary" and node.get("op") == "*":
            value = node.get("value", {})
            if value.get("kind") == "var":
                info = self.symbols.get(value.get("name"))
                if info is not None and is_ref_type(info.get("type")):
                    return value["name"]
        if node.get("kind") in ("index", "member"):
            return self._borrow_reference_source(node.get("base", {}))
        return None

    def _borrow_place(
        self, node: dict[str, Any]
    ) -> tuple[str, tuple[tuple[str, str], ...]] | None:
        """Return a root plus a conservative field/index path for a place."""
        kind = node.get("kind")
        if kind == "var":
            return node["name"], ()
        if kind == "member":
            base = self._borrow_place(node.get("base", {}))
            if base is None:
                return None
            return base[0], base[1] + (("field", node["name"]),)
        if kind == "index":
            base = self._borrow_place(node.get("base", {}))
            if base is None:
                return None
            index = node.get("index", {})
            constant_index = _const_int(index)
            index_key = str(constant_index) if constant_index is not None else "*"
            return base[0], base[1] + (("index", index_key),)
        if kind == "unary" and node.get("op") == "*":
            value = node.get("value", {})
            if value.get("kind") == "var":
                info = self.symbols.get(value.get("name"))
                if info is not None and is_ref_type(info.get("type")):
                    return f"@reference:{value['name']}", ()
        return None

    def _borrow_access_place(
        self,
        node: dict[str, Any],
        active: dict[
            str, tuple[str, bool, int, str | None, tuple[str, tuple[tuple[str, str], ...]]]
        ],
    ) -> tuple[str, tuple[tuple[str, str], ...]] | None:
        place = self._borrow_place(node)
        if place is None or not place[0].startswith("@reference:"):
            return place
        ref_name = place[0][len("@reference:") :]
        loan = active.get(ref_name)
        if loan is None:
            return place
        parent_place = loan[4]
        return parent_place[0], parent_place[1] + place[1]

    @staticmethod
    def _borrow_places_overlap(
        first: tuple[str, tuple[tuple[str, str], ...]],
        second: tuple[str, tuple[tuple[str, str], ...]],
    ) -> bool:
        if first[0] != second[0]:
            return False
        left, right = first[1], second[1]
        for left_part, right_part in zip(left, right, strict=False):
            if left_part[0] != right_part[0]:
                return True
            if left_part[1] == "*" or right_part[1] == "*":
                return True
            if left_part[1] != right_part[1]:
                return False
        return True


_ARRAY_RUNTIME_BASE_SYMBOLS = frozenset(
    {
        "array_new_sized",
        "array_len",
        "array_capacity",
        "array_push",
        "array_get",
        "array_set",
        "array_pop",
        "array_insert",
        "array_append_bytes",
        "array_remove",
        "array_clear",
        "array_contains",
        "array_clone",
        "array_free",
    }
)


def _is_array_runtime_symbol(name: str) -> bool:
    return name in _ARRAY_RUNTIME_BASE_SYMBOLS or name.startswith(
        (
            "array_new_",
            "array_push_",
            "array_get_",
            "array_pop_",
            "array_remove_",
            "array_contains_",
            "array_append_",
        )
    )


def _is_array_mutating_symbol(name: str) -> bool:
    return name in {
        "array_push",
        "array_set",
        "array_pop",
        "array_insert",
        "array_append_bytes",
        "array_remove",
        "array_clear",
    } or name.startswith(("array_push_", "array_pop_", "array_remove_"))


def _call_expressions(value: Any):
    if isinstance(value, dict):
        if value.get("kind") == "call":
            yield value
        for child in value.values():
            yield from _call_expressions(child)
    elif isinstance(value, list):
        for child in value:
            yield from _call_expressions(child)


def _move_out_nodes(value: Any):
    if isinstance(value, dict):
        if value.get("kind") == "var" and value.get("_move_out"):
            yield value
        for child in value.values():
            yield from _move_out_nodes(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _move_out_nodes(child)


def _names_used(st: dict[str, Any]) -> set[str]:
    native = accel.ast_names(st)
    if native is not None:
        native.discard("_")
        return native
    result: set[str] = set()

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("kind") == "var" and value["name"] != "_":
                result.add(value["name"])
            for key, child in value.items():
                if key not in ("name", "type", "mutable"):
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(st)
    return result


def _check_suffixed_literal(
    node: dict[str, Any], suffix: str, function_name: str
) -> None:
    """Check that an explicitly typed literal fits its destination type."""
    value = node["value"]
    if suffix in FLOAT_TYPES:
        numeric = float(value)
        if not math.isfinite(numeric) or (
            suffix == "f16" and abs(numeric) > 65504.0
        ) or (
            suffix == "f32" and abs(numeric) > 3.4028234663852886e38
        ):
            raise ProteaError(
                f"function {function_name}: floating-point literal {value} does not fit in {suffix}"
            )
        return
    bits = integer_bits(suffix)
    integer = int(value)
    if is_signed_integer(suffix):
        low, high = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    else:
        low, high = 0, (1 << bits) - 1
    if not low <= integer <= high:
        raise ProteaError(
            f"function {function_name}: integer literal {integer} does not fit in {suffix}"
        )


def _wrap_const_i64(value: int) -> int:
    value &= (1 << 64) - 1
    return value - (1 << 64) if value >= (1 << 63) else value


def _const_int(node: dict[str, Any]) -> int | None:
    kind = node.get("kind")
    if kind == "int":
        return _wrap_const_i64(int(node["value"]))
    if kind == "unary":
        value = _const_int(node["value"])
        if value is None:
            return None
        if node.get("op") == "-":
            return _wrap_const_i64(-value)
        if node.get("op") == "+":
            return value
        if node.get("op") == "~":
            return _wrap_const_i64(~value)
    if kind == "binary":
        left, right = _const_int(node["left"]), _const_int(node["right"])
        if left is None or right is None:
            return None
        op = node["op"]
        if op == "+":
            return _wrap_const_i64(left + right)
        if op == "-":
            return _wrap_const_i64(left - right)
        if op == "*":
            return _wrap_const_i64(left * right)
        if op == "/" and right != 0 and not (left == -(1 << 63) and right == -1):
            return _wrap_const_i64(
                abs(left) // abs(right) * (-1 if (left < 0) != (right < 0) else 1)
            )
        if op == "%" and right != 0 and not (left == -(1 << 63) and right == -1):
            quotient = (
                abs(left) // abs(right) * (-1 if (left < 0) != (right < 0) else 1)
            )
            return _wrap_const_i64(left - quotient * right)
        if op == "&":
            return _wrap_const_i64(left & right)
        if op == "|":
            return _wrap_const_i64(left | right)
        if op == "^":
            return _wrap_const_i64(left ^ right)
        if op == "<<":
            return _wrap_const_i64(left << (right & 63))
        if op == ">>":
            return _wrap_const_i64(left >> (right & 63))
        if op == ">>>":
            return _wrap_const_i64((left & ((1 << 64) - 1)) >> (right & 63))
        if op == "**" and right >= 0:
            return _wrap_const_i64(pow(left, right, 1 << 64))
    return None


def _const_bool(node: dict[str, Any]) -> bool | None:
    kind = node.get("kind")
    if kind == "bool":
        return bool(node["value"])
    if kind == "unary" and node.get("op") == "!":
        value = _const_bool(node["value"])
        return not value if value is not None else None
    if kind == "compare_chain":
        values = [_const_int(item) for item in node["operands"]]
        if any(value is None for value in values):
            return None
        for op, left, right in zip(node["ops"], values, values[1:], strict=False):
            if not {
                "<": left < right,
                "<=": left <= right,
                ">": left > right,
                ">=": left >= right,
            }[op]:
                return False
        return True
    if kind == "binary":
        op = node["op"]
        if op in ("&&", "||", "and", "or"):
            left = _const_bool(node["left"])
            right = _const_bool(node["right"])
            if op in ("&&", "and") and left is False:
                return False
            if op in ("||", "or") and left is True:
                return True
            if left is not None and right is not None:
                return left and right if op in ("&&", "and") else left or right
        left, right = _const_int(node["left"]), _const_int(node["right"])
        if left is not None and right is not None:
            return {
                "==": left == right,
                "!=": left != right,
                "<": left < right,
                "<=": left <= right,
                ">": left > right,
                ">=": left >= right,
            }.get(op)
    return None


def _find_returns(statements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for st in statements:
        if st["kind"] == "ret":
            found.append(st)
        elif st["kind"] == "if":
            found.extend(_find_returns(st["yes"]))
            found.extend(_find_returns(st["no"]))
        elif st["kind"] in ("while", "block", "for", "for_in"):
            found.extend(_find_returns(st["body"]))
    return found


def _rough_expr_type(
    node: dict[str, Any],
    funcs: dict[str, dict[str, Any]],
    externs: dict[str, dict[str, Any]],
) -> Any:
    kind = node["kind"]
    if kind == "fn_ref":
        sig = funcs.get(node["name"]) or externs.get(node["name"])
        return (
            FunctionType(
                tuple(typ for _name, typ in sig["params"]),
                sig["ret"],
                "thread_entry" in (sig.get("attributes") or []),
            )
            if sig
            else "i64"
        )
    if kind == "int":
        return "i64"
    if kind == "float":
        return "f64"
    if kind == "bool":
        return "bool"
    if kind == "null":
        return "null"
    if kind == "char":
        return "char"
    if kind == "null":
        return "null"
    if kind == "string":
        return "&str"
    if kind == "bytes":
        return SliceType("u8", False)
    if kind == "call":
        if node["name"] == "assert" or node.get("_native_lowering") == "display":
            return "void"
        if node["name"] == "type":
            return "&str"
        if node["name"] == "len":
            return "i64"
        if node["name"] == "error":
            return "error"
        if node["name"] in ("size_of", "align_of", "offset_of"):
            return "i64"
        if node["name"] == "unreachable":
            return "void"
        if node["name"] in ROUNDING_INTRINSICS:
            return "f64"
        float_intrinsic = FLOAT_INTRINSICS.get(node["name"])
        if float_intrinsic is not None:
            return float_intrinsic[1]
        fma_intrinsic = FMA_INTRINSICS.get(node["name"])
        if fma_intrinsic is not None:
            return fma_intrinsic[1]
        intrinsic = INTRINSICS.get(node["name"])
        if intrinsic is not None:
            return intrinsic[1]
        simd_intrinsic = SIMD_INTRINSICS.get(node["name"])
        if simd_intrinsic is not None:
            return simd_intrinsic["ret"]
        compare_intrinsic = AVX2_COMPARE_INTRINSICS.get(node["name"])
        if compare_intrinsic is not None:
            return compare_intrinsic["ret"]
        sig = funcs.get(node["name"]) or externs.get(node["name"])
        return sig["ret"] if sig else "i64"
    if kind == "unary":
        op = node["op"]
        inner = _rough_expr_type(node["value"], funcs, externs)
        if op == "&":
            return "&" + type_name(inner)
        if op == "&mut":
            return "&mut " + type_name(inner)
        if op == "&raw":
            return "*" + type_name(inner)
        if op == "*":
            return pointee_type(inner) if is_address_type(inner) else "i64"
        if op == "!":
            return "bool"
        return "i64"
    if kind == "compare_chain":
        return "bool"
    if kind == "binary":
        return (
            "bool"
            if node["op"]
            in ("==", "!=", "<", "<=", ">", ">=", "&&", "||", "and", "or", "in")
            else "i64"
        )
    if kind == "postfix":
        return "i64"
    if kind == "if_expr":
        return (
            _rough_expr_type(node["yes"][-1]["value"], funcs, externs)
            if node["yes"]
            else "i64"
        )
    if kind == "match":
        first = node["arms"][0]
        if first.get("block") is not None:
            for stmt in reversed(first["block"]):
                if stmt["kind"] == "tail" and stmt.get("values") is None:
                    return _rough_expr_type(stmt["value"], funcs, externs)
            return "void"
        return _rough_expr_type(first["value"], funcs, externs)
    if kind == "var":
        return "i64"
    if kind == "index":
        return "i64"
    return "i64"


def _statements_terminate(statements: list[dict[str, Any]]) -> bool:
    """Whether a statement list always leaves the function on its own.

    Mirrors the backend's block-termination test, except that a `tail`
    expression only counts when it produces a value: a void tail still falls
    through to the implicit zero result.
    """
    if not statements:
        return False
    last = statements[-1]
    kind = last.get("kind")
    if kind == "ret":
        return True
    if kind == "tail":
        return last.get("value") is not None or last.get("values") is not None
    if kind == "block":
        return _statements_terminate(last["body"])
    if kind == "if" and last.get("no"):
        return _statements_terminate(last["yes"]) and _statements_terminate(
            last["no"]
        )
    if kind in ("while", "for"):
        condition = last.get("cond", {})
        if condition.get("kind") == "bool" and condition.get("value"):
            return not _statements_have_break(last["body"])
    return False


def _statements_have_break(statements: list[dict[str, Any]]) -> bool:
    for st in statements:
        kind = st.get("kind")
        if kind == "break":
            return True
        if kind in ("while", "for", "for_in"):
            continue
        if kind == "if" and (
            _statements_have_break(st["yes"]) or _statements_have_break(st["no"])
        ):
            return True
        if kind == "block" and _statements_have_break(st["body"]):
            return True
    return False
