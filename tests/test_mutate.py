from testgym.mutate import generate_mutants

SRC = '''"""Docstring with 1 + 1 should not be mutated."""
from typing import Optional

__all__ = ["f"]


def f(a: int, b: int = 2) -> Optional[int]:
    """Neither should this one: x < y."""
    # comment stays put
    if a < b and not a == 0:
        return a + b  # trailing comment
    return None
'''


def test_mutants_are_local_and_compile():
    ms = generate_mutants(SRC, "pkg/m.py")
    ops = {m.op for m in ms}
    assert {"Lt->LtE", "And->Or", "RemoveNot", "Add->Sub", "ReturnNone"} <= ops
    for m in ms:
        out = m.apply(SRC)
        compile(out, "x", "exec")
        assert "# comment stays put" in out and "# trailing comment" in out
        assert out.count("\n") == SRC.count("\n")  # no line shifts
        assert out.startswith('"""Docstring with 1 + 1')  # docstring untouched


def test_annotations_defaults_and_all_handling():
    ms = generate_mutants(SRC, "pkg/m.py")
    # the default `b: int = 2` is behaviour and should be mutated; annotations are not
    assert any(m.op == "Int+1" and m.line == 7 for m in ms)
    assert all(m.line != 4 for m in ms)  # __all__ line


def test_ids_are_stable():
    a = [(m.id, m.op, m.start) for m in generate_mutants(SRC, "pkg/m.py")]
    b = [(m.id, m.op, m.start) for m in generate_mutants(SRC, "pkg/m.py")]
    assert a == b and a[0][0] == "m0000"


def test_unicode_offsets():
    src = 'def g(s):\n    return "é" + s if len(s) > 1 else s\n'
    for m in generate_mutants(src, "u.py"):
        compile(m.apply(src), "u", "exec")
