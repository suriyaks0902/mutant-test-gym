"""Unit tests for the pure filtering/scoring functions in scripts/find_repos.py (no network, no git)."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "find_repos", Path(__file__).resolve().parents[1] / "scripts" / "find_repos.py")
fr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fr)


def _item(**kw):
    base = {"full_name": "a/b", "fork": False, "archived": False, "language": "Python",
            "license": {"spdx_id": "MIT"}, "stargazers_count": 120, "pushed_at": "2026-03-01T00:00:00Z",
            "size": 2000}
    base.update(kw)
    return base


def test_search_query_has_every_filter():
    q = fr.search_query("parsing", "bsd-3-clause")
    for part in ["language:Python", "license:bsd-3-clause", "topic:parsing", "stars:>=50",
                 "pushed:>2025-06-01", "fork:false", "archived:false", "size:<51200"]:
        assert part in q


def test_starter_names_reads_owner_and_repo():
    y = "repos:\n  - url: https://github.com/Suor/funcy\n  - url: https://github.com/x/y.git/\n"
    assert fr.starter_names(y) == {"suor/funcy", "x/y"}


def test_metadata_reject():
    assert fr.metadata_reject(_item(), set()) is None
    assert fr.metadata_reject(_item(full_name="Suor/funcy"), {"suor/funcy"}) == "already in repos.yaml"
    assert fr.metadata_reject(_item(fork=True), set()) == "fork"
    assert fr.metadata_reject(_item(archived=True), set()) == "archived"
    assert fr.metadata_reject(_item(language="Rust"), set()) == "language not Python"
    assert fr.metadata_reject(_item(license={"spdx_id": "GPL-3.0"}), set()) == "license GPL-3.0"
    assert fr.metadata_reject(_item(license=None), set()) == "license None"
    assert fr.metadata_reject(_item(stargazers_count=49), set()) == "stars < 50"
    assert fr.metadata_reject(_item(pushed_at="2025-06-01T10:00:00Z"), set()) == "not pushed after 2025-06-01"
    assert fr.metadata_reject(_item(size=50 * 1024), set()) == "size >= 50 MB"
    for spdx in ["Apache-2.0", "BSD-2-Clause", "BSD-3-Clause"]:
        assert fr.metadata_reject(_item(license={"spdx_id": spdx}), set()) is None


def test_native_files_ignore_tests():
    paths = ["pkg/a.py", "tests/helper.c", "pkg/tests/x.rs", "pkg/_speedups.c", "src/lib.rs", "pkg/fast.pyx"]
    assert fr.native_files(paths) == ["pkg/_speedups.c", "src/lib.rs", "pkg/fast.pyx"]
    assert fr.native_files(["pkg/a.py", "pkg/a.h"]) == []


def test_setup_ext_modules():
    assert fr.setup_has_ext_modules("setup(name='x', ext_modules=[Extension('a', ['a.c'])])")
    assert not fr.setup_has_ext_modules("setup(name='x', packages=['x'])")


def test_has_pytest_tests():
    assert fr.has_pytest_tests({"tests/test_a.py": "def test_one():\n    assert 1\n"})
    assert fr.has_pytest_tests({"tests/a_test.py": "class TestA:\n    def test_x(self):\n        pass\n"})
    assert fr.has_pytest_tests({"tests/test_a.py": "async def test_one():\n    pass\n"})
    assert not fr.has_pytest_tests({"tests/conftest.py": "def test_helper():\n    pass\n"})
    assert not fr.has_pytest_tests({"tests/test_a.py": "def helper():\n    pass\n"})
    assert not fr.has_pytest_tests({})


def test_service_reason():
    assert fr.service_reason(["docker-compose.yml"], {}) == "needs services (docker-compose.yml)"
    assert fr.service_reason(["ci/compose.yaml"], {}) is not None
    t = {"tests/test_db.py": "URL = 'postgresql+psycopg://u@localhost/db'\n"}
    assert "postgresql+psycopg://" in fr.service_reason([], t)
    assert fr.service_reason([], {"tests/test_a.py": "x = 'redis://localhost'\n"}) is not None
    assert fr.service_reason([], {"tests/test_a.py": "x = 'https://example.com'\n"}) is None


def test_reject_reason_order():
    tests_ok = {"tests/test_a.py": "def test_a():\n    pass\n"}
    assert fr.reject_reason(["a/x.py"], None, tests_ok) is None
    assert fr.reject_reason(["a/x.c"], None, tests_ok).startswith("native code")
    assert fr.reject_reason(["a/x.py"], "ext_modules=[]", tests_ok) == "setup.py ext_modules"
    assert fr.reject_reason(["a/x.py"], None, {}) == "no pytest-style tests"
    assert fr.reject_reason(["docker-compose.yml"], None, tests_ok).startswith("needs services")


def test_find_pairs():
    paths = ["pkg/__init__.py", "pkg/parse.py", "pkg/util.py", "pkg/core.py", "docs/conf.py",
             "tests/test_parse.py", "tests/util_test.py", "tests/test_conf.py", "setup.py", "tests/test_setup.py"]
    assert fr.find_pairs(paths) == [("pkg/parse.py", "tests/test_parse.py"), ("pkg/util.py", "tests/util_test.py")]


def test_find_pairs_prefers_nearest_test():
    paths = ["a/x.py", "b/x.py", "a/tests/test_x.py", "b/tests/test_x.py"]
    assert fr.find_pairs(paths) == [("a/x.py", "a/tests/test_x.py"), ("b/x.py", "b/tests/test_x.py")]


def test_find_pairs_skips_non_library_dirs():
    paths = [".github/scripts/build.py", "dev/release.py", "tools/gen.py", "pkg/release.py",
             "tests/test_build.py", "tests/test_release.py", "tests/test_gen.py"]
    assert fr.find_pairs(paths) == [("pkg/release.py", "tests/test_release.py")]


def test_test_files_are_not_modules():
    assert fr.find_pairs(["tests/helpers.py", "tests/test_helpers.py"]) == []


def test_best_pair():
    def p(path, lines, muts):
        return {"module_path": path, "module_lines": lines, "candidate_mutants": muts}
    pairs = [p("a.py", 300, 40), p("b.py", 900, 200), p("c.py", 50, 90), p("d.py", 200, 24), p("e.py", 250, 60)]
    assert fr.best_pair(pairs)["module_path"] == "e.py"
    assert fr.best_pair([p("d.py", 200, 24)]) is None
    assert fr.best_pair([]) is None
    # tie on mutants: fewer lines wins
    assert fr.best_pair([p("x.py", 400, 30), p("y.py", 200, 30)])["module_path"] == "y.py"
    # boundaries are inclusive
    assert fr.best_pair([p("z.py", 800, 25)])["module_path"] == "z.py"
    assert fr.best_pair([p("z.py", 100, 25)])["module_path"] == "z.py"


def test_heldout_and_sort():
    assert fr.heldout_eligible("2026-01-01")
    assert not fr.heldout_eligible("2025-12-31")
    assert not fr.heldout_eligible(None) and not fr.heldout_eligible("")
    rows = [{"repo": "old/big", "stars": 900, "notes": ""},
            {"repo": "new/small", "stars": 60, "notes": "heldout_eligible"},
            {"repo": "new/big", "stars": 500, "notes": "heldout_eligible; 3 qualifying pairs"},
            {"repo": "split/big", "stars": 950, "notes": "split_from_older_code (def f in a.py 2020-01-01)"}]
    assert [r["repo"] for r in fr.sort_rows(rows)] == ["new/big", "new/small", "split/big", "old/big"]


def test_rescored_notes_replace_only_scored_items():
    old = "added date from first commit touching the path; heldout_eligible; 4 qualifying pairs"
    assert fr.rescored_notes(old, False, []) == "4 qualifying pairs"
    assert fr.rescored_notes("4 qualifying pairs", True, []) == "heldout_eligible; 4 qualifying pairs"
    assert fr.rescored_notes("split_from_older_code (x); 2 qualifying pairs", False, ["split_from_older_code (y)"]) \
        == "split_from_older_code (y); 2 qualifying pairs"


def test_top_level_names_first_five_in_order():
    src = ("import os\nX = 1\ndef a():\n    def inner(): pass\nclass B:\n    def m(self): pass\n"
           "async def c(): pass\ndef d(): pass\ndef e(): pass\ndef f(): pass\n")
    assert fr.top_level_names(src) == [("def", "a"), ("class", "B"), ("def", "c"), ("def", "d"), ("def", "e")]


def test_pickaxe_strings_avoid_prefix_matches():
    assert fr.pickaxe_strings("def", "parse") == ["def parse("]
    assert fr.pickaxe_strings("class", "Node") == ["class Node(", "class Node:"]


def test_pickaxe_hits_keep_only_older_library_code():
    log = ("@2025-03-01\n\npkg/new.py\n@2025-03-01\n\npkg/same_day.py\n"
           "@2020-01-02\n\npkg/old.py\nother/old2.py\ndocs/old.md\ntests/test_old.py\n")
    assert fr.pickaxe_hits(log, "pkg/new.py", "2025-03-01") == [("2020-01-02", "pkg/old.py"),
                                                                ("2020-01-02", "other/old2.py")]
    assert fr.pickaxe_hits("@2025-03-01\n\npkg/new.py\n", "pkg/new.py", "2025-03-01") == []


def test_count_tests():
    assert fr.count_tests("def test_a():\n    pass\nclass T:\n    async def test_b(self): pass\ndef helper(): pass\n") == 2


def test_network_uses():
    text = "import requests\nfrom httpx import Client\nimport socket\nimport urllib.request\n@responses.activate\n"
    assert fr.network_uses(text) == ["requests", "httpx", "urllib.request", "socket", "responses"]
    assert fr.network_uses("@pytest.mark.vcr\ndef test(): pass\n") == ["vcr"]
    assert fr.network_uses("from urllib.parse import urlparse\nresponses = []\n") == []
    assert fr.network_uses("import requests_toolbelt\n") == []


def test_runtime_deps_pyproject_and_setup():
    pep621 = '[project]\nname = "x"\ndependencies = ["NumPy>=1.20", "attrs", "typing_extensions; python_version<\'3.11\'"]\n'
    assert fr.runtime_deps(pep621, None) == ["attrs", "numpy", "typing-extensions"]
    poetry = '[tool.poetry.dependencies]\npython = "^3.9"\nPandas = "*"\n'
    assert fr.runtime_deps(poetry, None) == ["pandas"]
    setup = "setup(install_requires=['requests>=2', \"lxml\"])"
    assert fr.runtime_deps('[build-system]\nrequires = ["setuptools"]\n', setup) == ["lxml", "requests"]
    assert fr.runtime_deps(None, None) == []
    assert fr.heavy(["attrs", "numpy", "lxml"]) == ["numpy", "lxml"]


def test_module_dotted():
    assert fr.module_dotted("src/pkg/sub/mod.py") == "pkg.sub.mod"
    assert fr.module_dotted("python/src/adeu/markup.py") == "adeu.markup"
    assert fr.module_dotted("pkg/mod.py") == "pkg.mod"


def test_imports_module():
    assert fr.imports_module("from pkg.sub.mod import f\n", "pkg.sub.mod")
    assert fr.imports_module("import pkg.sub.mod as m\n", "pkg.sub.mod")
    assert fr.imports_module("from pkg.sub import other, mod\n", "pkg.sub.mod")
    assert not fr.imports_module("from pkg.sub import model\n", "pkg.sub.mod")
    assert not fr.imports_module("from pkg.sub.module import x\n", "pkg.sub.mod")


def test_conftests_for():
    paths = ["conftest.py", "tests/conftest.py", "tests/unit/test_a.py", "tests/other/conftest.py"]
    assert fr.conftests_for("tests/unit/test_a.py", paths) == ["conftest.py", "tests/conftest.py"]


def test_nearest_file():
    paths = ["pyproject.toml", "python/pyproject.toml", "python/src/adeu/markup.py", "pkg/m.py"]
    assert fr.nearest_file("python/src/adeu/markup.py", paths, "pyproject.toml") == "python/pyproject.toml"
    assert fr.nearest_file("pkg/m.py", paths, "pyproject.toml") == "pyproject.toml"
    assert fr.nearest_file("pkg/m.py", paths, "setup.py") is None


def test_split_cutoff_is_heldout_date():
    # Code split from a 2026 file is still recent: only pre-2026 definitions count.
    assert fr.split_cutoff("2026-11-12") == "2026-01-01"
    log = "@2026-10-14\n\nifixai/trajectory/models.py\n"
    assert fr.pickaxe_hits(log, "ifixai/trace_intake/schema.py", fr.split_cutoff("2026-11-12")) == []
    log = "@2025-12-24\n\nbeets/ui/display.py\n"
    assert fr.pickaxe_hits(log, "beets/util/layout.py", fr.split_cutoff("2026-03-14")) == [("2025-12-24", "beets/ui/display.py")]


# ---------------------------------------------------------------- task set v2 (docs/task_selection.md)

def test_mean_cc_counts_methods_and_closures_not_classes():
    src = (
        "def a(x):\n    if x:\n        return 1\n    return 2\n"          # 2
        "class C:\n    def m(self, y):\n        for i in y:\n            pass\n"  # 2
        "    class D:\n        def n(self):\n            return 0\n"     # 1
        "def outer():\n    def inner(z):\n        return z if z else 0\n    return inner\n"  # outer 1, inner 2
    )
    mean, n = fr.mean_cc(src)
    assert n == 5
    assert mean == (2 + 2 + 1 + 1 + 2) / 5


def test_mean_cc_no_functions():
    assert fr.mean_cc("X = 1\n") == (None, 0)


def test_numbered_matches_harness_format():
    assert fr.numbered("a\nb") == "    1  a\n    2  b"


def test_est_tokens_uses_max_ratio_and_rounds_up():
    src = "x = 1\n" * 10
    assert fr.est_tokens(src) == int(len(fr.numbered(src)) * fr.TOKENS_PER_CHAR + 0.999)
    assert fr.est_tokens(src) >= len(fr.numbered(src)) * fr.TOKENS_PER_CHAR


def test_kind_hint_ignores_package_name():
    assert fr.kind_hint("src/json_repair/core.py") == ""
    assert "pars" in fr.kind_hint("src/pkg/parser.py")
    assert "format" in fr.kind_hint("pkg/formatters/html.py")
    assert "pars" in fr.kind_hint("dateparser.py")  # top-level single file: its own name counts


def test_is_fix_looking_is_realbugs_message_tier():
    assert fr.is_fix_looking("Fix crash on empty input")
    assert fr.is_fix_looking("parser: handle regression in nested lists")
    assert not fr.is_fix_looking("feat: fix-like feature")
    assert not fr.is_fix_looking("refactor: bug cleanup")
    assert not fr.is_fix_looking("Add support for NaN")
    assert not fr.is_fix_looking("prefix handling")  # \bfix\b only


def test_count_fix_commits_skips_add_commit():
    from types import SimpleNamespace as C
    commits = [C(status="M", message="Fix x\n\nbody"), C(status="M", message="fixes #12"),
               C(status="A", message="fix: initial"), C(status="M", message="docs: fix typo"),
               C(status="R", message="Bug in rename"), C(status="M", message="")]
    assert fr.count_fix_commits(commits) == 3


def test_hard_sort_heldout_then_train_fix3_then_stars():
    rows = [
        {"repo": "t1", "stars": "900", "fix_commits": "1", "notes": ""},
        {"repo": "t2", "stars": "100", "fix_commits": "5", "notes": ""},
        {"repo": "h1", "stars": "50", "fix_commits": "0", "notes": "heldout_eligible"},
        {"repo": "t3", "stars": "300", "fix_commits": "3", "notes": ""},
        {"repo": "h2", "stars": "80", "fix_commits": "0", "notes": "heldout_eligible"},
    ]
    assert [r["repo"] for r in fr.hard_sort(rows)] == ["h2", "h1", "t3", "t2", "t1"]


def test_cc_threshold_is_v1_median():
    assert fr.CC_THRESHOLD == 4.4494
