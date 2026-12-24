from __future__ import annotations

from .accel import cfg_from_specs as _native_cfg_from_specs


class CfgContext:
    """Built-in and command-line configuration predicates for ``@cfg``.

    Protea targets Linux x86-64, so the target predicates are fixed.  Callers
    may add custom flags (for example ``debug_assertions``) and feature values
    through ``--cfg``.  The ``--cfg`` grammar lives in the Rust accelerator
    (``cfg_from_specs``); ``_from_specs_python`` is the reference fallback.
    """

    def __init__(
        self,
        *,
        flags: set[str] | None = None,
        values: dict[str, str] | None = None,
        features: set[str] | None = None,
    ) -> None:
        self.flags = set(flags or ())
        self.values = dict(values or {})
        self.features = set(features or ())

    @classmethod
    def default(cls) -> CfgContext:
        return cls.from_specs(())

    @classmethod
    def from_specs(cls, specs: list[str] | tuple[str, ...] | None) -> CfgContext:
        spec_list = [str(spec) for spec in specs or ()]
        native = _native_cfg_from_specs(spec_list)
        if native is not None:
            flags, values, features = native
            return cls(flags=set(flags), values=dict(values), features=set(features))
        return _from_specs_python(spec_list)

    def flag(self, name: str) -> bool:
        return name in self.flags

    def key(self, name: str, value: str) -> bool:
        if name == "feature":
            return value in self.features
        return self.values.get(name) == value


def _from_specs_python(specs: list[str] | tuple[str, ...] | None) -> CfgContext:
    """Pure-Python reference implementation of ``CfgContext.from_specs``."""
    context = CfgContext(
        flags={"linux", "unix", "protea", "x86_64"},
        values={
            "target_os": "linux",
            "target_arch": "x86_64",
            "target_family": "unix",
            "target_pointer_width": "64",
            "target_endian": "little",
            "endian": "little",
        },
    )
    for raw_spec in specs or ():
        spec = raw_spec.strip()
        if not spec:
            continue
        if "=" in spec:
            key, value = spec.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if not key:
                raise ValueError("empty --cfg key")
            if key == "feature":
                context.features.add(value)
            else:
                context.values[key] = value
        else:
            context.flags.add(spec)
    return context
