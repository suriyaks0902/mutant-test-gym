from mutant_test_gym.mutate import generate_mutants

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


# ---------------------------------------------------------------- v2 operators
def _only(src: str, op: str):
    """Mutants of ``src`` whose op starts with ``op``; each one must compile."""
    ms = [m for m in generate_mutants(src, "v2.py") if m.op.split("[")[0] == op]
    for m in ms:
        compile(m.apply(src), "v2", "exec")
    return ms


def _texts(src: str, op: str) -> set[str]:
    return {m.apply(src) for m in _only(src, op)}


def test_stmt_delete():
    src = "def f(x, ys):\n    ys.append(x)\n    y = x\n    y += 1\n    raise ValueError(y)\n"
    out = _texts(src, "StmtDelete")
    assert "def f(x, ys):\n    pass\n    y = x\n    y += 1\n    raise ValueError(y)\n" in out
    assert "def f(x, ys):\n    ys.append(x)\n    pass\n    y += 1\n    raise ValueError(y)\n" in out
    assert "def f(x, ys):\n    ys.append(x)\n    y = x\n    pass\n    raise ValueError(y)\n" in out
    assert "def f(x, ys):\n    ys.append(x)\n    y = x\n    y += 1\n    pass\n" in out
    assert len(out) == 4
    assert all(m.family == "statement" for m in _only(src, "StmtDelete"))


def test_stmt_delete_skips_return_import_and_multiline():
    src = "import os\n\n\ndef f(x):\n    y = [\n        x,\n    ]\n    return y\n"
    assert _only(src, "StmtDelete") == []


def test_cond_true_false_on_if_and_elif():
    src = "def f(x):\n    if x > 1:\n        return 1\n    elif x:\n        return 2\n    return 3\n"
    out = _texts(src, "CondTrue") | _texts(src, "CondFalse")
    assert "def f(x):\n    if True:\n        return 1\n    elif x:\n        return 2\n    return 3\n" in out
    assert "def f(x):\n    if False:\n        return 1\n    elif x:\n        return 2\n    return 3\n" in out
    assert "def f(x):\n    if x > 1:\n        return 1\n    elif True:\n        return 2\n    return 3\n" in out
    assert "def f(x):\n    if x > 1:\n        return 1\n    elif False:\n        return 2\n    return 3\n" in out
    assert {m.family for m in _only(src, "CondTrue") + _only(src, "CondFalse")} == {"condition"}


def test_while_never_gets_cond_true():
    src = "def f(n):\n    while n > 0:\n        n -= 1\n    while True:\n        break\n    if True:\n        pass\n"
    assert _only(src, "CondTrue") == []  # `while` never, constant `if` test skipped too
    out = _texts(src, "CondFalse")
    assert out == {"def f(n):\n    while False:\n        n -= 1\n    while True:\n        break\n    if True:\n        pass\n"}


def test_zero_iter_loop():
    src = "def f(xs):\n    t = 0\n    for x in xs:\n        t = t + x\n    return t\n"
    assert _texts(src, "ZeroIterLoop") == {"def f(xs):\n    t = 0\n    for x in []:\n        t = t + x\n    return t\n"}
    assert _only(src, "ZeroIterLoop")[0].family == "loop"


def test_exc_broaden():
    src = ("def f(x):\n    try:\n        return int(x)\n    except ValueError:\n        return 0\n"
           "    except Exception:\n        return 1\n    except (KeyError, TypeError):\n        return 2\n")
    out = _texts(src, "ExcBroaden")
    assert out == {src.replace("except ValueError:", "except Exception:")}
    assert _only(src, "ExcBroaden")[0].family == "exception"


def test_unary_neg():
    src = "def f(x):\n    return -x + -1\n"
    assert _texts(src, "UnaryNeg") == {"def f(x):\n    return (x) + -1\n"}
    assert _only(src, "UnaryNeg")[0].family == "operator"


def test_rem_exp_cond():
    src = "def f(a, b, c):\n    return a and b or c\n"
    out = _texts(src, "RemExpCond")
    # outer `or` has operands (a and b), c; inner `and` has a, b
    assert out == {"def f(a, b, c):\n    return (c)\n",
                   "def f(a, b, c):\n    return (a and b)\n",
                   "def f(a, b, c):\n    return (b) or c\n",
                   "def f(a, b, c):\n    return (a) or c\n"}
    assert {m.family for m in _only(src, "RemExpCond")} == {"python_api"}


def test_rem_func_arg():
    src = "def f(g, a, b):\n    return g(a, b, key=1)\n"
    out = _texts(src, "RemFuncArg")
    assert out == {"def f(g, a, b):\n    return (g(a, b))\n", "def f(g, a, b):\n    return (g(a, key=1))\n"}


def test_rem_func_arg_skips_print_logging_and_single_positional():
    src = ("import logging\nlogger = logging.getLogger(__name__)\n\n\ndef f(g, a, b):\n"
           "    print(a, b, sep='')\n    logger.info('%s %s', a, b)\n    self_log = logging.warning('x', a)\n"
           "    return g(a)\n")
    assert _only(src, "RemFuncArg") == []


def test_rem_conv_func():
    src = "def f(x):\n    return int(x) + len(x) + str(x, 'utf8')\n"
    assert _texts(src, "RemConvFunc") == {"def f(x):\n    return (x) + len(x) + str(x, 'utf8')\n"}


def test_rem_el_cont():
    src = "X = 1\nY = 2\nZ = 3\n\n\ndef f():\n    return [X, Y], {X: 1, Y: 2}, (X,)\n"
    out = _texts(src, "RemElCont")
    assert "X = 1\nY = 2\nZ = 3\n\n\ndef f():\n    return [Y], {X: 1, Y: 2}, (X,)\n".replace("[Y]", "([Y])") in out
    assert "X = 1\nY = 2\nZ = 3\n\n\ndef f():\n    return ([X]), {X: 1, Y: 2}, (X,)\n" in out
    assert "X = 1\nY = 2\nZ = 3\n\n\ndef f():\n    return [X, Y], ({Y: 2}), (X,)\n" in out
    assert "X = 1\nY = 2\nZ = 3\n\n\ndef f():\n    return [X, Y], ({X: 1}), (X,)\n" in out
    # the outer return tuple (3 elements) also loses one element at a time; (X,) has only one
    assert len(out) == 4 + 3


def test_rem_el_cont_at_most_five_and_skips_store_tuples():
    src = "def f(a, b):\n    a, b = b, a\n    return [1, 2, 3, 4, 5, 6, 7, 8, 9]\n"
    ms = _only(src, "RemElCont")
    assert len([m for m in ms if m.line == 3]) == 5
    assert all(m.line != 2 or m.start > src.index("= b") for m in ms)  # never the `a, b` target


def test_rem_attr_acc():
    src = "import os.path\n\n\ndef f(p):\n    return p.size + len(os.path.sep) + p.items()\n"
    out = _texts(src, "RemAttrAcc")
    # not os.path.sep / os.path (module-qualified), not p.items (the func of a call)
    assert out == {"import os.path\n\n\ndef f(p):\n    return (p) + len(os.path.sep) + p.items()\n"}


def test_rem_met_call():
    src = "def f(s):\n    s.strip()\n    return s.lower()\n"
    assert _texts(src, "RemMetCall") == {"def f(s):\n    s.strip()\n    return (s)\n"}


def test_every_mutant_has_a_known_family():
    from mutant_test_gym.mutate import FAMILIES
    src = SRC + "\n\ndef g(xs, n):\n    for x in xs:\n        if x:\n            break\n    while n:\n        n -= 1\n"
    ms = generate_mutants(src, "pkg/m.py")
    assert {m.family for m in ms} <= set(FAMILIES)
    assert {m.family for m in ms} >= {"operator", "statement", "condition", "loop"}


def test_rem_met_call_skips_module_calls():
    src = "import json\nimport os.path\n\n\ndef f(x, name):\n    return json.dumps(x), os.path.join(x, x), name.strip()\n"
    out = _texts(src, "RemMetCall")
    assert out == {src.replace("name.strip()", "(name)")}
