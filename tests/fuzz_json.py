"""Differential fuzzer for std::json against Python's json module.

Run manually:
    python tests/fuzz_json.py [number-of-cases]

Requires two pre-built binaries (or set env vars):
  PROTEA_JSON_FUZZ      (default /tmp/json_fuzz) built from:
    use std::io;
    use std::json;
    fn main(args: &str[]) -> error? {
        if len(args) < 2 { ret error("missing input"); }
        io::println(json::valid(args[1]));
        ret null;
    }
  PROTEA_JSON_VAL_FUZZ  (default /tmp/json_val_fuzz) built from:
    use std::io;
    use std::json;
    fn main(args: &str[]) -> error? {
        if len(args) < 4 { ret error("usage"); }
        let mode: &str = args[1];
        let doc: &str = args[2];
        let key: &str = args[3];
        if mode == "has" { io::println(json::has_key(doc, key)); }
        else if mode == "i64" { ... }
        else if mode == "f64" { ... }
        else if mode == "bool" { ... }
        else if mode == "str" { var result: String = json::string_value(doc, key); io::println(result); }
        ret null;
    }
"""

from __future__ import annotations

import json as pyjson
import os
import random
import string
import subprocess
import sys

FUZZ_BIN = os.environ.get("PROTEA_JSON_FUZZ", "/tmp/json_fuzz")
VAL_BIN = os.environ.get("PROTEA_JSON_VAL_FUZZ", "/tmp/json_val_fuzz")
CASES = int(sys.argv[1]) if len(sys.argv) > 1 else 2000

PRIMITIVES = [
    "{}",
    "[]",
    "true",
    "false",
    "null",
    "0",
    "1",
    "-1",
    "1.5",
    '""',
    '"a"',
]


def random_string(rng: random.Random) -> str:
    alphabet = string.ascii_letters + string.digits + ' \t\n{}[]:,"' + "\x00\xff"
    n = rng.randint(0, 40)
    return "".join(rng.choice(alphabet) for _ in range(n))


def random_jsonish(rng: random.Random, depth: int) -> str:
    if depth <= 0 or rng.random() < 0.3:
        return rng.choice(PRIMITIVES + [random_string(rng)])
    kind = rng.choice(["object", "array", "string", "number", "literal", "concat"])
    if kind == "object":
        n = rng.randint(0, 4)
        parts = []
        for _ in range(n):
            key = random_string(rng).replace('"', "")
            parts.append(f'"{key}":{random_jsonish(rng, depth - 1)}')
        return "{" + ",".join(parts) + "}"
    if kind == "array":
        n = rng.randint(0, 4)
        return "[" + ",".join(random_jsonish(rng, depth - 1) for _ in range(n)) + "]"
    if kind == "string":
        return '"' + random_string(rng).replace("\\", "\\\\").replace('"', '\\"') + '"'
    if kind == "number":
        return rng.choice(["0", "1", "-1", "1.5", "1e3", "1E-2", "01", "1.", ".5"])
    if kind == "literal":
        return rng.choice(["true", "false", "null"])
    return random_jsonish(rng, depth - 1) + random_jsonish(rng, depth - 1)


def python_valid(text: str) -> bool:
    try:
        pyjson.loads(text)
        return True
    except (ValueError, RecursionError):
        return False


def run_bin(binary: str, *args: str) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "TIMEOUT"


def fuzz_valid(rng: random.Random, cases: int) -> tuple[int, int]:
    failures = 0
    crashes = 0
    for i in range(cases):
        if rng.random() < 0.5:
            text = random_jsonish(rng, 6)
        else:
            text = random_string(rng)
        if "\x00" in text:
            continue
        rc, out, err = run_bin(FUZZ_BIN, text)
        if rc != 0:
            print(f"CRASH case {i} rc={rc}: {text!r}")
            if err:
                print(err)
            crashes += 1
            continue
        protea_valid = out.strip() == "true"
        py_valid = python_valid(text)
        if protea_valid != py_valid:
            failures += 1
            if failures <= 20:
                print(f"MISMATCH case {i}: protea={protea_valid} python={py_valid}")
                print(repr(text))
    return failures, crashes


def _json_value_repr(rng: random.Random) -> tuple[str, object]:
    """Return (json text, python object) for a scalar container value."""
    choice = rng.choice(["str", "int", "float", "bool", "null", "obj", "arr"])
    if choice == "str":
        chars = string.ascii_letters + string.digits + " _-"
        n = rng.randint(0, 12)
        s = "".join(rng.choice(chars) for _ in range(n))
        return pyjson.dumps(s), s
    if choice == "int":
        v = rng.choice([0, 1, -1, 42, 100, 9223372036854775807, -9223372036854775808])
        if rng.random() < 0.5:
            v = rng.randint(-1000, 1000)
        return pyjson.dumps(v), v
    if choice == "float":
        v = rng.choice([0.0, 1.0, 1.5, 3.14, 1e3, 1e-2, 1000000.5, -2.5])
        if rng.random() < 0.5:
            v = round(rng.uniform(-100, 100), 3)
        return pyjson.dumps(v), v
    if choice == "bool":
        v = rng.choice([True, False])
        return pyjson.dumps(v), v
    if choice == "null":
        return "null", None
    if choice == "obj":
        return "{}", {}
    return "[]", []


def fuzz_values(rng: random.Random, cases: int) -> tuple[int, int]:
    failures = 0
    crashes = 0
    for i in range(cases):
        key = "k"
        vtext, vobj = _json_value_repr(rng)
        # Build document, sometimes with extra fields / nesting wrapper.
        if rng.random() < 0.5:
            doc = "{" + f'"{key}":{vtext}' + "}"
        else:
            extra = ""
            if rng.random() < 0.5:
                extra = ', "other":' + rng.choice(["1", '"x"', "true", "null", "[]"])
            doc = "{" + f'"{key}":{vtext}' + extra + "}"

        # has_key: present -> true
        rc, out, err = run_bin(VAL_BIN, "has", doc, key)
        if rc != 0:
            print(f"CRASH has case {i} rc={rc}: {doc!r}")
            if err:
                print(err)
            crashes += 1
            continue
        if out.strip() != "true":
            failures += 1
            if failures <= 20:
                print(f"HAS MISMATCH case {i}: protea={out.strip()!r} python=True doc={doc!r}")
        # absent key
        rc, out, err = run_bin(VAL_BIN, "has", doc, "zzz_not_present")
        if rc != 0:
            print(f"CRASH has-absent case {i} rc={rc}: {doc!r}")
            crashes += 1
            continue
        if out.strip() != "false":
            failures += 1
            if failures <= 20:
                print(f"HAS-ABSENT MISMATCH case {i}: protea={out.strip()!r} python=False doc={doc!r}")

        # i64
        rc, out, err = run_bin(VAL_BIN, "i64", doc, key)
        if rc != 0:
            print(f"CRASH i64 case {i} rc={rc}: {doc!r}")
            crashes += 1
            continue
        protea_i64 = out.strip()
        if isinstance(vobj, bool):
            expected_i64 = "ERR"
        elif isinstance(vobj, int):
            expected_i64 = str(vobj)
        else:
            expected_i64 = "ERR"
        if protea_i64 != expected_i64:
            failures += 1
            if failures <= 20:
                print(f"I64 MISMATCH case {i}: protea={protea_i64!r} expected={expected_i64!r} doc={doc!r}")

        # f64
        rc, out, err = run_bin(VAL_BIN, "f64", doc, key)
        if rc != 0:
            print(f"CRASH f64 case {i} rc={rc}: {doc!r}")
            crashes += 1
            continue
        protea_f64 = out.strip()
        if isinstance(vobj, bool):
            expected_f64 = "ERR"
        elif isinstance(vobj, (int, float)):
            expected_f64 = None  # compare numerically
        else:
            expected_f64 = "ERR"
        if expected_f64 == "SKIP":
            pass
        elif expected_f64 == "ERR":
            if protea_f64 != "ERR":
                failures += 1
                if failures <= 20:
                    print(f"F64 MISMATCH case {i}: protea={protea_f64!r} expected=ERR doc={doc!r}")
        else:
            if protea_f64 == "ERR":
                failures += 1
                if failures <= 20:
                    print(f"F64 MISMATCH case {i}: protea=ERR expected={vobj!r} doc={doc!r}")
            else:
                try:
                    if abs(float(protea_f64) - float(vobj)) > 1e-6 * max(1.0, abs(float(vobj))):
                        failures += 1
                        if failures <= 20:
                            print(f"F64 MISMATCH case {i}: protea={protea_f64!r} expected={vobj!r} doc={doc!r}")
                except ValueError:
                    failures += 1
                    if failures <= 20:
                        print(f"F64 PARSE case {i}: protea={protea_f64!r} doc={doc!r}")

        # bool
        rc, out, err = run_bin(VAL_BIN, "bool", doc, key)
        if rc != 0:
            print(f"CRASH bool case {i} rc={rc}: {doc!r}")
            crashes += 1
            continue
        protea_bool = out.strip()
        if isinstance(vobj, bool):
            expected_bool = "true" if vobj else "false"
        else:
            expected_bool = "ERR"
        if protea_bool != expected_bool:
            failures += 1
            if failures <= 20:
                print(f"BOOL MISMATCH case {i}: protea={protea_bool!r} expected={expected_bool!r} doc={doc!r}")

        # str
        rc, out, err = run_bin(VAL_BIN, "str", doc, key)
        if rc != 0:
            print(f"CRASH str case {i} rc={rc}: {doc!r}")
            crashes += 1
            continue
        # io::println adds one trailing newline.
        protea_str = out[:-1] if out.endswith("\n") else out
        if isinstance(vobj, str):
            expected_str = vobj
        else:
            expected_str = ""
        if protea_str != expected_str:
            failures += 1
            if failures <= 20:
                print(f"STR MISMATCH case {i}: protea={protea_str!r} expected={expected_str!r} doc={doc!r}")
    return failures, crashes


def main() -> int:
    rng = random.Random(12345)
    total_failures = 0
    total_crashes = 0

    # Part 1: validity.
    f, c = fuzz_valid(rng, CASES)
    total_failures += f
    total_crashes += c

    # Part 2: value extraction.
    f, c = fuzz_values(rng, CASES)
    total_failures += f
    total_crashes += c

    print(
        f"done: {CASES} valid cases + {CASES} value cases, "
        f"{total_failures} mismatches, {total_crashes} crashes/timeouts"
    )
    return 1 if (total_failures or total_crashes) else 0


if __name__ == "__main__":
    sys.exit(main())
