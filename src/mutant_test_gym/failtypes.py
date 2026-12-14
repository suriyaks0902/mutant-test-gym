"""pytest plugin used only by real-bug mining (realbugs.py), never by the grader.

Prints one line per failing test or failing collection:
    MTG-FAIL {"nodeid": ..., "when": "call"|"setup"|"teardown"|"collect", "type": ExcName,
              "msg": first line of the message, "in_raises": bool}
in_raises: the exception escaped a `pytest.raises(...)` block (a wrong exception type).
A missing exception shows up as type "Failed" with "DID NOT RAISE" in msg.

To know in_raises, pytest.raises is wrapped at configure time (before any test module is
imported, so `from pytest import raises` gets the wrapper too). The wrapper only tags the
escaping exception; what raises() accepts and returns is unchanged.

Load with: -p mutant_test_gym.failtypes
"""
from __future__ import annotations

import json
import re

import pytest

MARK = "MTG-FAIL "
_TAG = "_mtg_in_raises"
_rows: list[dict] = []


def _tag(e: BaseException) -> None:
    try:
        setattr(e, _TAG, True)
    except Exception:
        pass


class _Ctx:
    def __init__(self, cm):
        self._cm = cm

    def __enter__(self):
        return self._cm.__enter__()

    def __exit__(self, t, v, tb):
        handled = self._cm.__exit__(t, v, tb)  # raises Failed("DID NOT RAISE") itself when nothing was raised
        if not handled and v is not None:
            _tag(v)
        return handled


def _wrap(orig):
    def raises(*args, **kwargs):
        if len(args) > 1 or "func" in kwargs:  # raises(Exc, func, *args): the call form
            try:
                return orig(*args, **kwargs)
            except BaseException as e:
                _tag(e)
                raise
        return _Ctx(orig(*args, **kwargs))
    raises.__doc__ = orig.__doc__
    raises.__wrapped__ = orig
    return raises


def pytest_configure(config):
    if not hasattr(pytest.raises, "__wrapped__"):
        pytest.raises = _wrap(pytest.raises)


def _first_line(e: BaseException) -> str:
    s = str(e)
    return s.splitlines()[0][:200] if s else ""


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if rep.failed and call.excinfo is not None:
        e = call.excinfo.value
        _rows.append({"nodeid": item.nodeid, "when": call.when, "type": type(e).__name__,
                      "msg": _first_line(e), "in_raises": bool(getattr(e, _TAG, False))})


def pytest_collectreport(report):
    if report.failed:
        text = str(report.longrepr)
        lines = [ln[1:].strip() for ln in text.splitlines() if ln.startswith("E ")]
        last = lines[-1] if lines else text.strip().splitlines()[-1] if text.strip() else ""
        m = re.match(r"([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Warning)?)\s*:\s*(.*)", last)
        typ, msg = (m.group(1).rsplit(".", 1)[-1], m.group(2)) if m else ("CollectError", last)
        _rows.append({"nodeid": report.nodeid, "when": "collect", "type": typ, "msg": msg[:200], "in_raises": False})


def pytest_terminal_summary(terminalreporter):
    for r in _rows:
        terminalreporter.write_line(MARK + json.dumps(r))


def parse_failures(out: str) -> list[dict]:
    return [json.loads(ln[ln.index(MARK) + len(MARK):]) for ln in out.splitlines() if MARK in ln]
