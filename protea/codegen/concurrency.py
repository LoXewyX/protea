from __future__ import annotations

from typing import (
    Any,
)

from ..errors import (
    ProteaError,
)
from ..registers import (
    CALLEE_SAVED_TEMP_REGS,
)
from ..typesys import (
    is_integer_type,
    is_raw_pointer_type,
)
from .assembly import (
    _block_terminates,
)


class ConcurrencyMixin:
    def _find_spsc_cursor_plan(self, statements: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Find a safe single-handle SPSC loop whose local cursor can stay in a register.

        We deliberately restrict this to one stable channel variable and one
        direction per function. Mixed blocking operations, reassigned handles,
        nested/repeated initializers, and non-loop uses keep the conservative
        memory-backed lowering.
        """
        if int(self.compiler.program.get("_opt_level", 1)) < 3:
            return None

        fast_links = {
            "protea_channel_spsc_spin_send": "send",
            "protea_channel_spsc_spin_send_unchecked": "send",
            "protea_channel_spsc_try_send": "send",
            "protea_channel_spsc_try_send_unchecked": "send",
            "protea_channel_spsc_spin_recv": "recv",
            "protea_channel_spsc_spin_recv_unchecked": "recv",
            "protea_channel_spsc_try_recv": "recv",
        }
        selected_calls: list[tuple[str, str, int]] = []
        other_spsc_accesses: list[tuple[str, str]] = []
        opaque_channel_escape = False
        lifecycle_or_spawn_calls = {
            "protea_channel_close",
            "protea_channel_free",
            "protea_thread_spawn",
            "protea_thread_spawn_ptr",
        }

        def contains_channel_var(value: Any, name: str) -> bool:
            if isinstance(value, dict):
                if value.get("kind") == "var" and value.get("name") == name:
                    return True
                return any(contains_channel_var(child, name) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(contains_channel_var(child, name) for child in value)
            return False

        def walk(value: Any, loop_depth: int = 0, top_index: int = -1) -> None:
            nonlocal opaque_channel_escape
            if isinstance(value, dict):
                kind = value.get("kind")
                if kind == "call":
                    link_name = self._external_link_name(value)
                    args = value.get("args", [])
                    if link_name in fast_links:
                        selected_calls.append(
                            (
                                fast_links[link_name],
                                args[0].get("name")
                                if args and isinstance(args[0], dict) and args[0].get("kind") == "var"
                                else "",
                                top_index,
                            )
                        )
                    elif (
                        link_name.startswith("protea_channel_spsc_")
                        and args
                        and isinstance(args[0], dict)
                        and args[0].get("kind") == "var"
                    ):
                        other_spsc_accesses.append((link_name, args[0].get("name")))
                    # Passing the handle to an opaque function could mutate
                    # HEAD/TAIL behind the cached cursor. The thread-spawn
                    # handoff and lifecycle calls are known and do not mutate
                    # this endpoint's local sequence.
                    elif link_name not in lifecycle_or_spawn_calls and any(
                        contains_channel_var(arg, name) for arg in args for _direction, name, _index in selected_calls
                    ):
                        opaque_channel_escape = True
                next_depth = loop_depth + (1 if kind in ("while", "for", "for_in") else 0)
                for child in value.values():
                    walk(child, next_depth, top_index)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child, loop_depth, top_index)

        for index, statement in enumerate(statements):
            walk(statement, 0, index)

        if not selected_calls:
            return None
        directions = {direction for direction, _name, _index in selected_calls}
        channel_names = {name for _direction, name, _index in selected_calls}
        if len(directions) != 1 or len(channel_names) != 1:
            return None
        direction = next(iter(directions))
        channel_name = next(iter(channel_names))
        if not channel_name or channel_name not in self.vars:
            return None
        if any(not name for _direction, name, _index in selected_calls):
            return None
        if any(index < 0 for _direction, _name, index in selected_calls):
            return None
        if self._writes_local(statements, channel_name) or channel_name in self.address_taken_names:
            return None
        channel_info = self.vars[channel_name]
        if not is_raw_pointer_type(channel_info.get("type")):
            return None

        def is_direct_channel_alias(value: Any) -> bool:
            if not isinstance(value, dict):
                return False
            if value.get("kind") == "var":
                return value.get("name") == channel_name
            if value.get("kind") == "cast":
                return is_direct_channel_alias(value.get("value"))
            return False

        def has_channel_alias(value: Any) -> bool:
            if isinstance(value, dict):
                kind = value.get("kind")
                if kind == "var" and value.get("name") != channel_name and is_direct_channel_alias(value.get("init")):
                    return True
                if kind == "assign":
                    target = value.get("target", {})
                    if (
                        target.get("kind") == "var"
                        and target.get("name") != channel_name
                        and is_direct_channel_alias(value.get("value"))
                    ):
                        return True
                return any(has_channel_alias(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(has_channel_alias(child) for child in value)
            return False

        if has_channel_alias(statements):
            return None
        if other_spsc_accesses:
            # Any additional SPSC operation may alias this queue or another queue
            # in the same function; keep the fully conservative memory-backed path.
            return None

        # Re-check opaque calls now that the selected channel name is known; the
        # scanner may encounter an escape before the first fast operation.
        def has_opaque_escape(value: Any) -> bool:
            if isinstance(value, dict):
                if value.get("kind") == "call":
                    link_name = self._external_link_name(value)
                    args = value.get("args", [])
                    if (
                        link_name not in fast_links
                        and not link_name.startswith("protea_channel_spsc_")
                        and link_name not in lifecycle_or_spawn_calls
                        and any(contains_channel_var(arg, channel_name) for arg in args)
                    ):
                        return True
                return any(has_opaque_escape(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(has_opaque_escape(child) for child in value)
            return False

        if opaque_channel_escape or has_opaque_escape(statements):
            return None

        if channel_info.get("param"):
            init_index = -1
        else:
            declarations = [
                (index, statement)
                for index, statement in enumerate(statements)
                if statement.get("kind") == "var" and statement.get("name") == channel_name
            ]
            if len(declarations) != 1 or declarations[0][1].get("init") is None:
                return None
            init_index = declarations[0][0]
            if init_index >= min(index for _direction, _name, index in selected_calls):
                return None

        # All uses must occur inside loops; otherwise a cursor register offers
        # little benefit and the function may have other paths that need the
        # published value to be reloaded.
        if not self._all_spsc_calls_in_loop(statements, channel_name, fast_links):
            return None

        # A raw pointer remains nullable unless control flow has explicitly
        # rejected null.  When a top-level guard dominates every SPSC access,
        # the inlined operations do not need to repeat the same null test on
        # every item.  The channel is already proven stable above (no writes,
        # address-taking, aliases, or opaque escapes), so this fact remains
        # valid for the remainder of the function.
        first_call_index = min(index for _direction, _name, index in selected_calls)
        channel_nonnull = False
        for index, statement in enumerate(statements):
            if index >= first_call_index:
                break
            if statement.get("kind") != "if":
                continue
            condition = statement.get("cond", {})
            if condition.get("kind") != "binary" or condition.get("op") not in ("==", "!="):
                continue
            left, right = condition.get("left", {}), condition.get("right", {})
            if left.get("kind") == "null" and right.get("kind") == "var":
                left, right = right, left
            if not (left.get("kind") == "var" and left.get("name") == channel_name and right.get("kind") == "null"):
                continue
            yes_terminates = _block_terminates(statement.get("yes", []))
            no_terminates = _block_terminates(statement.get("no", []))
            # `if p == null { return; }` and `if p != null { } else { return; }`
            # both establish p != null on the continuing path.
            if (condition.get("op") == "==" and yes_terminates) or (condition.get("op") == "!=" and no_terminates):
                channel_nonnull = True
                break

        return {
            "channel": channel_name,
            "direction": direction,
            "reg": None,
            "init_index": init_index,
            "channel_nonnull": channel_nonnull,
        }

    def _all_spsc_calls_in_loop(
        self, statements: list[dict[str, Any]], channel_name: str, fast_links: dict[str, str]
    ) -> bool:
        found = False
        valid = True

        def walk(value: Any, loop_depth: int = 0) -> None:
            nonlocal found, valid
            if isinstance(value, dict):
                kind = value.get("kind")
                if kind == "call" and self._external_link_name(value) in fast_links:
                    args = value.get("args", [])
                    if args and args[0].get("kind") == "var" and args[0].get("name") == channel_name:
                        found = True
                        if loop_depth <= 0:
                            valid = False
                next_depth = loop_depth + (1 if kind in ("while", "for", "for_in") else 0)
                for child in value.values():
                    walk(child, next_depth)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child, loop_depth)

        walk(statements)
        return found and valid

    def _spsc_peer_volatile_loop(
        self, statements: list[dict[str, Any]], channel_name: str, fast_links: dict[str, str]
    ) -> dict[str, Any] | None:
        """Return one simple while-loop where R11 can hold the peer cursor.

        R11 is caller-saved, so this is allowed only when the loop contains no
        non-SPSC calls and no expression forms whose lowering uses R11 as a
        scratch register. The peer cursor is initialized in the loop preheader,
        after any calls before the loop, and remains live only through that loop.
        """
        allowed_binary = {
            "+",
            "-",
            "*",
            "&",
            "|",
            "^",
            "<<",
            ">>",
            "==",
            "!=",
            "<",
            "<=",
            ">",
            ">=",
            "&&",
            "||",
            "and",
            "or",
        }
        allowed_unary = {"+", "-", "!", "not", "~"}

        def safe_expr(node: Any) -> bool:
            if not isinstance(node, dict):
                return True
            kind = node.get("kind")
            if kind in {"var", "int", "bool", "char", "string", "null"}:
                return True
            if kind == "unary":
                return node.get("op") in allowed_unary and safe_expr(node.get("value"))
            if kind == "binary":
                return node.get("op") in allowed_binary and safe_expr(node.get("left")) and safe_expr(node.get("right"))
            if kind == "compare_chain":
                operands = node.get("operands", [])
                if len(operands) != 2 or not all(safe_expr(item) for item in operands):
                    return False
                left = self._simple_compare_operand(operands[0])
                right = self._simple_compare_operand(operands[1])
                return left is not None and right is not None and not (left[0] == "mem" and right[0] == "mem")
            if kind == "call":
                link_name = self._external_link_name(node)
                args = node.get("args", [])
                # thread::spin_loop is lowered directly to PAUSE by gen_expr;
                # it is not an opaque call and does not clobber cached registers.
                if link_name == "protea_thread_spin_loop":
                    return not args
                return (
                    link_name in fast_links
                    and bool(args)
                    and args[0].get("kind") == "var"
                    and args[0].get("name") == channel_name
                    and all(safe_expr(arg) for arg in args)
                )
            return False

        def safe_stmt(stmt: Any) -> bool:
            if not isinstance(stmt, dict):
                return False
            kind = stmt.get("kind")
            if kind == "var":
                return stmt.get("init") is None or safe_expr(stmt.get("init"))
            if kind == "assign":
                return stmt.get("target", {}).get("kind") == "var" and safe_expr(stmt.get("value"))
            if kind == "assign_multi":
                return safe_expr(stmt.get("value"))
            if kind == "expr":
                return safe_expr(stmt.get("value"))
            if kind == "if":
                return (
                    safe_expr(stmt.get("cond"))
                    and all(safe_stmt(x) for x in stmt.get("yes", []))
                    and all(safe_stmt(x) for x in stmt.get("no", []))
                )
            if kind == "while":
                return safe_expr(stmt.get("cond")) and all(safe_stmt(x) for x in stmt.get("body", []))
            if kind in {"break", "skip"}:
                # Loop-control branches do not mutate the reserved SPSC
                # cursor/metadata registers. Accept them so a fixed-count
                # consumer can express its retry as `while true { ... if ok
                # { break; } pause; }` without losing preloaded state.
                return True
            if kind == "ret":
                return stmt.get("value") is None or safe_expr(stmt.get("value"))
            return False

        candidates: list[dict[str, Any]] = []

        def contains_fast_call(value: Any) -> bool:
            if isinstance(value, dict):
                if value.get("kind") == "call" and self._external_link_name(value) in fast_links:
                    args = value.get("args", [])
                    return bool(args and args[0].get("kind") == "var" and args[0].get("name") == channel_name)
                return any(contains_fast_call(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return any(contains_fast_call(child) for child in value)
            return False

        def count_fast(value: Any) -> int:
            if isinstance(value, dict):
                own = int(
                    value.get("kind") == "call"
                    and self._external_link_name(value) in fast_links
                    and bool(value.get("args"))
                    and value["args"][0].get("kind") == "var"
                    and value["args"][0].get("name") == channel_name
                )
                return own + sum(count_fast(child) for child in value.values())
            if isinstance(value, (list, tuple)):
                return sum(count_fast(child) for child in value)
            return 0

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                if value.get("kind") == "while" and contains_fast_call(value.get("body", [])):
                    candidates.append(value)
                for child in value.values():
                    walk(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    walk(child)

        walk(statements)
        total_fast_calls = count_fast(statements)
        # A try/retry pattern often has an outer transfer-count loop and an
        # inner full/empty retry loop. Prefer the outermost safe loop containing
        # every endpoint access so the handle, ring base, mask, and peer cursor
        # stay live across both loops.
        for loop in candidates:
            if count_fast(loop) != total_fast_calls:
                continue
            if safe_expr(loop.get("cond")) and all(safe_stmt(x) for x in loop.get("body", [])):
                return loop
        return None

    def _spsc_cursor_for_call(self, node: dict[str, Any], direction: str) -> str | None:
        plan = self.spsc_cursor_plan
        if plan is None or plan.get("direction") != direction:
            return None
        args = node.get("args", [])
        if args and args[0].get("kind") == "var" and args[0].get("name") == plan["channel"]:
            return plan.get("reg")
        return None

    def _spsc_peer_cursor_for_call(self, node: dict[str, Any], direction: str) -> str | None:
        plan = self.spsc_cursor_plan
        if plan is None or plan.get("direction") != direction:
            return None
        args = node.get("args", [])
        if args and args[0].get("kind") == "var" and args[0].get("name") == plan["channel"]:
            return plan.get("peer_reg")
        return None

    def _spsc_channel_preloaded_for_call(self, node: dict[str, Any]) -> bool:
        plan = self.spsc_cursor_plan
        if plan is None or not plan.get("channel_init_loop_id"):
            return False
        args = node.get("args", [])
        return bool(
            args
            and args[0].get("kind") == "var"
            and args[0].get("name") == plan["channel"]
            and self._external_link_name(node)
            in {
                "protea_channel_spsc_spin_send",
                "protea_channel_spsc_spin_send_unchecked",
                "protea_channel_spsc_try_send",
                "protea_channel_spsc_try_send_unchecked",
                "protea_channel_spsc_spin_recv",
                "protea_channel_spsc_spin_recv_unchecked",
                "protea_channel_spsc_try_recv",
            }
        )

    def _spsc_direct_receive_result_registers(self, statement: dict[str, Any]) -> tuple[str, str | None] | None:
        """Select local registers for a hot SPSC receive tuple assignment.

        The optimized form requires a register-backed value destination and an
        eligible preloaded SPSC loop. Try-receive and spin-receive can write
        both destinations; when the availability result is discarded,
        spin-receive writes only the value. Compiler-owned cursor/cache/metadata
        registers are never reused. Other calls retain the public RAX/RDX ABI.
        """
        value_node = statement.get("value", {})
        if value_node.get("kind") != "call":
            return None
        link_name = self._external_link_name(value_node)
        if link_name not in {
            "protea_channel_spsc_try_recv",
            "protea_channel_spsc_spin_recv",
            "protea_channel_spsc_spin_recv_unchecked",
        }:
            return None
        if not self._spsc_channel_preloaded_for_call(value_node):
            return None
        targets = statement.get("targets", [])
        if len(targets) != 2 or targets[0].get("name") == "_":
            return None
        value_info = self.lookup(targets[0]["name"])
        if value_info.get("type") != "i64":
            return None
        value_reg = value_info.get("reg")
        if value_reg not in CALLEE_SAVED_TEMP_REGS:
            return None
        plan = self.spsc_cursor_plan or {}
        reserved = {
            reg
            for reg in (
                plan.get("reg"),
                plan.get("peer_reg"),
                plan.get("mask_reg"),
                plan.get("capacity_reg"),
            )
            if reg
        }
        if value_reg in reserved:
            return None
        if (
            link_name
            in {
                "protea_channel_spsc_spin_recv",
                "protea_channel_spsc_spin_recv_unchecked",
            }
            and targets[1].get("name") == "_"
        ):
            return value_reg, None

        if targets[1].get("name") == "_":
            return None
        available_info = self.lookup(targets[1]["name"])
        if available_info.get("type") != "bool":
            return None
        available_reg = available_info.get("reg")
        if available_reg not in {"rbx", *CALLEE_SAVED_TEMP_REGS}:
            return None
        if value_reg == available_reg or available_reg in reserved:
            return None
        return value_reg, available_reg

    def _spsc_loop_preserves_metadata_registers(self, loop_node: dict[str, Any]) -> bool:
        """Whether the recognized call-free SPSC loop leaves R8/RDX/R10 intact.

        The invariant metadata preloads are deliberately conservative: only
        ordinary scalar expressions with an immediate/register RHS are
        accepted. Division, complex operands, large immediates and annotated
        lowering patterns are excluded because existing code generation may
        use R10/R11/RDX as scratch.
        """
        allowed_binary = {
            "+",
            "-",
            "*",
            "&",
            "|",
            "^",
            "<<",
            ">>",
            ">>>",
            "==",
            "!=",
            "<",
            "<=",
            ">",
            ">=",
        }
        allowed_unary = {"+", "-", "!", "not", "~"}

        def safe_expr(node: Any) -> bool:
            if not isinstance(node, dict):
                return False
            if any(
                key in node
                for key in (
                    "_affine_state_step_expr",
                    "_vectorized",
                    "_simd",
                    "_range_to_array",
                    "_string_to_str_view",
                )
            ):
                return False
            kind = node.get("kind")
            if kind == "var":
                name = node.get("name")
                info = self.vars.get(name, {}) if isinstance(name, str) else {}
                typ = node.get("_type", info.get("type"))
                return is_integer_type(typ) or typ in ("bool", "char")
            if kind in {"bool", "null"}:
                return True
            if kind in {"int", "char"}:
                value = int(node.get("value", 0))
                return -(1 << 31) <= value < (1 << 31)
            if kind == "unary":
                return node.get("op") in allowed_unary and safe_expr(node.get("value"))
            if kind == "binary":
                if node.get("op") not in allowed_binary:
                    return False
                right = node.get("right")
                # All supported scalar lowering paths with a RHS use either a
                # register or a sign-extended imm32; larger constants can use
                # R10/R11 and would corrupt a preloaded cursor/mask.
                if not isinstance(right, dict) or right.get("kind") not in {"var", "int", "bool", "char", "null"}:
                    return False
                if right.get("kind") in {"int", "char"}:
                    value = int(right.get("value", 0))
                    if not -(1 << 31) <= value < (1 << 31):
                        return False
                if node.get("op") in {"==", "!=", "<", "<=", ">", ">="}:
                    left_operand = self._simple_compare_operand(node.get("left", {}))
                    right_operand = self._simple_compare_operand(right)
                    if (
                        left_operand is None
                        or right_operand is None
                        or (left_operand[0] == "mem" and right_operand[0] == "mem")
                    ):
                        return False
                return safe_expr(node.get("left"))
            if kind == "compare_chain":
                operands = node.get("operands", [])
                return len(operands) == 2 and all(safe_expr(item) for item in operands)
            if kind == "call":
                fast_links = {
                    "protea_channel_spsc_spin_send",
                    "protea_channel_spsc_spin_send_unchecked",
                    "protea_channel_spsc_try_send",
                    "protea_channel_spsc_try_send_unchecked",
                    "protea_channel_spsc_spin_recv",
                    "protea_channel_spsc_spin_recv_unchecked",
                    "protea_channel_spsc_try_recv",
                }
                args = node.get("args", [])
                link_name = self._external_link_name(node)
                if link_name == "protea_thread_spin_loop":
                    return not args
                return (
                    link_name in fast_links
                    and bool(args)
                    and args[0].get("kind") == "var"
                    and args[0].get("name") == self.spsc_cursor_plan["channel"]
                    and all(safe_expr(arg) for arg in args[1:])
                )
            return False

        def safe_stmt(stmt: Any) -> bool:
            if not isinstance(stmt, dict):
                return False
            kind = stmt.get("kind")
            if kind == "var":
                return stmt.get("init") is None or safe_expr(stmt.get("init"))
            if kind == "assign":
                return stmt.get("target", {}).get("kind") == "var" and safe_expr(stmt.get("value"))
            if kind == "assign_multi":
                return safe_expr(stmt.get("value"))
            if kind == "expr":
                return safe_expr(stmt.get("value"))
            if kind == "if":
                return (
                    safe_expr(stmt.get("cond"))
                    and all(safe_stmt(item) for item in stmt.get("yes", []))
                    and all(safe_stmt(item) for item in stmt.get("no", []))
                )
            if kind == "while":
                return safe_expr(stmt.get("cond")) and all(safe_stmt(item) for item in stmt.get("body", []))
            if kind in {"break", "skip"}:
                # Loop-control branches do not mutate the reserved SPSC
                # cursor/metadata registers. Accept them so a fixed-count
                # consumer can express its retry as `while true { ... if ok
                # { break; } pause; }` without losing preloaded state.
                return True
            if kind == "ret":
                return stmt.get("value") is None or safe_expr(stmt.get("value"))
            return False

        condition = loop_node.get("cond")
        body = loop_node.get("body", [])
        return safe_expr(condition) and all(safe_stmt(item) for item in body)

    def _emit_spsc_peer_cursor_preheader(self, loop_node: dict[str, Any]) -> None:
        plan = self.spsc_cursor_plan
        if plan is None:
            return
        init_channel = plan.get("channel_init_loop_id") == id(loop_node)
        init_peer = plan.get("peer_reg") == "r11" and plan.get("peer_init_loop_id") == id(loop_node)
        if not init_channel and not init_peer:
            return
        info = self.lookup(plan["channel"])
        if info.get("reg"):
            self.emit(f"mov r9, {info['reg']}")
        elif info.get("arg_reg"):
            self.emit(f"mov r9, {info['arg_reg']}")
        else:
            self.emit(f"mov r9, qword [rbp - {info['offset']}]")
        if init_channel:
            # RDI is not used by the recognized scalar/call-free loop. Keep
            # the contiguous ring base there so each item needs no LEA.
            self.emit("lea rdi, [r9 + 512]")
            mask_reg = plan.get("mask_reg")
            capacity_reg = plan.get("capacity_reg")
            if mask_reg or capacity_reg:
                ready = self.label("spsc_metadata_preheader_done")
                if not plan.get("channel_nonnull"):
                    self.emit("test r9, r9")
                    self.emit(f"jz {ready}")
                if mask_reg:
                    self.emit(f"mov {mask_reg}, qword [r9 + 96]")
                if capacity_reg:
                    self.emit(f"mov {capacity_reg}, qword [r9 + 88]")
                if not plan.get("channel_nonnull"):
                    self.emit(ready + ":")
        if init_peer:
            peer_offset = 384 if plan["direction"] == "send" else 448
            ready = self.label("spsc_peer_cursor_preheader_done")
            self.emit("xor r11d, r11d")
            if not plan.get("channel_nonnull"):
                self.emit("test r9, r9")
                self.emit(f"jz {ready}")
            self.emit(f"mov r11, qword [r9 + {peer_offset}]")
            if not plan.get("channel_nonnull"):
                self.emit(ready + ":")

    def _emit_spsc_cursor_init(self, *, parameter: bool = False) -> None:
        plan = self.spsc_cursor_plan
        if plan is None:
            return
        channel_name = plan["channel"]
        info = self.lookup(channel_name)
        reg = plan["reg"]
        peer_reg = plan.get("peer_reg")
        self.emit("xor " + reg + ", " + reg)
        if peer_reg and peer_reg != "r11":
            self.emit("xor " + peer_reg + ", " + peer_reg)
        if info.get("reg"):
            self.emit(f"mov r9, {info['reg']}")
        elif info.get("arg_reg"):
            self.emit(f"mov r9, {info['arg_reg']}")
        elif info.get("param") or not parameter:
            self.emit(f"mov r9, qword [rbp - {info['offset']}]")
        else:
            return
        ready = self.label("spsc_cursor_init_done")
        self.emit("test r9, r9")
        self.emit(f"jz {ready}")
        own_offset = 192 if plan["direction"] == "send" else 128
        peer_offset = 384 if plan["direction"] == "send" else 448
        self.emit(f"mov {reg}, qword [r9 + {own_offset}]")
        if peer_reg and peer_reg != "r11":
            self.emit(f"mov {peer_reg}, qword [r9 + {peer_offset}]")
        self.emit(ready + ":")

    def _spsc_retry_availability_names(self, statements: list[dict[str, Any]]) -> set[str]:
        """Availability flags of SPSC retry loops that codegen fuses away.

        ``while true { value, ok = try_recv(); if ok { break }; spin_loop() }``
        is lowered to a branchy poll that never assigns ``ok``. Reserving a
        register for it would otherwise displace the loop's accumulator.
        """
        names: set[str] = set()

        def walk(items: list[dict[str, Any]]) -> None:
            for st in items:
                kind = st.get("kind")
                if kind == "while":
                    body = st.get("body", [])
                    cond = st.get("cond", {})
                    if cond.get("kind") == "bool" and cond.get("value") and len(body) == 3:
                        receive, break_if, pause = body
                        call = receive.get("value", {})
                        targets = receive.get("targets", [])
                        if (
                            receive.get("kind") == "assign_multi"
                            and break_if.get("kind") == "if"
                            and call.get("kind") == "call"
                            and self._external_link_name(call) == "protea_channel_spsc_try_recv"
                            and len(targets) == 2
                            and targets[0].get("kind") == "var"
                            and targets[1].get("kind") == "var"
                        ):
                            available_name = targets[1]["name"]
                            condition = break_if.get("cond", {})
                            pause_call = pause.get("value", {}) if pause.get("kind") == "expr" else {}
                            if (
                                condition.get("kind") == "var"
                                and condition.get("name") == available_name
                                and not break_if.get("no")
                                and len(break_if.get("yes", [])) == 1
                                and break_if["yes"][0].get("kind") == "break"
                                and pause_call.get("kind") == "call"
                                and self._external_link_name(pause_call) == "protea_thread_spin_loop"
                                and not pause_call.get("args")
                                and not self._has_var_read_outside_node(
                                    self.fn.get("body", []), available_name, condition
                                )
                            ):
                                names.add(available_name)
                    walk(body)
                elif kind == "if":
                    walk(st.get("yes", []))
                    walk(st.get("no", []))
                elif kind == "block" or kind in ("for", "for_in"):
                    walk(st.get("body", []))

        walk(statements)
        return names

    def _slab_table_reg_for_call(self, node: dict[str, Any]) -> tuple[str, str | None, str | None] | None:
        if not self.loop_slab_table_regs:
            return None
        if self._external_link_name(node) not in {
            "protea_slab_insert",
            "protea_slab_get",
            "protea_slab_remove",
        }:
            return None
        args = node.get("args", [])
        if not args or args[0].get("kind") != "var":
            return None
        table_name = args[0].get("name")
        for name, reg, reload, free_head_reg in reversed(self.loop_slab_table_regs):
            if name == table_name:
                return reg, reload, free_head_reg
        return None

    def _emit_slab_inline(
        self,
        link_name: str,
        table_reg: str | None = None,
        table_reload: str | None = None,
        free_head_reg: str | None = None,
    ) -> None:
        """Inline the hot path of the generational slot-table runtime.

        An entity-table loop calls `insert`/`get`/`remove` once per element.
        Each runtime entry is a small leaf, so the call/return and its argument
        staging cost more than the work itself. The success path is emitted
        here; a null table, a stale handle, or free-list exhaustion still calls
        the runtime, so error codes and growth behavior are unchanged. Only the
        scratch registers at a call site (RAX, RCX, RDX, R8, R9) are used, so
        RDI/RSI still carry the runtime arguments for that slow path.
        """
        self.slab_inline_id += 1
        slow = f".L_{self.name}_slab_slow_{self.slab_inline_id}"
        done = f".L_{self.name}_slab_done_{self.slab_inline_id}"
        table = table_reg or "rdi"
        sentinel = table_reg is not None and table_reg in self.slab_sentinel_regs
        if link_name == "protea_slab_get":
            if not sentinel:
                self.emit(f"test {table}, {table}")
                self.emit(f"jz {slow}")
            self.emit("mov rax, rsi")
            self.emit("shr rax, 32")
            self.emit(f"jz {slow}")
            self.emit("mov r8d, esi")
            self.emit(f"cmp r8, qword [{table} + 16]")
            self.emit(f"jae {slow}")
            self.emit(f"mov r9, qword [{table}]")
            self.emit("shl r8, 4")
            self.emit("cmp qword [r9 + r8 + 8], rax")
            self.emit(f"jne {slow}")
            self.emit("mov rax, qword [r9 + r8]")
            self.emit("xor edx, edx")
        elif link_name == "protea_slab_insert":
            if not sentinel:
                self.emit(f"test {table}, {table}")
                self.emit(f"jz {slow}")
            self.emit(f"mov r8, qword [{table} + 24]")
            self.emit("test r8, r8")
            self.emit(f"js {slow}")
            self.emit(f"mov r9, qword [{table}]")
            self.emit("mov rcx, r8")
            self.emit("shl rcx, 4")
            self.emit("mov rdx, qword [r9 + rcx]")
            self.emit(f"mov qword [{table} + 24], rdx")
            self.emit("mov qword [r9 + rcx], rsi")
            self.emit(f"mov rax, qword [{table} + 40]")
            self.emit("mov qword [r9 + rcx + 8], rax")
            self.emit(f"inc qword [{table} + 40]")
            self.emit("shl rax, 32")
            self.emit("or rax, r8")
            self.emit(f"inc qword [{table} + 32]")
        else:
            if not sentinel:
                self.emit(f"test {table}, {table}")
                self.emit(f"jz {slow}")
            self.emit("mov rax, rsi")
            self.emit("shr rax, 32")
            self.emit(f"jz {slow}")
            self.emit("mov r8d, esi")
            self.emit(f"cmp r8, qword [{table} + 16]")
            self.emit(f"jae {slow}")
            self.emit(f"mov r9, qword [{table}]")
            self.emit("mov rcx, r8")
            self.emit("shl rcx, 4")
            self.emit("cmp qword [r9 + rcx + 8], rax")
            self.emit(f"jne {slow}")
            self.emit("mov rax, qword [r9 + rcx]")
            if free_head_reg:
                self.emit(f"mov qword [r9 + rcx], {free_head_reg}")
                self.emit(f"mov {free_head_reg}, r8")
            else:
                self.emit(f"mov rdx, qword [{table} + 24]")
                self.emit("mov qword [r9 + rcx], rdx")
                self.emit(f"mov qword [{table} + 24], r8")
            self.emit("mov qword [r9 + rcx + 8], 0")
            self.emit(f"dec qword [{table} + 32]")
            self.emit("xor edx, edx")
        self.deferred_slab_blocks.append((slow, done, link_name, table_reg, table_reload, free_head_reg, sentinel))
        self.emit(f"{done}:")

    def _emit_spsc_send_inline(self, name: str) -> None:
        """Inline the uncontended SPSC send path; retain the blocking slow path.

        The channel header layout is shared with stdlib/std/channel/channel.asm. The TAIL
        publish is followed by a single locked XCHG on RECV_WAITERS, which is
        both the Store->Load barrier and the waiter handoff: publishing with
        MOV + MFENCE and then loading the waiter count costs measurably more
        than one RMW. A transient full interval is retried inline; closed,
        null, or persistently full channels fall back to the runtime
        implementation, which owns the long spin/FUTEX and close semantics.
        """
        slow = self.label("spsc_send_slow")
        fast = self.label("spsc_send_fast")
        done = self.label("spsc_send_done")

        # Reached only through a failure branch from the fast path. Keeping it
        # before the fast path lets a successful send fall through instead of
        # jumping over the cold call.
        self.emit(f"jmp {fast}")
        self.emit(slow + ":")
        self.emit("mov rdi, r9")
        self.emit("mov rsi, r8")
        self.call(name)
        self.emit(f"jmp {done}")
        self.emit(fast + ":")

        # ABI inputs: RDI=channel, RSI=value. Keep both across the fast path so
        # the cold fallback can call the existing blocking runtime function.
        self.emit("mov r9, rdi")
        self.emit("mov r8, rsi")
        self.emit("test r9, r9")
        self.emit(f"jz {slow}")
        self.emit("cmp dword [r9 + 32], 0")  # closed
        self.emit(f"jne {slow}")
        self.emit("mov r10, qword [r9 + 192]")  # producer-owned TAIL
        self.emit("mov rax, r10")
        self.emit("sub rax, qword [r9 + 384]")  # cached HEAD
        self.emit("cmp rax, qword [r9 + 88]")  # logical capacity
        has_space = self.label("spsc_send_has_space")
        self.emit(f"jb {has_space}")
        self.emit("mov rcx, qword [r9 + 128]")  # refresh consumer HEAD
        self.emit("mov qword [r9 + 384], rcx")
        self.emit("mov rax, r10")
        self.emit("sub rax, rcx")
        self.emit("cmp rax, qword [r9 + 88]")
        # A short full/empty interval is common when both endpoints run on
        # separate cores. Retry it here before paying the runtime call; the
        # fallback still owns long spins, close, and FUTEX wakeups. Keep this
        # below the runtime's own full-spin budget so blocking latency is not
        # materially extended.
        full_retry = self.label("spsc_send_full_retry")
        self.emit(f"jb {has_space}")
        self.emit("mov r11d, 128")
        self.emit(full_retry + ":")
        self.emit("pause")
        self.emit("mov rcx, qword [r9 + 128]")
        self.emit("mov qword [r9 + 384], rcx")
        self.emit("mov rax, r10")
        self.emit("sub rax, rcx")
        self.emit("cmp rax, qword [r9 + 88]")
        self.emit(f"jb {has_space}")
        self.emit("dec r11d")
        self.emit(f"jnz {full_retry}")
        self.emit(f"jmp {slow}")
        self.emit(has_space + ":")
        self.emit("mov rcx, r10")
        self.emit("and rcx, qword [r9 + 96]")  # ring mask
        # Fold the ring base into the addressing mode: one fewer instruction
        # on the uncontended store path.
        self.emit("mov qword [r9 + rcx * 8 + 512], r8")
        self.emit("inc r10")
        self.emit("mov qword [r9 + 192], r10")  # publish TAIL
        no_waiter = self.label("spsc_send_no_waiter")
        # Hopeful plain load: the fast path carries no Store->Load barrier. A
        # receiver that registers after this load is not woken by this message;
        # the runtime's bounded FUTEX_WAIT timeout covers that window.
        self.emit("cmp dword [r9 + 256], 0")  # registered receiver
        self.emit(f"je {no_waiter}")
        self.emit("xor eax, eax")
        self.emit("xchg dword [r9 + 256], eax")  # barrier + waiter handoff
        self.emit("test eax, eax")
        self.emit(f"jz {no_waiter}")
        self.emit("lock inc dword [r9 + 260]")  # receiver futex epoch
        self.emit("lea rdi, [r9 + 260]")
        self.emit("mov esi, 129")  # FUTEX_WAKE
        self.emit("mov edx, 1")
        self.emit("mov eax, 202")  # Linux x86-64 futex syscall
        self.emit("syscall")
        self.emit(no_waiter + ":")
        self.emit("mov eax, 1")
        self.emit(done + ":")

    def _emit_spsc_recv_inline(self, name: str) -> None:
        """Inline the SPSC receive fast path; block/close via runtime on empty.

        As on the send side, HEAD is published and then a single locked XCHG on
        SEND_WAITERS supplies both the Store->Load barrier and the waiter
        handoff. A transient empty interval is retried inline; closed, null, or
        persistently empty channels fall back to the runtime.
        """
        slow = self.label("spsc_recv_slow")
        fast = self.label("spsc_recv_fast")
        done = self.label("spsc_recv_done")
        no_waiter = self.label("spsc_recv_no_waiter")

        # The runtime fallback lives ahead of the hot path so a successful
        # receive falls through without jumping over the cold call.
        self.emit(f"jmp {fast}")
        self.emit(slow + ":")
        self.emit("mov rdi, r9")
        self.call(name)
        self.emit(f"jmp {done}")
        self.emit(fast + ":")

        # ABI input: RDI=channel. A null or empty handle uses the runtime path.
        self.emit("mov r9, rdi")
        self.emit("test r9, r9")
        self.emit(f"jz {slow}")
        self.emit("mov rax, qword [r9 + 128]")  # consumer-owned HEAD
        self.emit("mov r10, qword [r9 + 448]")  # cached producer TAIL
        self.emit("cmp rax, r10")
        has_data = self.label("spsc_recv_has_data")
        self.emit(f"jne {has_data}")
        self.emit("mov r10, qword [r9 + 192]")  # refresh producer TAIL
        self.emit("mov qword [r9 + 448], r10")
        self.emit("cmp rax, r10")
        self.emit(f"jne {has_data}")
        # Match the send-side short retry: absorb a transient empty interval
        # inline and leave long waits, close, and FUTEX handling to runtime.
        empty_retry = self.label("spsc_recv_empty_retry")
        self.emit("mov r11d, 128")
        self.emit(empty_retry + ":")
        self.emit("pause")
        self.emit("mov r10, qword [r9 + 192]")
        self.emit("mov qword [r9 + 448], r10")
        self.emit("cmp rax, r10")
        self.emit(f"jne {has_data}")
        self.emit("dec r11d")
        self.emit(f"jnz {empty_retry}")
        self.emit(f"jmp {slow}")
        self.emit(has_data + ":")
        self.emit("mov rcx, rax")
        self.emit("and rcx, qword [r9 + 96]")
        # Match the send side: fold the contiguous ring base into the load.
        self.emit("mov r8, qword [r9 + rcx * 8 + 512]")
        self.emit("inc rax")
        self.emit("mov qword [r9 + 128], rax")  # publish HEAD
        # Hopeful plain load: see the send side. A sender that registers after
        # this load is covered by the runtime's bounded FUTEX_WAIT timeout.
        self.emit("cmp dword [r9 + 320], 0")  # registered sender
        self.emit(f"je {no_waiter}")
        self.emit("xor eax, eax")
        self.emit("xchg dword [r9 + 320], eax")  # barrier + waiter handoff
        self.emit("test eax, eax")
        self.emit(f"jz {no_waiter}")
        self.emit("lock inc dword [r9 + 324]")  # sender futex epoch
        self.emit("lea rdi, [r9 + 324]")
        self.emit("mov esi, 129")  # FUTEX_WAKE
        self.emit("mov edx, 1")
        self.emit("mov eax, 202")  # Linux x86-64 futex syscall
        self.emit("syscall")
        self.emit(no_waiter + ":")
        self.emit("mov rax, r8")
        self.emit("mov edx, 1")
        self.emit(done + ":")

    def _emit_mpmc_send_inline(self, name: str) -> None:
        """Inline the uncontended MPMC/MPSC send fast path.

        Mirrors protea_channel_mpsc_send: reserve TAIL with CAS, publish the
        payload and then its packed sequence word, and wake a registered
        receiver. Null, closed, full, mode-1, or collided slots fall back to
        the runtime, which owns spinning, parking, and retry policy.
        """
        slow = self.label("mpmc_send_slow")
        done = self.label("mpmc_send_done")
        space = self.label("mpmc_send_space")
        slot_ready = self.label("mpmc_send_slot_ready")
        wake = self.label("mpmc_send_wake")
        lock_retry = self.label("mpmc_send_lock_retry")
        lock_spin = self.label("mpmc_send_lock_spin")
        locked = self.label("mpmc_send_locked")
        unlock = self.label("mpmc_send_unlock")
        success = self.label("mpmc_send_success")

        self.emit("mov r9, rdi")
        self.emit("mov r8, rsi")
        self.emit("test r9, r9")
        self.emit(f"jz {slow}")
        self.emit("cmp qword [r9 + 80], 2")
        self.emit(f"jb {slow}")  # mode < 2 use the runtime
        self.emit("cmp qword [r9 + 80], 3")
        self.emit(f"ja {slow}")  # mode > 3 use the runtime
        self.emit("mov r10, qword [r9 + 192]")  # producer-owned TAIL
        self.emit("bt r10, 63")
        self.emit(f"jc {slow}")  # closed: runtime returns false
        self.emit("mov rax, r10")
        self.emit("sub rax, qword [r9 + 384]")  # cached HEAD
        self.emit("cmp rax, qword [r9 + 0]")  # logical capacity
        self.emit(f"jb {space}")
        self.emit("mov rcx, qword [r9 + 128]")  # refresh exact HEAD
        self.emit("mov qword [r9 + 384], rcx")
        self.emit("mov rax, r10")
        self.emit("sub rax, rcx")
        self.emit("cmp rax, qword [r9 + 0]")
        self.emit(f"jae {slow}")  # full: runtime spins/parks
        self.emit(space + ":")
        self.emit("mov rcx, r10")
        self.emit("and rcx, qword [r9 + 96]")  # physical ring mask
        self.emit("mov r11, qword [r9 + 104]")  # packed payload+sequence slots
        self.emit("mov rax, rcx")
        self.emit("mov rcx, qword [r9 + 120]")  # per-channel slot stride shift
        self.emit("shl rax, cl")
        self.emit("add r11, rax")
        self.emit("mov rcx, r10")
        # Mode-2 (MPSC) slots are not recycled by the receiver, so skip the
        # sequence probe entirely. Mode-3 keeps the producer-owned sequence for
        # small rings (up to 128 slots); larger rings use the recycled-sequence
        # handshake, which measured faster once the producer runs far ahead.
        self.emit("cmp qword [r9 + 80], 2")
        self.emit(f"je {slot_ready}")
        self.emit("cmp qword [r9 + 0], 128")
        self.emit(f"jbe {slot_ready}")
        self.emit("cmp qword [r11], r10")
        self.emit(f"jne {slow}")
        self.emit(slot_ready + ":")
        self.emit("lea rdx, [r10 + 1]")
        self.emit("mov rax, r10")
        self.emit("lock cmpxchg qword [r9 + 192], rdx")
        self.emit(f"jne {slow}")  # lost reservation: runtime retries
        self.emit("mov qword [r11 + 8], r8")
        self.emit("lea rax, [r10 + 1]")
        self.emit("mov qword [r11], rax")
        self.emit("cmp dword [r9 + 320], 0")  # RECV_LOCK
        self.emit(f"jne {wake}")
        self.emit("cmp dword [r9 + 260], 0")  # RECV_WAITERS
        self.emit(f"je {success}")
        self.emit(wake + ":")
        self.emit(lock_retry + ":")
        self.emit("cmp dword [r9 + 320], 0")
        self.emit(f"jne {lock_spin}")
        self.emit("xor eax, eax")
        self.emit("mov edx, 1")
        self.emit("lock cmpxchg dword [r9 + 320], edx")
        self.emit(f"je {locked}")
        self.emit(lock_spin + ":")
        self.emit("pause")
        self.emit(f"jmp {lock_retry}")
        self.emit(locked + ":")
        self.emit("cmp dword [r9 + 260], 0")
        self.emit(f"je {unlock}")
        self.emit("inc dword [r9 + 264]")  # RECV_EPOCH
        self.emit("mov dword [r9 + 320], 0")
        self.emit("lea rdi, [r9 + 264]")
        self.emit("mov esi, 129")  # FUTEX_WAKE
        self.emit("mov edx, 1")
        self.emit("mov eax, 202")  # SYS_futex
        self.emit("syscall")
        self.emit(f"jmp {success}")
        self.emit(unlock + ":")
        self.emit("mov dword [r9 + 320], 0")
        self.emit(success + ":")
        self.emit("mov eax, 1")
        self.emit(f"jmp {done}")
        self.emit(slow + ":")
        self.emit("mov rdi, r9")
        self.emit("mov rsi, r8")
        self.call(name)
        self.emit(done + ":")

    def _emit_mpmc_recv_inline(self, name: str, *, cas_claim: bool = True) -> None:
        """Inline the uncontended MPMC/MPSC receive fast path.

        Mirrors protea_channel_mc_recv: load the packed payload when the slot
        sequence is ready, then claim HEAD with CAS and wake a registered
        sender. The constructor marks the channels whose receiver recycles the
        sequence word; only those (mode 3 above 128 slots) take the recycle
        path. The single-consumer MPSC mode keeps the sequence producer-owned,
        so it loads the payload before advancing HEAD and never recycles.
        Empty, null, mode-1, or lost claims fall back to the runtime, which
        blocks and retries with its futex protocol.
        """
        slow = self.label("mpmc_recv_slow")
        done = self.label("mpmc_recv_done")
        recycle_claim = self.label("mpmc_recv_recycle_claim")
        claimed = self.label("mpmc_recv_claimed")
        wake = self.label("mpmc_recv_wake")
        lock_retry = self.label("mpmc_recv_lock_retry")
        lock_spin = self.label("mpmc_recv_lock_spin")
        locked = self.label("mpmc_recv_locked")
        unlock = self.label("mpmc_recv_unlock")
        result = self.label("mpmc_recv_result")

        self.emit("mov r9, rdi")
        self.emit("test r9, r9")
        self.emit(f"jz {slow}")
        self.emit("cmp qword [r9 + 80], 2")
        self.emit(f"jb {slow}")
        self.emit("cmp qword [r9 + 80], 3")
        self.emit(f"ja {slow}")
        self.emit("mov rax, qword [r9 + 128]")  # consumer-claimed HEAD
        self.emit("mov rcx, rax")
        self.emit("and rcx, qword [r9 + 96]")
        self.emit("mov r11, qword [r9 + 104]")
        self.emit("mov r10, rcx")
        self.emit("mov rcx, qword [r9 + 120]")
        self.emit("shl r10, cl")
        self.emit("add r11, r10")
        self.emit("mov rcx, rax")
        self.emit("lea rdx, [rax + 1]")
        self.emit("cmp qword [r11], rdx")
        self.emit(f"jne {slow}")  # empty: runtime blocks
        # CHANNEL_RECYCLE_SEQ is computed once by the constructor: only mode-3
        # rings above 128 slots recycle the sequence word. Replacing the
        # capacity test keeps the hot path's instruction count unchanged while
        # sending mode 2 (whose producer skips the sequence probe and whose
        # receiver must not recycle) through the producer-owned small path.
        self.emit("cmp dword [r9 + 124], 0")
        self.emit(f"jne {recycle_claim}")
        # Small-ring fast path: load before claiming HEAD so a published HEAD
        # implies the payload was read; the sequence stays producer-owned.
        self.emit("mov r8, qword [r11 + 8]")
        if cas_claim:
            self.emit("lock cmpxchg qword [r9 + 128], rdx")
            self.emit(f"jne {slow}")  # lost claim: runtime retries
        else:
            self.emit("mov qword [r9 + 128], rdx")  # sole consumer owns HEAD
        self.emit(f"jmp {claimed}")
        self.emit(recycle_claim + ":")
        # Larger rings keep the original claim order and recycle the sequence
        # word for the producer's slot-ownership check.
        if cas_claim:
            self.emit("lock cmpxchg qword [r9 + 128], rdx")
            self.emit(f"jne {slow}")  # lost claim: runtime retries
        else:
            self.emit("mov qword [r9 + 128], rdx")  # sole consumer owns HEAD
        self.emit("mov r8, qword [r11 + 8]")
        self.emit("add rax, qword [r9 + 88]")  # physical ring capacity
        self.emit("mov qword [r11], rax")
        self.emit(claimed + ":")
        self.emit("cmp dword [r9 + 320], 0")  # RECV_LOCK
        self.emit(f"jne {wake}")
        self.emit("cmp dword [r9 + 324], 0")  # SEND_WAITERS
        self.emit(f"je {result}")
        self.emit(wake + ":")
        self.emit(lock_retry + ":")
        self.emit("cmp dword [r9 + 320], 0")
        self.emit(f"jne {lock_spin}")
        self.emit("xor eax, eax")
        self.emit("mov edx, 1")
        self.emit("lock cmpxchg dword [r9 + 320], edx")
        self.emit(f"je {locked}")
        self.emit(lock_spin + ":")
        self.emit("pause")
        self.emit(f"jmp {lock_retry}")
        self.emit(locked + ":")
        self.emit("cmp dword [r9 + 324], 0")
        self.emit(f"je {unlock}")
        self.emit("inc dword [r9 + 328]")  # SEND_EPOCH
        self.emit("mov dword [r9 + 320], 0")
        self.emit("lea rdi, [r9 + 328]")
        self.emit("mov esi, 129")  # FUTEX_WAKE
        self.emit("mov edx, 1")
        self.emit("mov eax, 202")  # SYS_futex
        self.emit("syscall")
        self.emit(f"jmp {result}")
        self.emit(unlock + ":")
        self.emit("mov dword [r9 + 320], 0")
        self.emit(result + ":")
        self.emit("mov rax, r8")
        self.emit("mov edx, 1")
        self.emit(f"jmp {done}")
        self.emit(slow + ":")
        self.emit("mov rdi, r9")
        self.call(name)
        self.emit(done + ":")

    def _emit_spsc_try_send_inline(
        self,
        cursor_reg: str | None = None,
        peer_cursor_reg: str | None = None,
        *,
        channel_preloaded: bool = False,
        mask_reg: str | None = None,
        capacity_reg: str | None = None,
        check_closed: bool = True,
        check_null: bool = True,
        value_reg: str | None = None,
        branch_target: str | None = None,
        branch_on_success: bool = True,
        failure_target: str | None = None,
    ) -> None:
        """Inline nonblocking SPSC send; full/closed/null returns false.

        No waiter protocol is needed because this API never sleeps and never
        promises to wake the peer. Aligned MOV operations provide x86-64 TSO
        release ordering for the slot-before-TAIL publication.
        """
        fail = failure_target or self.label("spsc_try_send_fail")
        has_space = self.label("spsc_try_send_has_space")
        done = self.label("spsc_try_send_done")
        if not channel_preloaded:
            self.emit("mov r9, rdi")
            if value_reg is None:
                self.emit("mov r8, rsi")
        if check_null:
            self.emit("test r9, r9")
            self.emit(f"jz {fail}")
        if check_closed:
            self.emit("cmp dword [r9 + 32], 0")
            self.emit(f"jne {fail}")
        cursor_value_reg = cursor_reg or "r10"
        if cursor_reg is None:
            self.emit("mov r10, qword [r9 + 192]")
        self.emit(f"mov rax, {cursor_value_reg}")
        self.emit(f"sub rax, {peer_cursor_reg}" if peer_cursor_reg else "sub rax, qword [r9 + 384]")
        self.emit(f"cmp rax, {capacity_reg}" if capacity_reg else "cmp rax, qword [r9 + 88]")
        self.emit(f"jb {has_space}")
        if peer_cursor_reg:
            self.emit(f"mov {peer_cursor_reg}, qword [r9 + 128]")
            self.emit(f"mov rax, {cursor_value_reg}")
            self.emit(f"sub rax, {peer_cursor_reg}")
        else:
            self.emit("mov rcx, qword [r9 + 128]")
            self.emit("mov qword [r9 + 384], rcx")
            self.emit(f"mov rax, {cursor_value_reg}")
            self.emit("sub rax, rcx")
        self.emit(f"cmp rax, {capacity_reg}" if capacity_reg else "cmp rax, qword [r9 + 88]")
        self.emit(f"jae {fail}")
        self.emit(has_space + ":")
        self.emit(f"mov rcx, {cursor_value_reg}")
        self.emit(f"and rcx, {mask_reg}" if mask_reg else "and rcx, qword [r9 + 96]")
        payload_reg = value_reg or ("rsi" if channel_preloaded else "r8")
        if channel_preloaded:
            self.emit(f"mov qword [rdi + rcx * 8], {payload_reg}")
        else:
            self.emit("lea rdx, [r9 + 512]")
            self.emit(f"mov qword [rdx + rcx * 8], {payload_reg}")
        self.emit(f"inc {cursor_value_reg}")
        self.emit(f"mov qword [r9 + 192], {cursor_value_reg}")
        if failure_target is not None:
            # Every failure branch targets the caller's cold retry block. The
            # success path falls through without materializing a result, which
            # removes one unconditional branch from the hot loop.
            return
        if branch_target is not None and branch_on_success:
            # In a condition such as `while not spsc_try_send(...)`, success
            # exits the retry loop. Branch directly instead of materializing
            # true in EAX and testing it again at the caller.
            self.emit(f"jmp {branch_target}")
            self.emit(fail + ":")
            self.emit(done + ":")
            return
        if branch_target is not None:
            # The caller wants to branch on failure: successful sends continue
            # into the body, while a full/closed/null result takes the target.
            self.emit(f"jmp {done}")
            self.emit(fail + ":")
            self.emit(f"jmp {branch_target}")
            self.emit(done + ":")
            return
        self.emit("mov eax, 1")
        self.emit(f"jmp {done}")
        self.emit(fail + ":")
        self.emit("xor eax, eax")
        self.emit(done + ":")

    def _emit_spsc_try_recv_inline(
        self,
        cursor_reg: str | None = None,
        peer_cursor_reg: str | None = None,
        *,
        channel_preloaded: bool = False,
        mask_reg: str | None = None,
        check_null: bool = True,
        value_dest_reg: str | None = None,
        available_dest_reg: str | None = None,
        branch_on_success: str | None = None,
        failure_target: str | None = None,
    ) -> None:
        """Inline nonblocking SPSC receive; empty/null returns (0, false).

        ``branch_on_success`` is reserved for a proven fixed-count polling
        loop whose only use of the availability result is to break. In that
        form, a successful receive branches directly to the loop exit and an
        empty receive falls through to the caller's PAUSE/retry sequence.
        """
        empty = failure_target or self.label("spsc_try_recv_empty")
        has_data = self.label("spsc_try_recv_has_data")
        done = self.label("spsc_try_recv_done")
        if not channel_preloaded:
            self.emit("mov r9, rdi")
        if check_null:
            self.emit("test r9, r9")
            self.emit(f"jz {empty}")
        cursor_value_reg = cursor_reg or "rax"
        if cursor_reg is None:
            self.emit("mov rax, qword [r9 + 128]")
        peer_scratch = "r11" if mask_reg == "r10" else "r10"
        if peer_cursor_reg:
            self.emit(f"cmp {cursor_value_reg}, {peer_cursor_reg}")
        else:
            self.emit(f"mov {peer_scratch}, qword [r9 + 448]")
            self.emit(f"cmp {cursor_value_reg}, {peer_scratch}")
        self.emit(f"jne {has_data}")
        if peer_cursor_reg:
            self.emit(f"mov {peer_cursor_reg}, qword [r9 + 192]")
            self.emit(f"cmp {cursor_value_reg}, {peer_cursor_reg}")
        else:
            self.emit(f"mov {peer_scratch}, qword [r9 + 192]")
            self.emit(f"mov qword [r9 + 448], {peer_scratch}")
            self.emit(f"cmp {cursor_value_reg}, {peer_scratch}")
        self.emit(f"je {empty}")
        self.emit(has_data + ":")
        self.emit(f"mov rcx, {cursor_value_reg}")
        self.emit(f"and rcx, {mask_reg}" if mask_reg else "and rcx, qword [r9 + 96]")
        accumulate_reg = self.spsc_accumulate_reg
        if accumulate_reg is not None and value_dest_reg:
            if channel_preloaded:
                self.emit(f"add {accumulate_reg}, qword [rdi + rcx * 8]")
            else:
                self.emit("lea rdx, [r9 + 512]")
                self.emit(f"add {accumulate_reg}, qword [rdx + rcx * 8]")
        elif value_dest_reg:
            if channel_preloaded:
                self.emit(f"mov {value_dest_reg}, qword [rdi + rcx * 8]")
            else:
                self.emit("lea rdx, [r9 + 512]")
                self.emit(f"mov {value_dest_reg}, qword [rdx + rcx * 8]")
        elif channel_preloaded:
            self.emit("mov r8, qword [rdi + rcx * 8]")
        else:
            self.emit("lea rdx, [r9 + 512]")
            self.emit("mov r8, qword [rdx + rcx * 8]")
        self.emit(f"inc {cursor_value_reg}")
        self.emit(f"mov qword [r9 + 128], {cursor_value_reg}")
        if failure_target is not None:
            # The caller owns the cold empty/retry block. A successful receive
            # falls through so the hot loop needs no result or branch.
            return
        if branch_on_success is not None:
            # The only consumer of the availability result is a break from
            # the retry loop.  Publish the cursor, then branch straight to the
            # exit; do not materialize either half of the tuple return.
            self.emit(f"jmp {branch_on_success}")
            self.emit(empty + ":")
            return
        if value_dest_reg is None:
            self.emit("mov rax, r8")
        if available_dest_reg:
            self.emit(f"mov {self.REG_PARTS[available_dest_reg][2]}, 1")
        else:
            self.emit("mov edx, 1")
        self.emit(f"jmp {done}")
        self.emit(empty + ":")
        if value_dest_reg is None:
            self.emit("xor eax, eax")
        else:
            # Preserve the public `(value, available)` semantics: an empty or
            # null receive returns zero for the value as well as false.
            self.emit(f"xor {self.REG_PARTS[value_dest_reg][2]}, {self.REG_PARTS[value_dest_reg][2]}")
        if available_dest_reg:
            self.emit(f"xor {self.REG_PARTS[available_dest_reg][2]}, {self.REG_PARTS[available_dest_reg][2]}")
        else:
            self.emit("xor edx, edx")
        self.emit(done + ":")

    def _emit_spsc_spin_send_inline(
        self,
        cursor_reg: str | None = None,
        peer_cursor_reg: str | None = None,
        *,
        channel_preloaded: bool = False,
        mask_reg: str | None = None,
        capacity_reg: str | None = None,
        check_closed: bool = True,
        check_null: bool = True,
        value_reg: str | None = None,
        result_used: bool = True,
    ) -> None:
        """Inline a blocking-by-spinning SPSC send with no waiter protocol.

        This API is only for applications that keep both endpoints runnable
        and use the corresponding spin receive operation. The channel pointer
        and message remain in registers across retries.
        """
        retry = self.label("spsc_spin_send_retry")
        has_space = self.label("spsc_spin_send_has_space")
        closed = self.label("spsc_spin_send_closed")
        done = self.label("spsc_spin_send_done")
        if not channel_preloaded:
            self.emit("mov r9, rdi")
            if value_reg is None:
                self.emit("mov r8, rsi")
        if check_null:
            self.emit("test r9, r9")
            self.emit(f"jz {closed}")
        self.emit(retry + ":")
        if check_closed:
            self.emit("cmp dword [r9 + 32], 0")
            self.emit(f"jne {closed}")
        cursor_value_reg = cursor_reg or "r10"
        if cursor_reg is None:
            self.emit("mov r10, qword [r9 + 192]")
        self.emit(f"mov rax, {cursor_value_reg}")
        self.emit(f"sub rax, {peer_cursor_reg}" if peer_cursor_reg else "sub rax, qword [r9 + 384]")
        self.emit(f"cmp rax, {capacity_reg}" if capacity_reg else "cmp rax, qword [r9 + 88]")
        self.emit(f"jb {has_space}")
        if peer_cursor_reg:
            self.emit(f"mov {peer_cursor_reg}, qword [r9 + 128]")
            self.emit(f"mov rax, {cursor_value_reg}")
            self.emit(f"sub rax, {peer_cursor_reg}")
        else:
            self.emit("mov rcx, qword [r9 + 128]")
            self.emit("mov qword [r9 + 384], rcx")
            self.emit(f"mov rax, {cursor_value_reg}")
            self.emit("sub rax, rcx")
        self.emit(f"cmp rax, {capacity_reg}" if capacity_reg else "cmp rax, qword [r9 + 88]")
        self.emit(f"jb {has_space}")
        self.emit("pause")
        self.emit(f"jmp {retry}")
        self.emit(has_space + ":")
        self.emit(f"mov rcx, {cursor_value_reg}")
        self.emit(f"and rcx, {mask_reg}" if mask_reg else "and rcx, qword [r9 + 96]")
        payload_reg = value_reg or ("rsi" if channel_preloaded else "r8")
        if channel_preloaded:
            self.emit(f"mov qword [rdi + rcx * 8], {payload_reg}")
        else:
            self.emit("lea rdx, [r9 + 512]")
            self.emit(f"mov qword [rdx + rcx * 8], {payload_reg}")
        self.emit(f"inc {cursor_value_reg}")
        self.emit(f"mov qword [r9 + 192], {cursor_value_reg}")
        if result_used:
            self.emit("mov eax, 1")
        has_failure_path = check_null or check_closed
        if has_failure_path:
            if result_used:
                self.emit(f"jmp {done}")
            self.emit(closed + ":")
            if result_used:
                self.emit("xor eax, eax")
                self.emit(done + ":")

    def _emit_spsc_spin_recv_inline(
        self,
        cursor_reg: str | None = None,
        peer_cursor_reg: str | None = None,
        *,
        channel_preloaded: bool = False,
        mask_reg: str | None = None,
        check_closed: bool = True,
        check_null: bool = True,
        value_dest_reg: str | None = None,
        available_dest_reg: str | None = None,
        available_used: bool = True,
    ) -> None:
        """Inline a blocking-by-spinning SPSC receive; drains before close."""
        retry = self.label("spsc_spin_recv_retry")
        has_data = self.label("spsc_spin_recv_has_data")
        empty = self.label("spsc_spin_recv_empty")
        done = self.label("spsc_spin_recv_done")
        if not channel_preloaded:
            self.emit("mov r9, rdi")
        if check_null:
            self.emit("test r9, r9")
            self.emit(f"jz {empty}")
        self.emit(retry + ":")
        cursor_value_reg = cursor_reg or "rax"
        if cursor_reg is None:
            self.emit("mov rax, qword [r9 + 128]")
        peer_scratch = "r11" if mask_reg == "r10" else "r10"
        if peer_cursor_reg:
            self.emit(f"cmp {cursor_value_reg}, {peer_cursor_reg}")
        else:
            self.emit(f"mov {peer_scratch}, qword [r9 + 448]")
            self.emit(f"cmp {cursor_value_reg}, {peer_scratch}")
        self.emit(f"jne {has_data}")
        if peer_cursor_reg:
            self.emit(f"mov {peer_cursor_reg}, qword [r9 + 192]")
            self.emit(f"cmp {cursor_value_reg}, {peer_cursor_reg}")
        else:
            self.emit(f"mov {peer_scratch}, qword [r9 + 192]")
            self.emit(f"mov qword [r9 + 448], {peer_scratch}")
            self.emit(f"cmp {cursor_value_reg}, {peer_scratch}")
        self.emit(f"jne {has_data}")
        if check_closed:
            self.emit("cmp dword [r9 + 32], 0")
            self.emit(f"jne {empty}")
        self.emit("pause")
        self.emit(f"jmp {retry}")
        self.emit(has_data + ":")
        self.emit(f"mov rcx, {cursor_value_reg}")
        self.emit(f"and rcx, {mask_reg}" if mask_reg else "and rcx, qword [r9 + 96]")
        accumulate_reg = self.spsc_accumulate_reg
        if accumulate_reg is not None and value_dest_reg:
            if channel_preloaded:
                self.emit(f"add {accumulate_reg}, qword [rdi + rcx * 8]")
            else:
                self.emit("lea rdx, [r9 + 512]")
                self.emit(f"add {accumulate_reg}, qword [rdx + rcx * 8]")
        elif channel_preloaded:
            destination = value_dest_reg or "r8"
            self.emit(f"mov {destination}, qword [rdi + rcx * 8]")
        else:
            self.emit("lea rdx, [r9 + 512]")
            destination = value_dest_reg or "r8"
            self.emit(f"mov {destination}, qword [rdx + rcx * 8]")
        self.emit(f"inc {cursor_value_reg}")
        self.emit(f"mov qword [r9 + 128], {cursor_value_reg}")
        if value_dest_reg is None:
            self.emit("mov rax, r8")
        if available_dest_reg:
            self.emit(f"mov {self.REG_PARTS[available_dest_reg][2]}, 1")
        elif available_used:
            self.emit("mov edx, 1")
        has_empty_path = check_null or check_closed
        if has_empty_path:
            self.emit(f"jmp {done}")
            self.emit(empty + ":")
            if value_dest_reg:
                value_dword = self.REG_PARTS[value_dest_reg][2]
                self.emit(f"xor {value_dword}, {value_dword}")
            else:
                self.emit("xor eax, eax")
            if available_dest_reg:
                available_dword = self.REG_PARTS[available_dest_reg][2]
                self.emit(f"xor {available_dword}, {available_dword}")
            elif available_used:
                self.emit("xor edx, edx")
            self.emit(done + ":")

    def _emit_spsc_receive_accumulate(self, statements: list[dict[str, Any]], index: int) -> int:
        """Fuse `value, ok = spsc_recv(...); total += value` into one add.

        The inline receiver can add the slot directly to the accumulator,
        removing the temporary payload register and the separate add. This is
        limited to adjacent statements, a dead payload local, and the inline
        spin/try receive forms that already write registers directly.
        """
        if index + 1 >= len(statements):
            return 0
        receive = statements[index]
        add = statements[index + 1]
        if receive.get("kind") != "assign_multi" or add.get("kind") != "assign":
            return 0
        targets = receive.get("targets", [])
        call = receive.get("value", {})
        if len(targets) != 2 or targets[0].get("name") == "_" or call.get("kind") != "call":
            return 0
        if self._external_link_name(call) not in {
            "protea_channel_spsc_spin_recv",
            "protea_channel_spsc_spin_recv_unchecked",
            "protea_channel_spsc_try_recv",
        }:
            return 0
        target = add.get("target", {})
        rhs = add.get("value", {})
        if target.get("kind") != "var":
            return 0
        payload_name = targets[0].get("name")
        if rhs.get("kind") == "var" and rhs.get("name") == payload_name:
            matches = True
        elif rhs.get("kind") == "binary" and rhs.get("op") == "+":
            # The parser desugars `total += value` to `total = total + value`,
            # and the optimizer may keep the binary while switching op to `+=`.
            left, right = rhs.get("left", {}), rhs.get("right", {})
            matches = (
                left.get("kind") == "var"
                and left.get("name") == target.get("name")
                and right.get("kind") == "var"
                and right.get("name") == payload_name
            ) or (
                right.get("kind") == "var"
                and right.get("name") == target.get("name")
                and left.get("kind") == "var"
                and left.get("name") == payload_name
            )
        else:
            matches = False
        if not matches:
            return 0
        total_info = self.lookup(target["name"])
        if total_info.get("type") != "i64":
            return 0
        total_reg = total_info.get("reg")
        if total_reg is None:
            return 0
        plan = self.spsc_cursor_plan or {}
        reserved = {
            reg
            for reg in (
                plan.get("reg"),
                plan.get("peer_reg"),
                plan.get("mask_reg"),
                plan.get("capacity_reg"),
            )
            if reg
        }
        if total_reg in reserved:
            return 0
        direct = self._spsc_direct_receive_result_registers(receive)
        if direct is None or direct[0] == total_reg:
            return 0
        if self._has_var_read_outside_statement(self.fn.get("body", []), payload_name, add):
            return 0
        previous = self.spsc_accumulate_reg
        self.spsc_accumulate_reg = total_reg
        try:
            self.gen_stmt_assign_multi(receive)
        finally:
            self.spsc_accumulate_reg = previous
        return 2

    def _emit_xorshift_pipeline(self, statements: list[dict[str, Any]], index: int) -> int:
        """Fuse an adjacent final/next xorshift step around an accumulation.

        For a sequence ``state = F27(state); total += state * k; state =
        F12(state)``, the next state update may be started before the current
        state is consumed. This keeps the current state in RAX for the
        multiply and leaves ``F12(state)`` in the state register for the next
        shift, removing one register copy from tight xorshift kernels.
        """
        if index + 2 >= len(statements):
            return 0
        final_state, accumulation, next_state = statements[index : index + 3]
        if any(statement.get("kind") != "assign" for statement in (final_state, accumulation, next_state)):
            return 0
        if any(statement.get("op", "=") != "=" for statement in (final_state, accumulation, next_state)):
            return 0
        final_target = final_state.get("target", {})
        next_target = next_state.get("target", {})
        if (
            final_target.get("kind") != "var"
            or next_target.get("kind") != "var"
            or final_target.get("name") != next_target.get("name")
        ):
            return 0
        state_name = final_target["name"]
        state_info = self.lookup(state_name)
        state_reg = state_info.get("reg") or state_info.get("arg_reg")
        if state_info.get("type") != "i64" or state_reg is None:
            return 0

        def match_self_xor_shift(statement: dict[str, Any]) -> tuple[str, int] | None:
            value = statement.get("value", {})
            target = statement.get("target", {})
            if value.get("kind") != "binary" or value.get("op") != "^" or target.get("kind") != "var":
                return None
            for operand in (value.get("left", {}), value.get("right", {})):
                if (
                    operand.get("kind") == "binary"
                    and operand.get("op") in ("<<", ">>", ">>>")
                    and operand.get("left", {}).get("kind") == "var"
                    and operand["left"].get("name") == state_name
                    and operand.get("right", {}).get("kind") == "int"
                ):
                    other = value.get("right", {}) if operand is value.get("left", {}) else value.get("left", {})
                    if other.get("kind") == "var" and other.get("name") == state_name:
                        return operand["op"], int(operand["right"]["value"]) & 63
            return None

        final_shift = match_self_xor_shift(final_state)
        next_shift = match_self_xor_shift(next_state)
        if final_shift is None or next_shift is None:
            return 0
        acc_target = accumulation.get("target", {})
        acc_value = accumulation.get("value", {})
        if (
            acc_target.get("kind") != "var"
            or acc_value.get("kind") != "binary"
            or acc_value.get("op") != "+"
            or acc_value.get("left", {}).get("kind") != "var"
            or acc_value["left"].get("name") != acc_target.get("name")
        ):
            return 0
        product = acc_value.get("right", {})
        if (
            product.get("kind") != "binary"
            or product.get("op") != "*"
            or product.get("left", {}).get("kind") != "var"
            or product["left"].get("name") != state_name
        ):
            return 0
        total_info = self.lookup(acc_target["name"])
        total_reg = total_info.get("reg") or total_info.get("arg_reg")
        if total_info.get("type") != "i64" or total_reg is None:
            return 0
        multiplier = product.get("right", {})
        multiplier_operand = self._direct_i64_operand(multiplier)
        multiplier_value = None
        if multiplier.get("kind") == "int":
            multiplier_value = int(multiplier.get("value", 0))
            multiplier_operand = self.loop_constant_regs.get(multiplier_value)
        if multiplier_operand is None and multiplier_value is None:
            return 0

        final_op, final_amount = final_shift
        next_op, next_amount = next_shift
        shift_name = {"<<": "shl", ">>": "sar", ">>>": "shr"}
        self.emit(f"mov rax, {state_reg}")
        self.emit(f"{shift_name[final_op]} rax, {final_amount}")
        self.emit(f"xor rax, {state_reg}")
        self.emit(f"mov {state_reg}, rax")
        self.emit(f"{shift_name[next_op]} {state_reg}, {next_amount}")
        self.emit(f"xor {state_reg}, rax")
        if multiplier_operand is not None:
            self.emit(f"imul rax, {multiplier_operand}")
        elif -(1 << 31) <= multiplier_value < (1 << 31):
            self.emit(f"imul rax, {multiplier_value}")
        else:
            self.emit(f"mov r10, {multiplier_value}")
            self.emit("imul rax, r10")
        self.emit(f"add {total_reg}, rax")
        return 3

    def _spsc_try_recv_break_retry_parts(
        self, statement: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], str] | None:
        """Validate `recv; if available { break }; spin_loop()`.

        Returns the receive call, its payload target, and the payload register
        when the loop can be lowered to a branchy poll. The availability local
        must have no reads outside the break condition, and the payload must be
        register-backed and must not alias SPSC state.
        """
        if statement.get("cond", {}).get("kind") != "bool" or not statement["cond"].get("value"):
            return None
        body = statement.get("body", [])
        if len(body) != 3:
            return None
        receive, break_if, pause = body
        if receive.get("kind") != "assign_multi" or break_if.get("kind") != "if":
            return None
        targets = receive.get("targets", [])
        call = receive.get("value", {})
        if len(targets) != 2 or call.get("kind") != "call":
            return None
        if self._external_link_name(call) != "protea_channel_spsc_try_recv":
            return None
        if not self._spsc_channel_preloaded_for_call(call):
            return None
        args = call.get("args", [])
        if (
            len(args) != 1
            or args[0].get("kind") != "var"
            or args[0].get("name") != self.spsc_cursor_plan.get("channel")
        ):
            return None
        payload_target, available_target = targets
        if payload_target.get("kind") != "var" or available_target.get("kind") != "var":
            return None
        available_name = available_target.get("name")
        condition = break_if.get("cond", {})
        if (
            condition.get("kind") != "var"
            or condition.get("name") != available_name
            or break_if.get("no")
            or len(break_if.get("yes", [])) != 1
            or break_if["yes"][0].get("kind") != "break"
        ):
            return None
        if pause.get("kind") != "expr":
            return None
        pause_call = pause.get("value", {})
        if (
            pause_call.get("kind") != "call"
            or self._external_link_name(pause_call) != "protea_thread_spin_loop"
            or pause_call.get("args")
        ):
            return None
        # If the bool is read elsewhere, skipping its assignment would change
        # observable program state. Exclude only this exact condition node.
        if self._has_var_read_outside_node(self.fn.get("body", []), available_name, condition):
            return None
        payload_info = self.lookup(payload_target["name"])
        if payload_info.get("type") != "i64":
            return None
        payload_reg = payload_info.get("reg")
        if payload_reg not in CALLEE_SAVED_TEMP_REGS:
            return None
        plan = self.spsc_cursor_plan or {}
        reserved = {
            reg
            for reg in (
                plan.get("reg"),
                plan.get("peer_reg"),
                plan.get("mask_reg"),
                plan.get("capacity_reg"),
            )
            if reg
        }
        if payload_reg in reserved:
            return None
        return call, payload_target, payload_reg

    def _emit_spsc_try_recv_break_retry_loop(self, statement: dict[str, Any], start: str, end: str) -> bool:
        """Fuse `recv; if available { break }; spin_loop()` into a branchy poll.

        The cold empty/null block is emitted after the function's RET. A
        successful receive therefore falls straight through to the loop exit,
        while only the rare empty case jumps out of line and back.
        """
        parts = self._spsc_try_recv_break_retry_parts(statement)
        if parts is None:
            return False
        call, _payload_target, payload_reg = parts
        plan = self.spsc_cursor_plan or {}
        fail = self.label("spsc_try_recv_retry_fail")
        self.deferred_cold_blocks.append((fail, start))
        self.emit(start + ":")
        self._emit_spsc_try_recv_inline(
            self._spsc_cursor_for_call(call, "recv"),
            self._spsc_peer_cursor_for_call(call, "recv"),
            channel_preloaded=True,
            mask_reg=plan.get("mask_reg"),
            check_null=not bool(plan.get("channel_nonnull")),
            value_dest_reg=payload_reg,
            failure_target=fail,
        )
        self.emit(end + ":")
        return True

    def _emit_spsc_try_send_retry_while(self, statement: dict[str, Any], start: str, end: str) -> bool:
        """Fuse `while not try_send(...) { pause; }` into a branchy poll.

        The successful send falls through to the loop exit; only a failed send
        jumps to an out-of-line PAUSE helper emitted after the function's RET.
        This avoids an unconditional success branch per value in the
        fixed-count SPSC ring.
        """
        if int(self.compiler.program.get("_opt_level", 1)) < 2:
            return False
        if statement.get("kind") != "while":
            return False
        condition = statement.get("cond", {})
        if condition.get("kind") != "unary" or condition.get("op") != "!":
            return False
        call = condition.get("value", {})
        if call.get("kind") != "call":
            return False
        link_name = self._external_link_name(call)
        if link_name not in {
            "protea_channel_spsc_try_send",
            "protea_channel_spsc_try_send_unchecked",
        }:
            return False
        args = call.get("args", [])
        if len(args) != 2 or args[0].get("kind") != "var" or not self._spsc_channel_preloaded_for_call(call):
            return False
        plan = self.spsc_cursor_plan or {}
        if plan.get("direction") != "send":
            return False
        value_reg = self.direct_i64_source_register(args[1])
        if value_reg not in CALLEE_SAVED_TEMP_REGS:
            return False
        if value_reg in {plan.get("reg"), plan.get("peer_reg")}:
            return False
        body = statement.get("body", [])
        if len(body) != 1 or body[0].get("kind") != "expr":
            return False
        pause = body[0]
        pause_call = pause.get("value", {})
        if (
            pause_call.get("kind") != "call"
            or self._external_link_name(pause_call) != "protea_thread_spin_loop"
            or pause_call.get("args")
        ):
            return False

        fail = self.label("spsc_try_send_retry_fail")
        # Keep the full-ring PAUSE helper out of line as well. The success path
        # falls through to the loop exit with no per-value branch.
        self.deferred_cold_blocks.append((fail, start))
        self.emit(start + ":")
        if not self._emit_spsc_try_send_condition(call, end, True, failure_target=fail):
            raise ProteaError("internal compiler error: validated SPSC try-send condition became ineligible")
        self.emit(end + ":")
        return True

    def _emit_spsc_try_send_condition(
        self, node: dict[str, Any], target: str, branch_when_success: bool, failure_target: str | None = None
    ) -> bool:
        """Branch directly from a preloaded SPSC try-send condition.

        Only a simple local payload and the exact channel handle proven by the
        SPSC loop analysis are accepted. Other call forms use the ordinary
        ret-value path.
        """
        if node.get("kind") != "call" or len(node.get("args", [])) != 2:
            return False
        link_name = self._external_link_name(node)
        if link_name not in {
            "protea_channel_spsc_try_send",
            "protea_channel_spsc_try_send_unchecked",
        }:
            return False
        if not self._spsc_channel_preloaded_for_call(node):
            return False
        args = node["args"]
        if args[0].get("kind") != "var" or args[0].get("name") != self.spsc_cursor_plan["channel"]:
            return False
        value_reg = self.direct_i64_source_register(args[1])
        if value_reg not in CALLEE_SAVED_TEMP_REGS:
            return False
        reserved = {
            reg
            for reg in (
                self.spsc_cursor_plan.get("reg"),
                self.spsc_cursor_plan.get("peer_reg"),
            )
            if reg
        }
        if value_reg in reserved:
            return False
        self._emit_spsc_try_send_inline(
            self._spsc_cursor_for_call(node, "send"),
            self._spsc_peer_cursor_for_call(node, "send"),
            channel_preloaded=True,
            mask_reg=self.spsc_cursor_plan.get("mask_reg"),
            capacity_reg=self.spsc_cursor_plan.get("capacity_reg"),
            check_closed=link_name != "protea_channel_spsc_try_send_unchecked",
            check_null=not bool(self.spsc_cursor_plan.get("channel_nonnull")),
            value_reg=value_reg,
            branch_target=target,
            branch_on_success=branch_when_success,
            failure_target=failure_target,
        )
        return True
