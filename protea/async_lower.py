"""Lower `async fn` and `.await` onto 128-byte state-machine task frames.

An `async fn` is compiled into a `poll` function plus a frame, the same shape
Rust uses, instead of a stack per task:

    async fn f(x: i64) -> i64 { .. }   ->   fn f__poll(__fr: *i64) -> i64
    f(1)                               ->   std::sm::start(f__poll, 1)
    handle.await                       ->   std::sm::run(handle)

The frame holds the resume state, the poll address, the result, the child being
awaited and the locals, so a suspended task costs 128 bytes and resuming one is
a plain function call. Inside `poll`, the body is a sequence of numbered blocks
selected by the state word; a block runs until it suspends (`ret 0`), branches,
or finishes (`ret 1`). Because the locals live in the frame, `.await` may sit
anywhere, including inside loops, branches and recursion, and the stack is never
involved.

Expressions may contain awaits too: each one is hoisted, in source order, into
its own block (`std::sm::poll` drives the child; a pending child re-enters the
same block through the state word), and the expression reads the child result
from the frame.

A handle that is born and consumed in the same expression (`f(x).await`) never
needs a stable address, so its frame goes on the stack of the call
(`std::sm::await_local`) instead of the arena: no pool, no atomics, and no
`free`. A handle that is stored and awaited later keeps the pooled frame,
because its address has to outlive the call that created it.

When that await is the last thing the function does (`ret f(x).await`), nothing
of the caller survives the call, so the frame is re-armed as the callee's
(`std::sm::tail`) and the driver polls it again: the whole chain of tail awaits
runs in one frame, with no allocation, no call per level and constant stack. An
additive tail (`ret f(x).await + k`) carries `k` in the frame's adjustment word.

A loop that creates a task and awaits it inside the same iteration
(`while .. { var t = f(x); sum += t.await; }`, or with `t` declared before the
loop and reassigned inside it) takes one frame for the whole loop:
`std::sm::reset` re-initializes it in place and `std::sm::run_recycled` drives
it without handing it back, so the pool's two locked compare-and-swaps are paid
once instead of per task. That needs the variable's lifetime to be the
iteration: exactly two reads or writes in the function, both inside the loop,
and no `ret` that could skip the release.

A callee that cannot suspend -- no `.await` of a handle, of the runtime or of
another function that can suspend -- is not a task at all. Those functions also
get an ordinary entry point (`fn f__call(x: i64) -> i64`, the same body with its
own awaits turned into calls), and awaiting one of them lowers to a call to it:
no frame, no poll and no state. The set is computed as a fixed point over the
call graph, so a function that only awaits non-suspending functions joins it.

Anything this backend cannot express -- a local whose type is not `i64`, more
than ten frames slots, a struct local, or a statement outside the supported set
-- falls back to the stackful coroutine runtime (`std::coro`) for that function.
Both produce the same handle type, and the runtime tags each handle, so a
program may mix the two lowerings transparently.
"""

from __future__ import annotations

import copy
from typing import Any

from .errors import ProteaError

SM_START = "std::sm::start"
SM_RUN = "std::sm::run"
SM_AWAIT_LOCAL = "std::sm::await_local"
SM_POLL = "std::sm::poll"
SM_RESULT = "std::sm::result"
SM_FREE = "std::sm::free"
SM_TAIL = "std::sm::tail"
SM_RESET = "std::sm::reset"
SM_RUN_RECYCLED = "std::sm::run_recycled"
CORO_SPAWN = "std::coro::spawn"
CORO_RUN = "std::coro::run"

TAG, POLL, STATE, RESULT, CHILD, ARG = 0, 1, 2, 3, 4, 5
FIRST_LOCAL = 6
# A fused tail await leaves its pending adjustment here, so the value the task
# reports is the deepest result plus everything on the way out.
ADJUST = 15
FRAME_SLOTS = 16  # 128 bytes
FRAME = "__fr"
# A local of the emitted poll function (not a frame slot) that caches the state
# word for one dispatch pass.
STATE_LOCAL = "__state"


class _Unsupported(Exception):
    """This async function keeps the stackful-coroutine lowering."""


def lower_async_await(program: dict[str, Any]) -> dict[str, Any]:
    """Rewrite `async fn`/`.await` in place and return the program."""
    functions = program.get("funcs") or []
    async_fns = {fn["name"]: fn for fn in functions if fn.get("is_async")}
    if not async_fns:
        return program

    for fn in async_fns.values():
        _validate_async_fn(fn)

    # One runtime per program: mixing 128-byte frames with 16 KiB coroutine
    # stacks in the same process would need a tagged handle and a cross-module
    # link for every binary. If any async function needs the general lowering,
    # the whole program takes it; that is predictable and keeps one code path.
    poll_functions: list[dict[str, Any]] = []
    call_functions: list[dict[str, Any]] = []
    # The functions that cannot suspend also get an ordinary entry point:
    # awaiting one of those is a call, not a task.
    sync = _synchronous_async_fns(async_fns)
    state_machine = True
    try:
        for fn in async_fns.values():
            poll_functions.append(
                _build_state_machine(copy.deepcopy(fn), async_fns, sync)
            )
    except _Unsupported:
        state_machine = False
        poll_functions = []
    if state_machine:
        call_functions = [_call_decl(async_fns[name], sync) for name in sorted(sync)]

    for fn in async_fns.values():
        fn.pop("is_async", None)
    if state_machine:
        program["funcs"] = [
            fn for fn in functions if fn["name"] not in async_fns
        ] + poll_functions + call_functions

    for fn in program["funcs"]:
        body = fn.get("body")
        if body is not None:
            body = _recycle_loops(body, async_fns, [0]) if state_machine else body
            fn["body"] = _rewrite(body, async_fns, state_machine, sync)
    return program


def _validate_async_fn(fn: dict[str, Any]) -> None:
    name = fn.get("name")
    line = fn.get("line") or 0
    col = fn.get("col") or 0
    prefix = f"{line}:{col}: async fn {name}"

    if fn.get("method_owner") is not None:
        raise ProteaError(f"{prefix}: async methods are not supported yet; use a free function")
    params = fn.get("params") or []
    if len(params) != 1 or params[0][1] != "i64":
        raise ProteaError(
            f"{prefix}: async functions must take exactly one i64 parameter "
            "(the task entry passes one argument)"
        )
    if not fn.get("explicit_ret") or fn.get("ret") != "i64":
        raise ProteaError(
            f"{prefix}: async functions must declare `-> i64`; the task frame "
            "carries one i64 result"
        )


# --- node helpers -----------------------------------------------------------


def _int(value: int) -> dict[str, Any]:
    return {"kind": "int", "value": value, "_suffix": None, "_type": "i64"}


def _bool(value: bool) -> dict[str, Any]:
    return {"kind": "bool", "value": value}


def _var(name: str) -> dict[str, Any]:
    return {"kind": "var", "name": name}


def _frame(slot: int) -> dict[str, Any]:
    return {"kind": "index", "base": _var(FRAME), "index": _int(slot)}


def _declare(name: str) -> dict[str, Any]:
    """A poll-function local, zeroed before the dispatch loop."""
    return {"kind": "var", "name": name, "type": "i64", "init": _int(0)}


def _assign(target: dict[str, Any], value: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "assign", "target": target, "value": value, "op": "="}


def _call(name: str, args: list[dict[str, Any]]) -> dict[str, Any]:
    return {"kind": "call", "name": name, "args": args}


def _cast(value: dict[str, Any], target: str) -> dict[str, Any]:
    return {"kind": "cast", "value": value, "target": target}


def _child_handle() -> dict[str, Any]:
    """The child task handle stored in the frame, as a handle again."""
    return _cast(_frame(CHILD), "*u8")


def _ret(value: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "ret", "value": value}


def _if(cond: dict[str, Any], yes: list[dict[str, Any]], no: list[dict[str, Any]]) -> dict[str, Any]:
    return {"kind": "if", "cond": cond, "yes": yes, "no": no}


def _while(cond: dict[str, Any], body: list[dict[str, Any]]) -> dict[str, Any]:
    return {"kind": "while", "cond": cond, "body": body}


def _skip() -> dict[str, Any]:
    return {"kind": "skip"}

def _break() -> dict[str, Any]:
    return {"kind": "break"}


def _expr_stmt(value: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "expr", "value": value}


def _eq_eq(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "binary", "op": "==", "left": left, "right": right}


def _binary(op: str, left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "binary", "op": op, "left": left, "right": right}


# --- the lowering -----------------------------------------------------------


class _StateMachine:
    def __init__(
        self, fn: dict[str, Any], async_fns: dict[str, Any], sync: set[str]
    ) -> None:
        self.fn = fn
        self.name = fn["name"]
        self.async_fns = async_fns
        self.sync = sync
        self.slots: dict[str, int] = {}
        self.blocks: list[dict[str, Any]] = []

    # -- entry point ---------------------------------------------------------

    def build(self) -> dict[str, Any]:
        body = self.fn.get("body") or []
        # The single parameter is the task argument, stored at ARG by the runtime.
        self.slots[self.fn["params"][0][0]] = ARG
        self._collect_locals(body)
        self._convert_declarations(body)
        self._rewrite_references(body)

        first = self._new_block()
        last = self._emit_seq(body, first, [])
        self._set_term(last, ("ret", _int(0)))

        return self._poll_function()

    # -- locals --------------------------------------------------------------

    def _collect_locals(self, node: Any) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "var" and "type" in node:
                name = node["name"]
                if node.get("type") != "i64":
                    raise _Unsupported(f"local {name!r} is not i64")
                if name in self.slots:
                    raise _Unsupported(f"local {name!r} is declared twice")
                if len(self.slots) >= ADJUST:
                    raise _Unsupported("too many locals for a 128-byte frame")
                self.slots[name] = FIRST_LOCAL + len(self.slots) - 1
            for _key, child in node.items():
                if isinstance(child, (dict, list)):
                    self._collect_locals(child)
        elif isinstance(node, list):
            for item in node:
                self._collect_locals(item)

    def _convert_declarations(self, node: Any) -> None:
        """Turn `var x: i64 = e;` into `frame[slot] = e;` in place."""
        if isinstance(node, list):
            for index, item in enumerate(node):
                if isinstance(item, dict) and item.get("kind") == "var" and "type" in item:
                    slot = self.slots[item["name"]]
                    init = item.get("init")
                    if init is None:
                        init = _int(0)
                    else:
                        self._convert_declarations(init)
                    node[index] = _assign(_frame(slot), init)
                else:
                    self._convert_declarations(item)
            return
        if isinstance(node, dict):
            for _key, child in node.items():
                if isinstance(child, (dict, list)):
                    self._convert_declarations(child)

    def _rewrite_references(self, node: Any) -> None:
        """Replace references to hoisted locals with frame slots."""
        if isinstance(node, list):
            for index, item in enumerate(node):
                node[index] = self._rewrite_references(item)
            return node
        if not isinstance(node, dict):
            return node
        if node.get("kind") == "var" and "type" not in node and "init" not in node:
            slot = self.slots.get(node.get("name"))
            if slot is not None:
                return _frame(slot)
            return node
        for key, child in node.items():
            if isinstance(child, (dict, list)):
                node[key] = self._rewrite_references(child)
        return node

    # -- blocks --------------------------------------------------------------

    def _new_block(self) -> int:
        self.blocks.append({"stmts": [], "term": None})
        return len(self.blocks) - 1

    def _append(self, block: int, stmt: dict[str, Any]) -> None:
        self.blocks[block]["stmts"].append(stmt)

    def _set_term(self, block: int, term: tuple[Any, ...]) -> None:
        if self.blocks[block]["term"] is None:
            self.blocks[block]["term"] = term

    def _emit_seq(self, stmts: list[Any], cur: int, loops: list[tuple[int, int]]) -> int:
        for stmt in stmts:
            cur = self._emit_stmt(stmt, cur, loops)
        return cur

    def _emit_stmt(self, stmt: dict[str, Any], cur: int, loops: list[tuple[int, int]]) -> int:
        kind = stmt.get("kind")
        if kind == "assign":
            cur, value = self._hoist(stmt["value"], cur)
            stmt = dict(stmt)
            stmt["value"] = value
            self._append(cur, stmt)
            return cur
        if kind == "expr":
            cur, value = self._hoist(stmt["value"], cur)
            if value.get("kind") in ("call", "method_call"):
                self._append(cur, _expr_stmt(value))
            return cur
        if kind in ("tail", "ret"):
            # `ret f(x).await`: the frame has nothing left to do, so it becomes
            # the child's frame and the runtime polls it again. A chain of these
            # costs one frame in total instead of one per level, and no call.
            tail = _tail_await(stmt.get("value"), self.async_fns, self.sync)
            if tail is not None:
                cur, argument = self._hoist(tail[1], cur)
                cur, adjust = self._hoist(tail[2], cur) if tail[2] else (cur, None)
                self._set_term(
                    cur, ("tail_await", _var(f"{tail[0]}__poll"), argument, adjust)
                )
                return self._new_block()
            cur, value = self._hoist(stmt.get("value") or _int(0), cur)
            self._set_term(cur, ("ret", value))
            return self._new_block()
        if kind == "if":
            return self._emit_if(stmt, cur, loops)
        if kind == "while":
            return self._emit_while(stmt, cur, loops)
        if kind == "break":
            if not loops:
                raise _Unsupported("break outside a loop")
            self._set_term(cur, ("goto", loops[-1][1]))
            return self._new_block()
        if kind == "skip":
            if not loops:
                raise _Unsupported("skip outside a loop")
            self._set_term(cur, ("goto", loops[-1][0]))
            return self._new_block()
        raise _Unsupported(f"statement {kind!r} is not supported by the state machine")

    def _emit_if(self, stmt: dict[str, Any], cur: int, loops: list[tuple[int, int]]) -> int:
        if not _has_await(stmt):
            stmt = _splice_returns(stmt)
            if loops:
                cond_block, exit_block = loops[-1]
                for key in ("yes", "no"):
                    if isinstance(stmt.get(key), list):
                        stmt[key] = _rewrite_loop_control(
                            stmt[key], cond_block, exit_block
                        )
            self._append(cur, stmt)
            return cur
        cur, cond = self._hoist(stmt["cond"], cur)
        then_block = self._new_block()
        else_block = self._new_block()
        join_block = self._new_block()
        self._set_term(cur, ("branch", cond, then_block, else_block))
        then_end = self._emit_seq(stmt.get("yes") or [], then_block, loops)
        self._set_term(then_end, ("goto", join_block))
        else_end = self._emit_seq(stmt.get("no") or [], else_block, loops)
        self._set_term(else_end, ("goto", join_block))
        return join_block

    def _emit_while(self, stmt: dict[str, Any], cur: int, loops: list[tuple[int, int]]) -> int:
        body = stmt.get("body") or []
        if not _has_await(stmt):
            self._append(cur, _splice_returns(stmt))
            return cur
        cond_block = self._new_block()
        body_block = self._new_block()
        exit_block = self._new_block()
        self._set_term(cur, ("goto", cond_block))
        self._set_term(cond_block, ("branch", stmt["cond"], body_block, exit_block))
        body_end = self._emit_seq(body, body_block, loops + [(cond_block, exit_block)])
        self._set_term(body_end, ("goto", cond_block))
        return exit_block

    # -- awaits --------------------------------------------------------------

    def _hoist(self, node: Any, cur: int) -> tuple[int, Any]:
        """Pull every `.await` out of `node` into its own block."""
        if isinstance(node, list):
            for index, item in enumerate(node):
                cur, node[index] = self._hoist(item, cur)
            return cur, node
        if not isinstance(node, dict):
            return cur, node
        if node.get("kind") == "await":
            cur, child = self._hoist(node["value"], cur)
            return self._await_step(cur, child)
        for key, child in list(node.items()):
            if isinstance(child, (dict, list)):
                cur, node[key] = self._hoist(child, cur)
        return cur, node

    def _await_step(self, cur: int, child: dict[str, Any]) -> tuple[int, Any]:
        # A callee that cannot suspend is not a task at all: awaiting it is a
        # plain call, so no frame, no poll and no state are left behind.
        if isinstance(child, dict) and child.get("kind") == "call" and child.get("name") in self.sync:
            return cur, {
                "kind": "call",
                "name": f"{child['name']}__call",
                "args": list(child.get("args") or []),
                "_line": child.get("_line"),
                "_col": child.get("_col"),
            }
        # `f(x).await` in one expression: the handle is born and consumed here,
        # so its frame can live in the stack of the call instead of the arena.
        # A handle that is stored and awaited later keeps the pooled path,
        # because its address has to outlive this poll call.
        local = _await_local_call(child, self.async_fns)
        if local is not None:
            if len(self.slots) >= ADJUST:
                raise _Unsupported("too many locals for a 128-byte frame")
            slot = FIRST_LOCAL + len(self.slots) - 1
            self.slots[f"__await{slot}"] = slot
            self._append(cur, _assign(_frame(slot), local))
            return cur, _frame(slot)
        self._append(cur, _assign(_frame(CHILD), _cast(child, "i64")))
        resume = self._new_block()
        self._set_term(cur, ("suspend", resume))
        # Drive the child to completion here. Handing the pending state back to
        # the caller instead would make the driver re-poll the whole chain from
        # the top on every pass, which is quadratic in the nesting depth: a
        # 1000-deep chain measured 21 ms per task that way and ~100 ns driven
        # in place. Nothing else can make progress while a task waits -- there
        # is no reactor and no preemption -- so parking here only burns polls.
        self._append(
            resume,
            _while(
                _eq_eq(_call(SM_POLL, [_child_handle()]), _int(0)),
                [],
            ),
        )
        slot = FIRST_LOCAL + len(self.slots) - 1
        if slot >= FRAME_SLOTS:
            raise _Unsupported("too many locals for a 128-byte frame")
        self.slots[f"__await{slot}"] = slot
        self._append(
            resume,
            _assign(_frame(slot), _call(SM_RESULT, [_child_handle()])),
        )
        # The child is finished: hand its frame back before continuing, or a
        # loop that awaits would leak one frame per iteration.
        self._append(resume, _expr_stmt(_call(SM_FREE, [_child_handle()])))
        self._append(resume, _assign(_frame(CHILD), _int(0)))
        return resume, _frame(slot)

    # -- emission ------------------------------------------------------------

    def _poll_function(self) -> dict[str, Any]:
        # The runtime never hands a poll a null frame (`protea_sm_poll` and the
        # inlined entries reject a bad handle before they jump here), and the
        # state word is read once per dispatch pass into a local of the poll
        # function. Each test then compares a register instead of re-reading
        # the frame, which used to cost a null check, a slot index and a load
        # per block.
        dispatch: list[dict[str, Any]] = [_assign(_var(STATE_LOCAL), _frame(STATE))]
        for index, block in enumerate(self.blocks):
            body = list(block["stmts"])
            body.extend(self._terminator(index, block["term"]))
            dispatch.append(_if(_eq_eq(_var(STATE_LOCAL), _int(index)), body, []))
        dispatch.append(_break())
        body = [
            _declare(STATE_LOCAL),
            {"kind": "while", "cond": _bool(True), "body": dispatch},
            _ret(_int(1)),
        ]
        return _poll_decl(self.fn, f"{self.name}__poll", body)

    def _terminator(self, index: int, term: tuple[Any, ...] | None) -> list[dict[str, Any]]:
        if term is None:
            return [_ret(_int(1))]
        kind = term[0]
        if kind == "ret":
            return [
                _assign(_frame(RESULT), term[1]),
                _ret(_int(1)),
            ]
        if kind == "goto":
            target = term[1]
            if target == index + 1:
                return [_assign(_frame(STATE), _int(target))]
            return [_assign(_frame(STATE), _int(target)), _skip()]
        if kind == "suspend":
            return [_assign(_frame(STATE), _int(term[1])), _ret(_int(0))]
        if kind == "tail_await":
            stmts: list[dict[str, Any]] = []
            if term[3] is not None:
                stmts.append(
                    _assign(_frame(ADJUST), _binary("+", _frame(ADJUST), term[3]))
                )
            stmts.append(_expr_stmt(_call(SM_TAIL, [_var(FRAME), term[1], term[2]])))
            stmts.append(_ret(_int(2)))
            return stmts
        if kind == "branch":
            return [
                _if(
                    term[1],
                    [_assign(_frame(STATE), _int(term[2]))],
                    [_assign(_frame(STATE), _int(term[3]))],
                ),
                _skip(),
            ]
        raise _Unsupported(f"terminator {kind!r}")


def _rewrite_loop_control(
    stmts: list[Any], cond_block: int, exit_block: int
) -> list[Any]:
    """Point `break`/`skip` at the split loop's blocks.

    A loop that contains an `await` is no longer a `while` in the emitted poll,
    so a `break` or `skip` left inside a pass-through `if` has to update the
    state word and re-dispatch instead of jumping in the source loop.
    """
    out: list[Any] = []
    for stmt in stmts:
        if isinstance(stmt, dict) and stmt.get("kind") == "break":
            out.append(_assign(_frame(STATE), _int(exit_block)))
            out.append(_skip())
            continue
        if isinstance(stmt, dict) and stmt.get("kind") == "skip":
            out.append(_assign(_frame(STATE), _int(cond_block)))
            out.append(_skip())
            continue
        if isinstance(stmt, dict):
            for key in ("body", "yes", "no"):
                if isinstance(stmt.get(key), list):
                    stmt[key] = _rewrite_loop_control(
                        stmt[key], cond_block, exit_block
                    )
        out.append(stmt)
    return out


def _splice_returns(node: dict[str, Any]) -> dict[str, Any]:
    """Turn `ret v` inside a pass-through subtree into a task completion.

    Inside `poll`, `ret` returns from the poll function, so a source-level `ret`
    that the block splitter did not lift to a terminator has to store the frame
    result and report done instead of returning the value.
    """

    def walk(stmts: list[Any]) -> list[Any]:
        out: list[Any] = []
        for stmt in stmts:
            if isinstance(stmt, dict) and stmt.get("kind") == "ret":
                out.append(_assign(_frame(RESULT), stmt.get("value") or _int(0)))
                out.append(_ret(_int(1)))
                continue
            if isinstance(stmt, dict):
                for key in ("body", "yes", "no"):
                    if isinstance(stmt.get(key), list):
                        stmt[key] = walk(stmt[key])
            out.append(stmt)
        return out

    for key in ("body", "yes", "no"):
        if isinstance(node.get(key), list):
            node[key] = walk(node[key])
    return node


def _poll_decl(source: dict[str, Any], name: str, body: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "name": name,
        "source_name": name,
        "public": False,
        "protected": False,
        "params": [(FRAME, "*i64")],
        "ret": "i64",
        "explicit_ret": True,
        "lifetimes": [],
        "type_params": [],
        "body": body,
        "is_async": False,
        "method_owner": None,
        "trait_name": None,
        "noinline": False,
        "inline": False,
        "attributes": ["unsafe", "nonnull"],
        "attribute_data": {},
        "line": source.get("line", 0),
        "col": source.get("col", 0),
        "path": source.get("path"),
    }


def _build_state_machine(
    fn: dict[str, Any], async_fns: dict[str, Any], sync: set[str]
) -> dict[str, Any]:
    return _StateMachine(fn, async_fns, sync).build()


def _contains_call(node: Any) -> bool:
    if isinstance(node, dict):
        if node.get("kind") in ("call", "method_call"):
            return True
        return any(_contains_call(child) for child in node.values())
    if isinstance(node, list):
        return any(_contains_call(item) for item in node)
    return False


def _additive_terms(node: Any) -> list[tuple[int, Any]] | None:
    """Flatten `a + b - c` into `[(+1, a), (+1, b), (-1, c)]`."""
    if not isinstance(node, dict):
        return [(1, node)]
    if node.get("kind") == "binary" and node.get("op") in ("+", "-"):
        left = _additive_terms(node.get("left"))
        right = _additive_terms(node.get("right"))
        if left is None or right is None:
            return None
        if node["op"] == "-":
            right = [(-sign, term) for sign, term in right]
        return left + right
    return [(1, node)]


def _tail_await(
    node: Any, async_fns: dict[str, Any], sync: set[str]
) -> tuple[str, Any, Any] | None:
    """`(f, x, adjust)` for `ret ... f(x).await ...` when nothing follows.

    The caller may add or subtract anything it can evaluate *before* the child
    runs (`ret f(x).await + k`): that pending adjustment is stored in the frame
    and added to the value the task finally reports. Multiplication and anything
    with a side effect cannot be deferred like that, and disables fusion.
    """
    terms = _additive_terms(node)
    if terms is None:
        return None
    awaited = None
    adjust: list[tuple[int, Any]] = []
    for sign, term in terms:
        if isinstance(term, dict) and term.get("kind") == "await":
            if awaited is not None:
                return None
            awaited = term
            continue
        if _has_await(term) or _contains_call(term):
            return None
        adjust.append((sign, term))
    if awaited is None:
        return None
    call = awaited.get("value")
    if not isinstance(call, dict) or call.get("kind") != "call":
        return None
    name = call.get("name")
    if name not in async_fns or name in sync:
        return None
    args = call.get("args") or []
    if len(args) != 1:
        return None
    total = None
    for sign, term in adjust:
        if total is None:
            total = term if sign == 1 else _binary("-", _int(0), term)
        else:
            total = _binary("+" if sign == 1 else "-", total, term)
    return name, args[0], total


def _await_local_call(
    child: Any, async_fns: dict[str, Any]
) -> dict[str, Any] | None:
    """`f(x).await_local(f__poll, x)` when `f(x)` cannot escape."""
    if not isinstance(child, dict) or child.get("kind") != "call":
        return None
    name = child.get("name")
    if name not in async_fns:
        return None
    args = child.get("args") or []
    if len(args) != 1:
        return None
    return _call(SM_AWAIT_LOCAL, [_var(f"{name}__poll"), args[0]])


def _awaits_are_synchronous(node: Any, sync: set[str]) -> bool:
    """Whether every `.await` here awaits a function that cannot suspend."""
    if isinstance(node, dict):
        if node.get("kind") == "await":
            inner = node.get("value")
            return (
                isinstance(inner, dict)
                and inner.get("kind") == "call"
                and inner.get("name") in sync
                and _awaits_are_synchronous(inner, sync)
            )
        return all(_awaits_are_synchronous(child, sync) for child in node.values())
    if isinstance(node, list):
        return all(_awaits_are_synchronous(item, sync) for item in node)
    return True


def _synchronous_async_fns(async_fns: dict[str, Any]) -> set[str]:
    """Async functions whose awaits never suspend, until a fixed point.

    `leaf(x) = x * 3` cannot suspend, so awaiting it is a call. A function that
    only awaits such functions cannot suspend either, so awaiting *it* is a call
    too, and so on. Anything that awaits a handle, the runtime or itself stays
    a real task.
    """
    sync: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, fn in async_fns.items():
            if name in sync:
                continue
            if _awaits_are_synchronous(fn.get("body") or [], sync):
                sync.add(name)
                changed = True
    return sync


def _lower_synchronous_awaits(node: Any, sync: set[str]) -> Any:
    """Rewrite `g(x).await` into a plain call to `g__call`."""
    if isinstance(node, list):
        return [_lower_synchronous_awaits(item, sync) for item in node]
    if not isinstance(node, dict):
        return node
    for key, value in list(node.items()):
        if isinstance(value, (dict, list)):
            node[key] = _lower_synchronous_awaits(value, sync)
    if node.get("kind") == "await":
        inner = node.get("value")
        if not (
            isinstance(inner, dict)
            and inner.get("kind") == "call"
            and inner.get("name") in sync
        ):
            raise _Unsupported("await without a synchronous callee")
        return {
            "kind": "call",
            "name": f"{inner['name']}__call",
            "args": list(inner.get("args") or []),
            "_line": node.get("_line"),
            "_col": node.get("_col"),
        }
    return node


def _call_decl(source: dict[str, Any], sync: set[str]) -> dict[str, Any]:
    """The ordinary function a non-suspending `async fn` becomes."""
    return {
        "name": f"{source['name']}__call",
        "source_name": f"{source['name']}__call",
        "public": False,
        "protected": False,
        "params": list(source.get("params") or []),
        "ret": source.get("ret"),
        "explicit_ret": True,
        "lifetimes": list(source.get("lifetimes") or []),
        "type_params": list(source.get("type_params") or []),
        "body": _lower_synchronous_awaits(
            copy.deepcopy(source.get("body") or []), sync
        ),
        "is_async": False,
        "method_owner": None,
        "trait_name": None,
        "noinline": False,
        "inline": False,
        "attributes": list(source.get("attributes") or []),
        "attribute_data": dict(source.get("attribute_data") or {}),
        "line": source.get("line", 0),
        "col": source.get("col", 0),
        "path": source.get("path"),
    }


def _var_uses(node: Any, name: str) -> int:
    """How many times `name` is read (declarations excluded)."""
    if isinstance(node, dict):
        if (
            node.get("kind") == "var"
            and node.get("name") == name
            and "type" not in node
            and "init" not in node
        ):
            return 1
        return sum(_var_uses(child, name) for child in node.values())
    if isinstance(node, list):
        return sum(_var_uses(item, name) for item in node)
    return 0


def _await_uses(node: Any, name: str) -> int:
    """How many `name.await` there are."""
    if isinstance(node, dict):
        if (
            node.get("kind") == "await"
            and isinstance(node.get("value"), dict)
            and node["value"].get("kind") == "var"
            and node["value"].get("name") == name
        ):
            return 1
        return sum(_await_uses(child, name) for child in node.values())
    if isinstance(node, list):
        return sum(_await_uses(item, name) for item in node)
    return 0


def _has_return(node: Any) -> bool:
    if isinstance(node, dict):
        if node.get("kind") in ("ret", "tail"):
            return True
        return any(_has_return(child) for child in node.values())
    if isinstance(node, list):
        return any(_has_return(item) for item in node)
    return False


def _recycle_loop(
    loop: dict[str, Any], async_fns: dict[str, Any], counter: list[int]
) -> list[dict[str, Any]]:
    """Take one frame for a loop instead of one per iteration.

    The shape is a handle that is declared and awaited inside the same
    iteration, which is what `var t = f(x); t.await;` in a loop is: the frame is
    free again by the end of the body, so the pool only needs to hand it out
    once. `start` + `free` per iteration costs two locked compare-and-swaps
    (~35 ns); `reset` + `run_recycled` is seven stores and a call.
    """
    body = loop.get("body") or []
    if _has_return(body):
        return [loop]  # an early `ret` would skip the frame's release
    for _index, stmt in enumerate(body):
        if not isinstance(stmt, dict) or stmt.get("kind") != "var":
            continue
        init = stmt.get("init")
        name = stmt.get("name")
        if stmt.get("type") not in (None, "infer", "*u8") or not name:
            continue
        if not isinstance(init, dict) or init.get("kind") != "call":
            continue
        callee = init.get("name")
        if callee not in async_fns:
            continue
        args = init.get("args") or []
        if len(args) != 1:
            continue
        # Exactly one read, and that read is the await: the handle is born and
        # consumed in the same iteration, so the frame is free again by the end
        # of the body.
        if _var_uses(loop, name) != 1 or _await_uses(loop, name) != 1:
            continue
        counter[0] += 1
        frame = f"__pooled{counter[0]}"
        # `t.await` becomes a drive of the frame we own.
        stmt["kind"] = "assign"
        stmt["target"] = {"kind": "var", "name": frame, "_line": stmt.get("_line"), "_col": stmt.get("_col")}
        stmt["value"] = _call(SM_RESET, [_var(frame), _var(f"{callee}__poll"), args[0]])
        stmt["op"] = "="
        stmt.pop("type", None)
        stmt.pop("init", None)
        loop["body"] = _replace_awaited(loop.get("body") or [], name, frame)
        return [
            {
                "kind": "var",
                "name": frame,
                "type": "*u8",
                "init": _call(SM_START, [_var(f"{callee}__poll"), _int(0)]),
                "_line": loop.get("_line"),
                "_col": loop.get("_col"),
            },
            loop,
            _expr_stmt(_call(SM_FREE, [_var(frame)])),
        ]
    return [loop]


def _replace_awaited(node: Any, name: str, frame: str) -> Any:
    """Turn `name.await` into a drive of the loop's own frame."""
    if isinstance(node, list):
        for index, item in enumerate(node):
            node[index] = _replace_awaited(item, name, frame)
        return node
    if not isinstance(node, dict):
        return node
    if (
        node.get("kind") == "await"
        and isinstance(node.get("value"), dict)
        and node["value"].get("kind") == "var"
        and node["value"].get("name") == name
    ):
        return _call(SM_RUN_RECYCLED, [_var(frame)])
    for key, child in list(node.items()):
        if isinstance(child, (dict, list)):
            node[key] = _replace_awaited(child, name, frame)
    return node


def _handle_assignment(loop: dict[str, Any], async_fns: dict[str, Any]) -> Any:
    """`(name, callee, argument)` for the single `t = f(x);` in a loop body."""
    found = None
    for stmt in loop.get("body") or []:
        if not isinstance(stmt, dict) or stmt.get("kind") != "assign":
            continue
        target, value = stmt.get("target"), stmt.get("value")
        if (
            not isinstance(target, dict)
            or target.get("kind") != "var"
            or not isinstance(value, dict)
            or value.get("kind") != "call"
        ):
            continue
        name = target.get("name")
        if not name or value.get("name") not in async_fns:
            continue
        if found is not None and found[0] != name:
            return None  # two different handles in one body
        found = (name, value.get("name"), (value.get("args") or [None])[0])
    return found


def _declaration_before(
    body: list[Any], index: int, name: str
) -> int | None:
    """Where `name` is declared before `body[index]`, if anywhere."""
    for position in range(index - 1, -1, -1):
        stmt = body[position]
        if (
            isinstance(stmt, dict)
            and stmt.get("kind") == "var"
            and stmt.get("name") == name
            and ("type" in stmt or "init" in stmt)
        ):
            return position
    return None


def _recycle_hoisted(
    body: list[Any], index: int, async_fns: dict[str, Any], counter: list[int]
) -> bool:
    """Recycle a handle that is declared before the loop and reused inside it.

    `var t = ...; while .. { t = f(x); sum += t.await; }` is the same lifetime as
    the loop-local form -- the frame is only needed inside the iteration -- so
    the declaration becomes the one frame and the loop re-initializes it. The
    rewrite needs the variable to have exactly two reads/writes in the whole
    function, both inside the loop: anything else (a use before it is assigned,
    a use after the loop) keeps the pooled path.
    """
    if not isinstance(body[index], dict) or body[index].get("kind") != "while":
        return False
    loop = body[index]
    assignment = _handle_assignment(loop, async_fns)
    if assignment is None:
        return False
    name, callee, argument = assignment
    if argument is None or _has_return(loop.get("body") or []):
        return False
    if _var_uses(loop, name) != 2 or _await_uses(loop, name) != 1:
        return False
    if _var_uses(body, name) != 2:
        return False  # read or written somewhere outside the loop
    declared = _declaration_before(body, index, name)
    if declared is None:
        return False
    declaration = body[declared]
    if declaration.get("type") not in (None, "infer", "*u8"):
        return False
    counter[0] += 1
    frame = f"__pooled{counter[0]}"
    declaration["name"] = frame
    declaration["type"] = "*u8"
    declaration["init"] = _call(SM_START, [_var(f"{callee}__poll"), _int(0)])
    for stmt in loop.get("body") or []:
        if (
            isinstance(stmt, dict)
            and stmt.get("kind") == "assign"
            and isinstance(stmt.get("target"), dict)
            and stmt["target"].get("name") == name
        ):
            stmt["target"] = _var(frame)
            stmt["value"] = _call(
                SM_RESET, [_var(frame), _var(f"{callee}__poll"), argument]
            )
    loop["body"] = _replace_awaited(loop.get("body") or [], name, frame)
    body.insert(index + 1, _expr_stmt(_call(SM_FREE, [_var(frame)])))
    return True


def _recycle_loops(
    body: Any, async_fns: dict[str, Any], counter: list[int]
) -> Any:
    if not isinstance(body, list):
        return body
    index = 0
    while index < len(body):
        stmt = body[index]
        if isinstance(stmt, dict) and stmt.get("kind") == "while":
            if isinstance(stmt.get("body"), list):
                stmt["body"] = _recycle_loops(stmt["body"], async_fns, counter)
            # A handle declared inside the iteration ...
            spliced = _recycle_loop(stmt, async_fns, counter)
            if len(spliced) == 3:
                body[index : index + 1] = spliced
                index += len(spliced)
                continue
            # ... or one declared before the loop and reused inside it.
            if _recycle_hoisted(body, index, async_fns, counter):
                index += 2  # the loop and the release spliced after it
                continue
            index += 1
            continue
        if isinstance(stmt, dict):
            for key in ("body", "yes", "no"):
                if isinstance(stmt.get(key), list):
                    stmt[key] = _recycle_loops(stmt[key], async_fns, counter)
        index += 1
    return body


def _has_await(node: Any) -> bool:
    if isinstance(node, dict):
        if node.get("kind") == "await":
            return True
        return any(_has_await(child) for child in node.values())
    if isinstance(node, list):
        return any(_has_await(item) for item in node)
    return False


def _rewrite(
    node: Any,
    async_fns: dict[str, Any],
    state_machine: bool,
    sync: set[str] | None = None,
) -> Any:
    sync = sync or set()
    """Rewrite calls to async functions and `.await` in the remaining code."""
    if isinstance(node, list):
        for index, item in enumerate(node):
            node[index] = _rewrite(item, async_fns, state_machine, sync)
        return node
    if not isinstance(node, dict):
        return node

    for key, value in list(node.items()):
        if isinstance(value, (dict, list)):
            node[key] = _rewrite(value, async_fns, state_machine, sync)

    kind = node.get("kind")
    if kind == "await":
        # `f(x).await` outside an async function: the frame need not reach the
        # arena either, since the handle never leaves this expression.
        inner = node.get("value")
        if (
            state_machine
            and isinstance(inner, dict)
            and inner.get("kind") == "call"
            and inner.get("name") == SM_START
        ):
            args = list(inner.get("args") or [])
            if len(args) == 2:
                poll_ref = args[0]
                callee = (
                    poll_ref["name"][: -len("__poll")]
                    if poll_ref.get("kind") == "var"
                    and str(poll_ref.get("name")).endswith("__poll")
                    else None
                )
                if callee in sync:
                    # The callee never suspends: the await is a call.
                    return {
                        "kind": "call",
                        "name": f"{callee}__call",
                        "args": [args[1]],
                        "_line": node.get("_line"),
                        "_col": node.get("_col"),
                    }
            return {
                "kind": "call",
                "name": SM_AWAIT_LOCAL,
                "args": args,
                "_line": node.get("_line"),
                "_col": node.get("_col"),
            }
        return {
            "kind": "call",
            "name": SM_RUN if state_machine else CORO_RUN,
            "args": [node["value"]],
            "_line": node.get("_line"),
            "_col": node.get("_col"),
        }
    if kind == "call" and node.get("name") in async_fns:
        callee = node["name"]
        if state_machine:
            return {
                "kind": "call",
                "name": SM_START,
                "args": [
                    {"kind": "var", "name": f"{callee}__poll"},
                    *node.get("args", []),
                ],
                "_line": node.get("_line"),
                "_col": node.get("_col"),
            }
        return {
            "kind": "call",
            "name": CORO_SPAWN,
            "args": [{"kind": "var", "name": callee}, *node.get("args", [])],
            "_line": node.get("_line"),
            "_col": node.get("_col"),
        }
    return node
