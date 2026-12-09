"""A small, deterministic AST mutation generator.

Why not mutmut? mutmut 3 rewrites the whole source tree with trampolines so it can
switch mutants on at runtime. That's fast for running a project's own suite, but here
each mutant must be a standalone edit that can be applied to a clean copy outside the
agent's sandbox. So each mutant is stored as (start offset, end offset, replacement)
against the pinned file, which is exact, tiny, and easy to audit.

Only the matched node's source text is replaced (wrapped in parentheses), so comments
and formatting elsewhere in the file are untouched and line numbers don't shift.

Operator set version 2 (``MUTATOR_VERSION``). Each mutant has a family:

- operator: BinOp/Compare/BoolOp swaps, RemoveNot, bool flip, Int+1, AugAssign swap (v1),
  UnaryNeg (``-x`` -> ``x``).
- statement: ReturnNone (v1), StmtDelete (single-line call/assign/aug-assign/raise -> ``pass``).
- condition: CondTrue / CondFalse on ``if``/``elif`` tests, CondFalse only on ``while``.
- loop: Break/Continue swaps (v1), ZeroIterLoop (``for t in xs`` -> ``for t in []``).
- exception: ExcBroaden (``except SomeError`` -> ``except Exception``).
- python_api: the PyTation operators, derived from real Python bug fixes (PySStuBs):
  RemExpCond, RemFuncArg, RemConvFunc, RemElCont, RemAttrAcc, RemMetCall.

Statement deletion and condition replacement are added because real-fault coupling
studies find them among the operators whose mutants best stand in for real faults.

Future work (needs type information): ChUsedAttr (swap an attribute for another of the
same object) and variable swap (use another in-scope variable of the same type).
"""
from __future__ import annotations

import ast
from dataclasses import dataclass

from .task import Mutant

MUTATOR_VERSION = "2"

BINOP_SWAP = {
    ast.Add: ast.Sub, ast.Sub: ast.Add,
    ast.Mult: ast.Div, ast.Div: ast.Mult,
    ast.FloorDiv: ast.Div, ast.Mod: ast.FloorDiv,
    ast.LShift: ast.RShift, ast.RShift: ast.LShift,
    ast.BitAnd: ast.BitOr, ast.BitOr: ast.BitAnd,
}
CMP_SWAP = {
    ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.In: ast.NotIn, ast.NotIn: ast.In,
    ast.Is: ast.IsNot, ast.IsNot: ast.Is,
}
BOOL_SWAP = {ast.And: ast.Or, ast.Or: ast.And}


@dataclass
class _Site:
    node: ast.AST
    op: str
    replacement: str


def _annotation_nodes(tree: ast.AST) -> set[int]:
    """ids of every node inside a type annotation, a docstring, or a decorator."""
    skip: set[int] = set()

    def mark(n: ast.AST | None) -> None:
        if n is not None:
            for sub in ast.walk(n):
                skip.add(id(sub))

    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            mark(n.returns)
            for a in n.args.args + n.args.kwonlyargs + n.args.posonlyargs:
                mark(a.annotation)
            for a in (n.args.vararg, n.args.kwarg):
                if a:
                    mark(a.annotation)
            for d in n.decorator_list:
                mark(d)
        if isinstance(n, ast.AnnAssign):
            mark(n.annotation)
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = n.body
            if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
                    and isinstance(body[0].value.value, str):
                mark(body[0])
        # __all__ = [...] and `if TYPE_CHECKING:` blocks are not behaviour.
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in n.targets):
            mark(n)
        if isinstance(n, ast.If) and isinstance(n.test, ast.Name) and n.test.id == "TYPE_CHECKING":
            mark(n)
    return skip


CONV_FUNCS = {"int", "float", "str", "bool", "list", "tuple", "set", "dict"}
BROAD_EXC = {"Exception", "BaseException"}
LOG_NAMES = {"logging", "logger", "log", "loggers"}
MAX_ELT_MUTANTS = 5  # RemElCont: at most this many per literal

# Family of each operator (the build cap round-robins over these, so no family dominates).
FAMILY_BY_OP = {
    "ReturnNone": "statement", "StmtDelete": "statement",
    "CondTrue": "condition", "CondFalse": "condition",
    "Break": "loop", "Continue": "loop", "ZeroIterLoop": "loop",
    "ExcBroaden": "exception",
    "RemExpCond": "python_api", "RemFuncArg": "python_api", "RemConvFunc": "python_api",
    "RemElCont": "python_api", "RemAttrAcc": "python_api", "RemMetCall": "python_api",
}
FAMILIES = ("operator", "condition", "statement", "loop", "exception", "python_api")


def family_of(op: str) -> str:
    """Family for an op name. Everything not listed (BinOp/Compare/BoolOp swaps, RemoveNot,
    bool flip, Int+1, AugAssign swap, UnaryNeg) is "operator"."""
    return FAMILY_BY_OP.get(op.split("->")[0].split("[")[0], "operator")


def _parents(tree: ast.AST) -> dict[int, ast.AST]:
    return {id(c): p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}


def _module_names(tree: ast.AST) -> set[str]:
    """Names bound by `import x` / `import x.y` / `import x as y` (module-qualified roots)."""
    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                names.add(a.asname or a.name.split(".")[0])
    return names


def _root_name(n: ast.AST) -> str | None:
    while isinstance(n, ast.Attribute):
        n = n.value
    return n.id if isinstance(n, ast.Name) else None


def _is_print_or_logging(call: ast.Call) -> bool:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id == "print"
    parts = []
    while isinstance(f, ast.Attribute):
        parts.append(f.attr)
        f = f.value
    if isinstance(f, ast.Name):
        parts.append(f.id)
    return any(p.lower().strip("_") in LOG_NAMES for p in parts)


def _spread(n: int, k: int) -> list[int]:
    """k indices spread evenly over range(n) (all of them when n <= k)."""
    if n <= k:
        return list(range(n))
    return sorted({round(i * (n - 1) / (k - 1)) for i in range(k)})


def _p(node: ast.AST) -> str:
    return f"({ast.unparse(node)})"


def _sites(tree: ast.AST) -> list[_Site]:
    skip = _annotation_nodes(tree)
    parents = _parents(tree)
    modules = _module_names(tree)
    sites: list[_Site] = []

    def add(node: ast.AST, op: str, replacement: str) -> None:
        sites.append(_Site(node, op, replacement))

    for n in ast.walk(tree):
        if id(n) in skip or not hasattr(n, "lineno"):
            continue
        parent = parents.get(id(n))

        # ---- v1 operators
        if isinstance(n, ast.BinOp) and type(n.op) in BINOP_SWAP:
            new = BINOP_SWAP[type(n.op)]
            add(n, f"{type(n.op).__name__}->{new.__name__}", _p(ast.BinOp(left=n.left, op=new(), right=n.right)))
        if isinstance(n, ast.Compare):
            for i, op in enumerate(n.ops):
                if type(op) in CMP_SWAP:
                    new = CMP_SWAP[type(op)]
                    ops = list(n.ops)
                    ops[i] = new()
                    add(n, f"{type(op).__name__}->{new.__name__}",
                        _p(ast.Compare(left=n.left, ops=ops, comparators=n.comparators)))
        if isinstance(n, ast.BoolOp):
            new = BOOL_SWAP[type(n.op)]
            add(n, f"{type(n.op).__name__}->{new.__name__}", _p(ast.BoolOp(op=new(), values=n.values)))
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            add(n, "RemoveNot", _p(n.operand))
        if isinstance(n, ast.Constant) and type(n.value) is bool:
            add(n, f"{n.value}->{not n.value}", str(not n.value))
        if isinstance(n, ast.Constant) and type(n.value) is int:
            add(n, "Int+1", str(n.value + 1))
        if isinstance(n, ast.Return) and n.value is not None and not (
                isinstance(n.value, ast.Constant) and n.value.value is None):
            add(n, "ReturnNone", "return None")
        if isinstance(n, ast.AugAssign) and type(n.op) in (ast.Add, ast.Sub):
            new = ast.Sub if isinstance(n.op, ast.Add) else ast.Add
            add(n, f"Aug{type(n.op).__name__}->{new.__name__}",
                ast.unparse(ast.AugAssign(target=n.target, op=new(), value=n.value)))
        if isinstance(n, ast.Break):
            add(n, "Break->Continue", "continue")
        if isinstance(n, ast.Continue):
            add(n, "Continue->Break", "break")

        # ---- v2: statement deletion (single-line statements only)
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.Raise)) or (
                isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)):
            if n.lineno == n.end_lineno:
                add(n, "StmtDelete", "pass")

        # ---- v2: condition replacement
        if isinstance(n, (ast.If, ast.While)) and not isinstance(n.test, ast.Constant) \
                and id(n.test) not in skip:
            if isinstance(n, ast.If):  # `elif` is an If nested in orelse, so it is covered too
                add(n.test, "CondTrue", "True")
            add(n.test, "CondFalse", "False")  # `while` only gets CondFalse: CondTrue may loop forever

        # ---- v2: zero-iteration loop (sync `for` only: `async for` over [] would raise)
        if isinstance(n, ast.For) and not (isinstance(n.iter, (ast.List, ast.Tuple)) and not n.iter.elts):
            add(n.iter, "ZeroIterLoop", "[]")

        # ---- v2: exception broadening
        if isinstance(n, ast.ExceptHandler) and isinstance(n.type, (ast.Name, ast.Attribute)):
            name = n.type.id if isinstance(n.type, ast.Name) else n.type.attr
            if name not in BROAD_EXC:
                add(n.type, "ExcBroaden", "Exception")

        # ---- v2: unary negation removal (numeric literals are left to Int+1)
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub) and not (
                isinstance(n.operand, ast.Constant) and isinstance(n.operand.value, (int, float, complex))):
            add(n, "UnaryNeg", _p(n.operand))

        # ---- v2: PyTation Python-specific operators
        if isinstance(n, ast.BoolOp) and len(n.values) >= 2:
            for i in range(len(n.values)):
                rest = n.values[:i] + n.values[i + 1:]
                expr = rest[0] if len(rest) == 1 else ast.BoolOp(op=n.op, values=rest)
                add(n, f"RemExpCond[{i}]", _p(expr))

        if isinstance(n, ast.Call):
            starred = any(isinstance(a, ast.Starred) for a in n.args)
            if not _is_print_or_logging(n):
                for i, kw in enumerate(n.keywords):
                    if kw.arg is None:  # **kwargs
                        continue
                    kws = n.keywords[:i] + n.keywords[i + 1:]
                    add(n, f"RemFuncArg[{kw.arg}]", _p(ast.Call(func=n.func, args=n.args, keywords=kws)))
                if len(n.args) >= 2 and not isinstance(n.args[-1], ast.Starred):
                    add(n, "RemFuncArg[-1]", _p(ast.Call(func=n.func, args=n.args[:-1], keywords=n.keywords)))
            if isinstance(n.func, ast.Name) and n.func.id in CONV_FUNCS and len(n.args) == 1 \
                    and not n.keywords and not starred:
                add(n, "RemConvFunc", _p(n.args[0]))
            if isinstance(n.func, ast.Attribute) and not isinstance(parent, ast.Expr) \
                    and _root_name(n.func.value) not in modules:  # json.dumps(x), os.path.join(...)
                add(n, "RemMetCall", _p(n.func.value))

        if isinstance(n, (ast.List, ast.Tuple, ast.Set)) and isinstance(getattr(n, "ctx", ast.Load()), ast.Load) \
                and len(n.elts) >= 2:
            for i in _spread(len(n.elts), MAX_ELT_MUTANTS):
                elts = n.elts[:i] + n.elts[i + 1:]
                add(n, f"RemElCont[{i}]", _p(type(n)(elts=elts, ctx=ast.Load()) if not isinstance(n, ast.Set)
                                             else ast.Set(elts=elts)))
        if isinstance(n, ast.Dict) and len(n.keys) >= 2:
            for i in _spread(len(n.keys), MAX_ELT_MUTANTS):
                add(n, f"RemElCont[{i}]",
                    _p(ast.Dict(keys=n.keys[:i] + n.keys[i + 1:], values=n.values[:i] + n.values[i + 1:])))

        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load) \
                and not (isinstance(parent, ast.Call) and parent.func is n) \
                and _root_name(n) not in modules:
            add(n, "RemAttrAcc", _p(n.value))
    return sites


def _offsets(text: str) -> list[int]:
    starts = [0]
    for line in text.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def _char_offset(text_bytes_lines: list[bytes], line_starts: list[int], text: str, lineno: int, col: int) -> int:
    # ast col_offset is in UTF-8 bytes; convert to a character offset.
    line_bytes = text_bytes_lines[lineno - 1]
    return line_starts[lineno - 1] + len(line_bytes[:col].decode("utf-8", errors="ignore"))


def generate_mutants(source: str, rel_path: str) -> list[Mutant]:
    """All first-order mutants of ``source``, in a stable order, that still compile."""
    tree = ast.parse(source)
    line_starts = _offsets(source)
    byte_lines = [ln.encode("utf-8") for ln in source.splitlines(keepends=True)]
    out: list[Mutant] = []
    seen: set[tuple[int, int, str]] = set()
    sites = sorted(_sites(tree), key=lambda s: (s.node.lineno, s.node.col_offset, s.op))
    for s in sites:
        start = _char_offset(byte_lines, line_starts, source, s.node.lineno, s.node.col_offset)
        end = _char_offset(byte_lines, line_starts, source, s.node.end_lineno, s.node.end_col_offset)
        key = (start, end, s.replacement)
        if key in seen:
            continue
        seen.add(key)
        m = Mutant(id="", file=rel_path, line=s.node.lineno, op=s.op, start=start, end=end,
                   replacement=s.replacement, family=family_of(s.op))
        mutated = m.apply(source)
        if mutated == source:
            continue
        try:
            compile(mutated, rel_path, "exec")
        except SyntaxError:
            continue
        out.append(m)
    for i, m in enumerate(out):
        m.id = f"m{i:04d}"
    return out
