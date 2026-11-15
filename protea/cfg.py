from __future__ import annotations


class CfgContext:
    """Built-in and command-line configuration predicates for ``#[cfg]``.

    Protea targets Linux x86-64, so the target predicates are fixed.  Callers
    may add custom flags (for example ``debug_assertions``) and feature values
    through ``--cfg``.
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
    def default(cls) -> "CfgContext":
        return cls(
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

    @classmethod
    def from_specs(cls, specs: list[str] | tuple[str, ...] | None) -> "CfgContext":
        context = cls.default()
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

    def flag(self, name: str) -> bool:
        return name in self.flags

    def key(self, name: str, value: str) -> bool:
        if name == "feature":
            return value in self.features
        return self.values.get(name) == value
