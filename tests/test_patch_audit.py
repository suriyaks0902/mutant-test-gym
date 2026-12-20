"""scripts/patch_audit.py: classifying patch targets and removing the tests that patch."""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("patch_audit", ROOT / "scripts" / "patch_audit.py")
pa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pa)

MODULE = '''
import time
from helpers import fetch
CACHE = {}

def parse(x):
    return fetch(x)

class Thing:
    pass
'''

TESTS = '''import pytest
import pkg.mod as m


@pytest.fixture
def no_fetch(monkeypatch):
    monkeypatch.setattr(m, "fetch", lambda x: 1)


def test_stub_own(monkeypatch):
    monkeypatch.setattr(m, "parse", lambda x: 2)
    assert m.parse(0) == 2


def test_spy(monkeypatch):
    original = m.parse
    calls = []

    def spy(x):
        calls.append(x)
        return original(x)
    monkeypatch.setattr(m, "parse", spy)
    assert calls == []


def test_dep(no_fetch):
    assert m.parse(3) == 1


def test_clean():
    assert m.CACHE == {}


@pytest.mark.parametrize("conv", [int, float])
def test_builtin(monkeypatch, conv):
    monkeypatch.setattr(m, conv.__name__, conv, raising=False)
    assert True


class TestGroup:
    def test_time(self, monkeypatch):
        monkeypatch.setattr("pkg.mod.time", object())
'''


def _classes():
    names = pa.module_names(MODULE)
    tree = ast.parse(TESTS)
    parents = pa._parents(tree)
    out = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and pa._name(n.func).endswith("setattr"):
            bind = pa._scope_bindings(tree, n, parents)
            attr, repl, kws = pa.patch_parts(n, "pkg.mod", {"m", "pkg.mod"}, bind)
            out[(n.lineno, attr)] = pa.classify(n, attr, repl, kws, names, {"m", "pkg.mod"}, bind)
    return out


def test_module_names():
    assert pa.module_names(MODULE) == {"time": "import", "fetch": "import", "CACHE": "var", "parse": "def",
                                       "Thing": "class"}


def test_classify_each_kind():
    by_attr = {}
    for (line, attr), cls in _classes().items():
        by_attr.setdefault(attr, []).append(cls)
    assert by_attr["fetch"] == [("a", "imported name")]
    assert sorted(c for c, _ in by_attr["parse"]) == ["b", "c"]  # stub, and the spy that calls the original
    assert by_attr["int"] == [("a", "builtin")]                 # conv.__name__ from parametrize
    assert by_attr["time"] == [("a", "imported name")]          # dotted-string form


def test_deselect_removes_only_patching_tests():
    tree = ast.parse(TESTS)
    sites = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call) and pa._name(n.func).endswith("setattr")]
    new, removed = pa.deselect({"tests/test_x.py": TESTS}, [("tests/test_x.py", ln) for ln in sites])
    text = new["tests/test_x.py"]
    ast.parse(text)  # still valid Python (the emptied class gets a `pass`)
    names = {n.name for n in ast.walk(ast.parse(text)) if isinstance(n, ast.FunctionDef)}
    assert names == {"no_fetch", "test_clean"}  # test_dep goes too: it uses the patching fixture
    assert len(removed) == 5 and "tests/test_x.py::TestGroup::test_time" in removed


def test_deselect_module_level_patch_drops_the_file():
    src = "import pkg.mod as m\nm.CACHE = None\n\ndef test_a():\n    assert True\n"
    new, removed = pa.deselect({"tests/test_y.py": src, "tests/test_z.py": "def test_b():\n    pass\n"},
                               [("tests/test_y.py", 2)])
    assert new == {"tests/test_y.py": None} and removed == ["tests/test_y.py (whole file)"]
