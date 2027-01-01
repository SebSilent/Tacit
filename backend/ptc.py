"""Programmatic tool calling: one round trip, several tool calls, written as code.

A model that wants three files read and one line distilled from each of them pays
three round trips for it today: each call resends the whole conversation, and the
model spends its turns shuttling text between itself and the tools. This lets it say
so once:

    heads = [read_file(p) for p in ["a.py", "b.py", "c.py"]]
    "\\n".join(h.splitlines()[0] for h in heads)

The program runs here, against the tools this session was actually offered, and what
comes back is the value of its last expression plus the log of the calls it made.
Every one of those calls is a real tool call: it has an id, it emits the same
tool_start/tool_end events, it is stop-checked, and it is refused by the same policy
table that refuses it in a batch.

**What it is not.** Not Python. There are no imports, no classes, no functions
defined by the program, no attribute access on anything the harness holds, no
`eval`, no `exec`, no file or network reach of its own — the only effects a program
can have are the tool calls it names, and those go through the same door the agent
uses. It is an AST walk over a small expression language with assignment, chosen
because the alternative (spawning a Python subprocess) hands the model the whole
standard library and the filesystem, which is a different capability and a bigger
conversation than this one.

Off by default. `TACIT_PTC` / the `ptc` preference, optionally narrowed to families
via `ptcModels`: a model that writes a program that does not compile spends a turn
learning that, and not every model does.
"""

from __future__ import annotations

import ast
import time

from . import config

PROGRAM_TOOL = "run_program"

_SCHEMA = {"type": "function", "function": {
    "name": PROGRAM_TOOL,
    "description": (
        "Run a short program against this session's read-only tools instead of "
        "calling them one round at a time. Python-shaped expressions with plain "
        "assignments, comprehensions and f-strings; no imports, no definitions, no "
        "writing. Every tool you name must already be one of yours, called by name "
        "with named arguments, and the value of the last expression is returned "
        "along with the log of the calls that ran. Use it when several reads feed "
        "one answer - gathering headers, counting matches, comparing files - and "
        "call the tools directly when the next call depends on what one returned."),
    "parameters": {"type": "object", "properties": {
        "program": {"type": "string",
                    "description": "the program, one expression per line"}},
        "required": ["program"]}}}


def available(ref: str | None = None) -> bool:
    """Whether the program tool is offered for this session."""
    try:
        if not config.ptc_enabled():
            return False
        families = config.ptc_families()
        if families == "off":
            return False
        if isinstance(families, list):
            from . import agent
            fam = agent.config.model_family(ref)
            if not fam or fam not in families:
                return False
        return len(_bind_tools(_offered_names())) >= 2
    except Exception:  # noqa: BLE001 - an unavailable tool is a missing schema, not an error
        return False


def _offered_names() -> list[str]:
    from . import agent
    return list(agent.EXECS.keys())


def extra_schemas(readonly: bool = False, ref: str | None = None) -> list[dict]:
    """The schema to append at request time, or none.

    A read-only caller keeps it: a program can only call tools the policy table
    already lets overlap, and reading through a loop is still reading.
    """
    return [dict(_SCHEMA)] if available(ref) else []

# The grammar, as a node set. Anything outside it is refused before anything runs,
# so an unsupported construct is a compile error rather than a half-executed program.
_ALLOWED = (
    ast.Module, ast.Expr, ast.Assign, ast.Return, ast.Name, ast.Load, ast.Store,
    ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set, ast.Call, ast.keyword,
    ast.Attribute,        # only ever on a value the program was handed; checked at run time
    ast.Subscript, ast.Slice, ast.Starred,
    ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
    ast.IfExp, ast.Lambda, ast.comprehension,
    ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp,
    ast.JoinedStr, ast.FormattedValue, ast.arguments, ast.arg,
    # Operators and contexts are nodes too and `ast.walk` visits them: a program's
    # `+` is an `ast.Add`, so leaving them out would refuse every arithmetic.
    # Only the concrete operators are listed. The abstract bases (ast.operator,
    # ast.cmpop, ...) would admit every one of them by isinstance, including the
    # exponent below.
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.USub, ast.UAdd, ast.Not, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.In, ast.NotIn, ast.And, ast.Or, ast.If,
)

# `**` is missing from that list on purpose. It is the one arithmetic operator that
# turns a constant into a denial of service - `2 ** 99999999` is a number a machine
# will spend longer computing than the turn has - and no digest of three files needs
# it. A program that writes it gets a compile error naming the operator.


_BINOPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.Div: lambda a, b: a / b,
    ast.Mod: lambda a, b: a % b,
}
_CMPS = {
    ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b,
    ast.Lt: lambda a, b: a < b, ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}
_UNARY = {ast.Not: lambda a: not a, ast.USub: lambda a: -a, ast.UAdd: lambda a: +a}

# Methods a program may call on the values it holds. Every one is pure with respect
# to the outside world; nothing here opens a file, resolves a name or touches a
# process, because a program's only permitted effect is a tool call.
_METHODS = {
    "str": {"split", "splitlines", "strip", "lstrip", "rstrip", "lower", "upper",
            "startswith", "endswith", "replace", "find", "count", "join", "format",
            "split(", "casefold", "removeprefix", "removesuffix", "zfill"},
}
_METHODS["list"] = {"join", "count", "index", "copy", "startswith", "endswith"}
_METHODS["dict"] = {"get", "keys", "values", "items", "count", "index"}
_METHODS["set"] = {"union", "intersection", "difference", "issubset", "issuperset"}
_METHODS["tuple"] = set(_METHODS["list"])

_SAFE_BUILTINS = {
    "len": len, "str": str, "int": int, "float": float, "bool": bool, "list": list,
    "dict": dict, "set": set, "tuple": tuple, "sorted": sorted, "min": min, "max": max,
    "sum": sum, "abs": abs, "round": round, "repr": repr, "any": any, "all": all,
    "enumerate": enumerate, "zip": zip, "reversed": reversed, "map": map, "filter": filter,
    # `range` is intercepted in `call` so the size can be refused before it is
    # walked; it is listed here only so the name resolves as a builtin at all.
    "range": range,
}


class ProgramError(RuntimeError):
    """Why the program will not run, or did not finish. Always says which."""


def _type_key(value) -> str:
    return type(value).__name__


def _known_tool_names() -> set:
    from . import agent
    return set(agent.EXECS.keys()) | {agent.SUBTASK, "research", PROGRAM_TOOL}


def _bind_tools(names) -> dict:
    """The tool names a program may call, from the set this session was offered."""
    from . import agent
    bound = {}
    for name in names or []:
        fn = getattr(agent.EXECS, "get", None) and agent.EXECS.get(name)
        if fn is None:
            continue                      # dispatched elsewhere: research, task, MCP, plugins
        if agent.tool_policy(name) == agent.POLICY_EXCLUSIVE:
            continue                      # it writes, and a program may not write
        bound[name] = fn
    return bound


# The runner's own clock, named so a test can move time past a deadline instead of
# sleeping to it - a scheduler test that waits is a test of the machine's load.
_clock = time.monotonic


class _Runner:
    """One program, one environment, one budget."""

    def __init__(self, env, steps, calls, deadline, stop=None):
        self.env = env
        self.steps = int(steps)
        self.spent = 0
        self.call_limit = int(calls)
        self.calls = 0
        self.deadline = deadline
        self.stop = stop
        self.log = []

    def _tick(self, cost=1):
        self.spent += cost
        if self.spent > self.steps:
            raise ProgramError(f"the program ran out of steps ({self.steps})")
        if self.stop is not None and self.stop.is_set():
            raise ProgramError("the turn was stopped")
        if self.deadline is not None and _clock() > self.deadline:
            raise ProgramError("the program ran out of wall budget")

    # ── compile ──────────────────────────────────────────────────────────
    def compile(self, source: str) -> ast.AST:
        try:
            tree = ast.parse(str(source or ""), mode="exec")
        except SyntaxError as e:
            raise ProgramError(f"syntax error at line {e.lineno}: {e.msg}") from e
        for node in ast.walk(tree):
            if not isinstance(node, _ALLOWED):
                raise ProgramError(f"{type(node).__name__} is outside the program language "
                                   "(no imports, no classes, no def, no global state)")
            if isinstance(node, ast.Attribute) and str(node.attr).startswith("_"):
                raise ProgramError(f"attribute '{node.attr}' is not reachable from a program")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and str(node.func.attr) in {"__class__", "__init__", "__globals__"}:
                raise ProgramError("that call is not reachable from a program")
        if not tree.body:
            raise ProgramError("the program is empty")
        return tree

    # ── execute ──────────────────────────────────────────────────────────
    def exec(self, tree) -> object:
        value = None
        for stmt in tree.body:
            if isinstance(stmt, ast.Expr):
                value = self.eval(stmt.value, self.env)
            elif isinstance(stmt, ast.Assign):
                target = stmt.targets[0]
                if not isinstance(target, ast.Name):
                    raise ProgramError("a program assigns to plain names only")
                self.env[target.id] = self.eval(stmt.value, self.env)
            elif isinstance(stmt, ast.Return):
                return self.eval(stmt.value, self.env)
            else:
                raise ProgramError(f"{type(stmt).__name__} is outside the program language")
        return value

    def eval(self, node, env):
        self._tick()
        t = type(node)
        if t is ast.Constant:
            return node.value
        if t is ast.Name:
            if node.id in env:
                return env[node.id]
            raise ProgramError(f"unknown name '{node.id}'")
        if t is ast.List:
            return [self.eval(e, env) for e in node.elts]
        if t is ast.Tuple:
            return tuple(self.eval(e, env) for e in node.elts)
        if t is ast.Set:
            return {self.eval(e, env) for e in node.elts}
        if t is ast.Dict:
            return {self.eval(k, env): self.eval(v, env) for k, v in zip(node.keys, node.values)}
        if t is ast.BinOp:
            fn = _BINOPS.get(type(node.op))
            if fn is None:
                raise ProgramError(f"operator {type(node.op).__name__} is not available")
            a, b = self.eval(node.left, env), self.eval(node.right, env)
            if isinstance(node.op, ast.Pow) and isinstance(b, int) and abs(b) > 32:
                raise ProgramError("an exponent past 32 is a denial of service, not arithmetic")
            return fn(a, b)
        if t is ast.BoolOp:
            if isinstance(node.op, ast.Or):
                for v in node.values:
                    out = self.eval(v, env)
                    if out:
                        return out
                return out
            out = True
            for v in node.values:
                out = self.eval(v, env)
                if not out:
                    return out
            return out
        if t is ast.UnaryOp:
            fn = _UNARY.get(type(node.op))
            if fn is None:
                raise ProgramError("that unary operator is not available")
            return fn(self.eval(node.operand, env))
        if t is ast.Compare:
            left = self.eval(node.left, env)
            for op, comparator in zip(node.ops, node.comparators):
                fn = _CMPS.get(type(op))
                if fn is None:
                    raise ProgramError(f"comparison {type(op).__name__} is not available")
                right = self.eval(comparator, env)
                if not fn(left, right):
                    return False
                left = right
            return True
        if t is ast.IfExp:
            return (self.eval(node.body, env) if self.eval(node.test, env)
                    else self.eval(node.orelse, env))
        if t is ast.Lambda:
            names = [a.arg for a in node.args.args]
            body = node.body

            def _lam(*args):
                if len(args) != len(names):
                    raise ProgramError(f"the lambda wants {len(names)} arguments")
                scope = dict(env)
                scope.update(dict(zip(names, args)))
                return self.eval(body, scope)
            return _lam
        if t in (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp):
            return self.comprehension(node, env)
        if t is ast.JoinedStr:
            return "".join(self._text_part(v, env) for v in node.values)
        if t is ast.FormattedValue:
            return str(self.eval(node.value, env))
        if t is ast.Subscript:
            target = self.eval(node.value, env)
            if isinstance(node.slice, ast.Slice):
                lo = self.eval(node.slice.lower, env) if node.slice.lower else None
                hi = self.eval(node.slice.upper, env) if node.slice.upper else None
                return target[slice(lo, hi)]
            return target[self.eval(node.slice, env)]
        if t is ast.Attribute:
            owner = self.eval(node.value, env)
            allowed = _METHODS.get(_type_key(owner))
            if allowed is None or node.attr not in allowed:
                raise ProgramError(f"'{node.attr}' is not reachable on a {_type_key(owner)}")
            return getattr(owner, node.attr)
        if t is ast.Call:
            return self.call(node, env)
        raise ProgramError(f"{t.__name__} is outside the program language")

    def _text_part(self, node, env):
        if isinstance(node, ast.Constant):
            return str(node.value)
        return str(self.eval(node, env))

    def comprehension(self, node, env):
        out = []
        keys = []
        first = node.generators[0]

        def walk(gen_index, scope):
            self._tick()
            gen = node.generators[gen_index]
            iterable = self.eval(gen.iter, scope)
            if hasattr(iterable, "__length_hint__") or hasattr(iterable, "__iter__"):
                iterable = list(iterable)
            if len(iterable) > config.ptc_max_iter():
                raise ProgramError(f"a comprehension may not iterate past {config.ptc_max_iter()}")
            for item in iterable:
                self._tick()
                if self.stop is not None and self.stop.is_set():
                    raise ProgramError("the turn was stopped")
                inner = dict(scope)
                if not self.bind(gen.target, item, inner):
                    continue
                if all(self.eval(cond, inner) for cond in gen.ifs):
                    if gen_index + 1 < len(node.generators):
                        walk(gen_index + 1, inner)
                    elif isinstance(node, ast.DictComp):
                        keys.append(self.eval(node.key, inner))
                        out.append(self.eval(node.value, inner))
                    else:
                        out.append(self.eval(node.elt, inner))

        walk(0, dict(env))
        if isinstance(node, ast.DictComp):
            return dict(zip(keys, out))
        if isinstance(node, ast.SetComp):
            return set(out)
        if isinstance(node, ast.GeneratorExp):
            return iter(out)
        return out

    def bind(self, target, value, scope) -> bool:
        if isinstance(target, ast.Name):
            scope[target.id] = value
            return True
        if isinstance(target, (ast.Tuple, ast.List)):
            try:
                items = list(value)
            except TypeError:
                return False
            if len(items) != len(target.elts):
                return False
            for t, v in zip(target.elts, items):
                self.bind(t, v, scope)
            return True
        raise ProgramError("a comprehension binds to names or tuples only")

    def call(self, node, env):
        func = node.func
        if isinstance(func, ast.Name) and func.id in _SAFE_BUILTINS:
            fn = _SAFE_BUILTINS[func.id]
            if func.id == "range":
                return self._range(*[self.eval(a, env) for a in node.args])
            args = [self.eval(a, env) for a in node.args]
            kwargs = {k.arg: self.eval(k.value, env) for k in node.keywords if k.arg}
            self._tick(2)
            try:
                return fn(*args, **kwargs)
            except TypeError as e:
                raise ProgramError(f"{func.id}: {e}") from e
        if isinstance(func, ast.Name) and func.id in self.env.get("__tools__", {}):
            return self.tool_call(func.id, node, env)
        if isinstance(func, ast.Name) and func.id in _known_tool_names():
            # The model was offered this tool, so it is a real name - just not one a
            # program may call. The refusal says which policy excluded it, because
            # "unknown name" would send the model off looking for a typo.
            from . import agent
            raise ProgramError(f"{func.id} is {agent.tool_policy(func.id)} and cannot run "
                               "inside a program; call it as its own tool instead")
        if isinstance(func, ast.Attribute):
            owner = self.eval(func.value, env)
            allowed = _METHODS.get(_type_key(owner))
            if allowed is None or func.attr not in allowed:
                raise ProgramError(f"'{func.attr}' is not callable on a {_type_key(owner)}")
            args = [self.eval(a, env) for a in node.args]
            self._tick(2)
            try:
                return getattr(owner, func.attr)(*args)
            except TypeError as e:
                raise ProgramError(f"{_type_key(owner)}.{func.attr}: {e}") from e
        raise ProgramError("a program calls a tool, a built-in, or a method of a value it holds")

    def _range(self, *args):
        if not 1 <= len(args) <= 3:
            raise ProgramError("range takes one to three arguments")
        try:
            r = range(*(int(a) for a in args))
        except (TypeError, ValueError) as e:
            raise ProgramError(f"range: {e}") from e
        if len(r) > config.ptc_max_iter():
            # Caught here rather than at the comprehension, because a program that
            # asks for a hundred million steps has said what it means already.
            raise ProgramError(f"range is capped at {config.ptc_max_iter()} steps")
        return r

    def tool_call(self, name, node, env):
        import inspect
        from . import agent
        self.calls += 1
        if self.calls > self.call_limit:
            raise ProgramError(f"the program made more than {self.call_limit} tool calls")
        if self.stop is not None and self.stop.is_set():
            raise ProgramError("the turn was stopped")
        for a in node.args:
            if isinstance(a, ast.Starred):
                raise ProgramError("*args is not available to a program")
        for kw in node.keywords:
            if kw.arg is None:
                raise ProgramError("**kwargs are not available to a program")
        # Positional arguments are mapped onto the tool's own parameter order, so
        # read_file("a.py") means what it means at the top level. The order comes
        # from the function the registry already holds, not from a copy here.
        params = [p for p in inspect.signature(agent.EXECS[name]).parameters
                  if p not in ("project", "session", "stop", "meta")]
        args = {}
        if len(node.args) > len(params):
            raise ProgramError(f"{name} takes {len(params)} written arguments")
        for p, a in zip(params, node.args):
            args[p] = self.eval(a, env)
        for kw in node.keywords:
            args[kw.arg] = self.eval(kw.value, env)
        out = {}
        call = {"id": f"prog{self.calls}"}
        # `call_tool` is a generator: nothing runs, and nothing is written to `out`,
        # until it is consumed. The events it yields (a sub-agent's progress, a
        # streamed shell) are collected rather than dropped, so a program's log can
        # say what its calls produced beyond the return value.
        events = []
        for ev in agent.call_tool(name, args, env.get("__ctx__") or {}, out, call):
            events.append(ev)
        result = str(out.get("result", ""))
        failed = bool((out.get("meta") or {}).get("is_error")) or result.startswith("ERROR:")
        self.log.append({"id": call["id"], "name": name, "args": args,
                         "result": result[:400], "is_error": failed})
        return result


def _render(value) -> str:
    if value is None:
        return "(the program returned no value)"
    if isinstance(value, str):
        return value
    try:
        return repr(value)
    except Exception:  # noqa: BLE001
        return str(value)


def run_program(source: str, ctx: dict | None = None, offered=None):
    """Execute one program. Returns (text, events).

    The events are the tool calls it made, each with the id the loop will report, so
    a reader of the transcript can tell which call produced which part of the answer.
    """
    from . import agent
    ctx = ctx or {}
    # The switch is enforced at the call as well as at the schema: a model that
    # remembers `run_program` from an earlier session can still emit it, and the
    # honest answer is the refusal rather than a program that runs anyway.
    if not available(ctx.get("ref")):
        return ("ERROR: programmatic tool calling is off; the setting is `ptc` "
                "(TACIT_PTC)"), []
    work = ctx.get("work")
    deadline = getattr(work, "deadline", None) if work is not None else None
    names = list(offered if offered is not None else (ctx.get("allowed_tools") or agent.EXECS.keys()))
    bound = _bind_tools(names)
    env = dict(_SAFE_BUILTINS)
    env.update(bound)
    env["__tools__"] = bound
    env["__ctx__"] = ctx
    runner = _Runner(env, config.ptc_max_steps(), config.ptc_max_calls(),
                     deadline, ctx.get("stop"))
    try:
        tree = runner.compile(source)
        value = runner.exec(tree)
        head = _render(value)
    except ProgramError as e:
        head = f"ERROR: {e}"
    except RecursionError:
        head = "ERROR: the program nested deeper than the interpreter allows"
    except Exception as e:  # noqa: BLE001 - a tool raising inside a program is a failed program
        head = f"ERROR: the program stopped: {type(e).__name__}: {str(e)[:160]}"
    log = runner.log
    tail = (f"\n\n{len(log)} tool call(s) ran:" if log else "")
    for row in log[:12]:
        tail += (f"\n  {row['id']} {row['name']} -> "
                 f"{'error: ' if row['is_error'] else ''}{row['result'][:120]}")
    return head + tail, log
