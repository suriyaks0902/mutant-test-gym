"""A small, deterministic AST mutation generator.

Why not mutmut? mutmut 3 rewrites the whole source tree with trampolines so it can
switch mutants on at runtime. That's fast for running a project's own suite, but here
each mutant must be a standalone edit that can be applied to a clean copy outside the
agent's sandbox. So each mutant is stored as (start offset, end offset, replacement)
against the pinned file, which is exact, tiny, and easy to audit.

Only the matched node's source text is replaced (wrapped in parentheses), so comments
and formatting elsewhere in the file are untouched and line numbers don't shift.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass

from .task import Mutant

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


def _sites(tree: ast.AST) -> list[_Site]:
    skip = _annotation_nodes(tree)
    sites: list[_Site] = []
    for n in ast.walk(tree):
        if id(n) in skip or not hasattr(n, "lineno"):
            continue
        if isinstance(n, ast.BinOp) and type(n.op) in BINOP_SWAP:
            new = BINOP_SWAP[type(n.op)]
            m = ast.BinOp(left=n.left, op=new(), right=n.right)
            sites.append(_Site(n, f"{type(n.op).__name__}->{new.__name__}", f"({ast.unparse(m)})"))
        elif isinstance(n, ast.Compare):
            for i, op in enumerate(n.ops):
                if type(op) in CMP_SWAP:
                    new = CMP_SWAP[type(op)]
                    ops = list(n.ops)
                    ops[i] = new()
                    m = ast.Compare(left=n.left, ops=ops, comparators=n.comparators)
                    sites.append(_Site(n, f"{type(op).__name__}->{new.__name__}", f"({ast.unparse(m)})"))
        elif isinstance(n, ast.BoolOp):
            new = BOOL_SWAP[type(n.op)]
            m = ast.BoolOp(op=new(), values=n.values)
            sites.append(_Site(n, f"{type(n.op).__name__}->{new.__name__}", f"({ast.unparse(m)})"))
        elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            sites.append(_Site(n, "RemoveNot", f"({ast.unparse(n.operand)})"))
        elif isinstance(n, ast.Constant) and type(n.value) is bool:
            sites.append(_Site(n, f"{n.value}->{not n.value}", str(not n.value)))
        elif isinstance(n, ast.Constant) and type(n.value) is int:
            sites.append(_Site(n, "Int+1", str(n.value + 1)))
        elif isinstance(n, ast.Return) and n.value is not None and not (
                isinstance(n.value, ast.Constant) and n.value.value is None):
            sites.append(_Site(n, "ReturnNone", "return None"))
        elif isinstance(n, ast.AugAssign) and type(n.op) in (ast.Add, ast.Sub):
            new = ast.Sub if isinstance(n.op, ast.Add) else ast.Add
            m = ast.AugAssign(target=n.target, op=new(), value=n.value)
            sites.append(_Site(n, f"Aug{type(n.op).__name__}->{new.__name__}", ast.unparse(m)))
        elif isinstance(n, ast.Break):
            sites.append(_Site(n, "Break->Continue", "continue"))
        elif isinstance(n, ast.Continue):
            sites.append(_Site(n, "Continue->Break", "break"))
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
                   replacement=s.replacement)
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
