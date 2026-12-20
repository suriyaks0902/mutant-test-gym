"""The December 2026 benchmark run: provider-error handling, malformed tool calls, date-based prices and the
provider translations (OpenAI Chat Completions, Gemini), all without network calls."""
from __future__ import annotations

import json
from datetime import date

import pytest

from mutant_test_gym.agent import models as M
from mutant_test_gym.agent.harness import Budget, Limits, infra_failed_jobs, summarize, summary_line
from mutant_test_gym.agent.models import (InfraError, InfraFailed, Model, ModelConfig, ModelResponse, Usage,
                                          complete_with_retries, load_config)
from mutant_test_gym.records import append, load
from mutant_test_gym.report import infra_failures, leaderboard_md, model_metrics

from test_agent import TASK_ID, ScriptedModel, _episode, _load, data  # noqa: F401  (fixture)


class FlakyModel(ScriptedModel):
    """A ScriptedModel whose provider first fails: `fails` is a list of InfraErrors raised by
    the next calls, before the script continues."""

    def __init__(self, steps, fails, **kw):
        super().__init__(steps, **kw)
        self.fails = list(fails)
        self.attempts = 0

    def complete(self, system, messages, tools, max_tokens):
        self.attempts += 1
        if self.fails:
            raise self.fails.pop(0)
        return super().complete(system, messages, tools, max_tokens)


def _503():
    return InfraError("server", 503, "UNAVAILABLE")


def _no_sleep(_s):
    pass


# ------------------------------------------------------------------ retries
def test_retry_recovers_after_503s_and_records_them():
    m = FlakyModel([[("submit", {})]], [_503(), _503(), InfraError("timeout")])
    errs: list = []
    slept: list = []
    r = complete_with_retries(m, "s", [{"role": "user", "content": "x"}], [], 10, errors=errs, sleep=slept.append)
    assert r.stop_reason == "tool_use" and m.attempts == 4
    assert [e["try"] for e in errs] == [1, 2, 3] and [e["kind"] for e in errs] == ["server", "server", "timeout"]
    assert errs[0]["status"] == 503
    assert len(slept) == 3 and slept[0] < slept[1] < slept[2]  # exponential backoff (jitter stays within 2x)


def test_retry_gives_up_after_five_tries():
    m = FlakyModel([], [_503()] * 10)
    errs: list = []
    with pytest.raises(InfraFailed) as e:
        complete_with_retries(m, "s", [], [], 10, errors=errs, sleep=_no_sleep)
    assert m.attempts == 5 and len(errs) == 5 and len(e.value.errors) == 5


def test_non_infra_errors_are_not_retried():
    class Bad(Model):
        config = ModelConfig(name="b", provider="x", api_model="b", input=0, output=0)
        n = 0

        def complete(self, *a):
            self.n += 1
            raise M.ProviderError("HTTP 400: invalid_request_error")
    b = Bad()
    with pytest.raises(M.ProviderError):
        complete_with_retries(b, "s", [], [], 10, sleep=_no_sleep)
    assert b.n == 1


def test_backoff_is_capped():
    assert M.backoff_seconds(1, rng=lambda: 1.0) == M.BACKOFF_BASE_S
    assert M.backoff_seconds(20, rng=lambda: 1.0) == M.BACKOFF_CAP_S


def test_episode_infra_errors_do_not_count_as_turns(data, tmp_path):
    task, hidden = _load(data)
    steps = [[("write_test_file", {"path": p, "content": t}) for p, t in hidden.removed_tests.items()],
             [("submit", {})]]
    rec = _episode(data, tmp_path, FlakyModel(steps, [_503(), _503()]), sleep=_no_sleep)
    assert rec.ended_by == "submit" and rec.turns == 2
    assert len(rec.infra_errors) == 2 and all(e["turn"] == 1 for e in rec.infra_errors)
    assert rec.grade["reward"] > 0.5
    assert "2 infra errors retried" in summary_line(rec)


def test_episode_infra_failed_is_not_graded_and_not_scored(data, tmp_path):
    task, hidden = _load(data)
    steps = [[("write_test_file", {"path": p, "content": t}) for p, t in hidden.removed_tests.items()]]
    rec = _episode(data, tmp_path, ScriptedModel([*steps, [("submit", {})]]), name="ok")
    flaky = FlakyModel(steps, [])
    # first call works, then the provider is down for good
    orig = flaky.complete
    state = {"n": 0}

    def complete(*a):
        state["n"] += 1
        if state["n"] > 1:
            raise _503()
        return orig(*a)
    flaky.complete = complete
    failed = _episode(data, tmp_path, flaky, sleep=_no_sleep, name="bad")
    assert failed.ended_by == "infra_failed" and failed.infra_failed
    assert failed.turns == 1 and len(failed.infra_errors) == 5
    assert failed.grade["reward"] is None and failed.grade["fail_reason"] == "infra_failed"
    assert "INFRA FAILED" in summary_line(failed)

    run_dir = tmp_path / "run"
    append(run_dir / "episodes.jsonl", failed)
    [back] = load([run_dir / "episodes.jsonl"])
    assert back.infra_failed and infra_failed_jobs([back]) == [(TASK_ID, 0)]
    assert "infra_failed" in summarize(run_dir)

    # a later re-run that succeeds resolves it
    rec.run_id = failed.run_id
    assert infra_failed_jobs([back, rec]) == []
    inf = infra_failures([back, rec])
    assert inf["fake"]["infra_failed"] == 1 and inf["fake"]["recovered_by_rerun"] == 1
    assert inf["fake"]["still_to_rerun"] == 0 and inf["fake"]["infra_errors_retried"] == 5
    assert infra_failures([back])["fake"]["still_to_rerun"] == 1


def test_report_leaves_infra_failed_out_of_scores(data, tmp_path):
    from mutant_test_gym.report import build_results
    task, hidden = _load(data)
    good = _episode(data, tmp_path, ScriptedModel(
        [[("write_test_file", {"path": p, "content": t}) for p, t in hidden.removed_tests.items()], [("submit", {})]]),
        name="g")
    bad = _episode(data, tmp_path, FlakyModel([], [_503()] * 5), sleep=_no_sleep, name="b")
    bad.run = 1
    runs = tmp_path / "eps.jsonl"
    append(runs, good)
    append(runs, bad)
    res = build_results(data, [runs], None, None, [], None, 0.8, [])
    m = res["models"]["fake"][good.split]
    assert m["n_attempts"] == 1 and m["score_mean"] == pytest.approx(good.grade["reward"])
    assert res["infra_failures"]["fake"]["infra_failed"] == 1
    md = leaderboard_md(res)
    assert "## Infrastructure failures" in md and "| fake | 2 | 5 |" in md


# ------------------------------------------------------------------ malformed tool calls
class RawModel(ScriptedModel):
    """Returns prepared ModelResponses (raw content blocks), then submits."""

    def __init__(self, responses):
        super().__init__([])
        self.responses = list(responses)

    def complete(self, system, messages, tools, max_tokens):
        self.calls += 1
        self.requests.append(json.loads(json.dumps(messages)))
        if self.responses:
            return self.responses.pop(0)
        return ModelResponse([{"type": "tool_use", "id": "s", "name": "submit", "input": {}}], "tool_use",
                             Usage(10, 1))


def test_malformed_tool_calls_are_invalid_turns_not_crashes(data, tmp_path):
    bad_json = M.from_chat_response({"choices": [{"finish_reason": "tool_calls", "message": {
        "content": None, "tool_calls": [{"id": "c1", "type": "function",
                                         "function": {"name": "write_test_file", "arguments": '{"path": "tests/x.py",'}}]}}]})
    unknown = ModelResponse([{"type": "tool_use", "id": "c2", "name": "rm_rf", "input": {}}], "tool_use", Usage(10, 1))
    as_text = M.from_chat_response({"choices": [{"finish_reason": "stop", "message": {
        "content": '<tool_call>{"name": "submit"}</tool_call>'}}]})
    rec = _episode(data, tmp_path, RawModel([bad_json, unknown, as_text]))
    assert rec.ended_by == "submit" and rec.turns == 4
    assert rec.invalid_tool_calls == 3 and rec.invalid_turns == 3
    inv = [x for x in rec.tool_log if x.get("invalid") or x["name"] == "(invalid tool call)"]
    assert len(inv) == 3 and all(x["is_error"] for x in inv)
    assert inv[0]["raw_arguments"] == '{"path": "tests/x.py",'
    assert "malformed tool call" in rec.tool_log[0]["output"] and "unknown tool 'rm_rf'" in rec.tool_log[1]["output"]
    assert not (tmp_path / "ep" / "tests" / "x.py").exists()  # nothing ran


# ------------------------------------------------------------------ prices by date
def test_price_changes_pick_the_price_by_the_call_date():
    cfg = ModelConfig(name="g", provider="google", api_model="g", input=0.75, output=3.75, cache_read=0.075,
                      price_changes=[{"from": date(2027, 1, 1), "input": 1.5, "output": 7.5, "cache_read": 0.15}])
    u = Usage(1_000_000, 1_000_000, 1_000_000, 0)
    assert cfg.cost(u, date(2026, 12, 31)) == pytest.approx(0.75 + 3.75 + 0.075)
    assert cfg.cost(u, date(2027, 1, 1)) == pytest.approx(1.5 + 7.5 + 0.15)
    assert cfg.prices_on(date(2027, 6, 1)).input == 1.5 and cfg.input == 0.75


def test_models_config_benchmark_v2_entries():
    cfgs = load_config()
    assert "gemini-4-argon" not in cfgs
    neon = cfgs["gemini-4-neon"]
    assert (neon.input, neon.output, neon.cache_read) == (3.0, 15.0, 0.15)
    flash = cfgs["gemini-3.8-flash"]
    assert flash.prices_on(date(2026, 12, 19)).input == 0.75 and flash.prices_on(date(2027, 1, 1)).output == 7.5
    for name, prof, ctx in (("nemotron-3.5-lightning", "benchmark", 65536), ("qwen2.5-coder-1.5b", "small", 32768)):
        c = cfgs[name]
        assert c.provider == "openai_compatible" and c.api_key_env == "MODAL_VLLM_KEY" and c.base_url.endswith("/v1")
        assert len(c.hf_revision) == 40 and c.default_profile == prof and c.max_context_tokens == ctx
        assert not c.send_max_tokens and c.gpu_usd_per_hour > 0


# ------------------------------------------------------------------ translations
def test_chat_translation_round_trip():
    msgs = [{"role": "user", "content": "task"},
            {"role": "assistant", "content": [{"type": "reasoning", "text": "hmm"}, {"type": "text", "text": "ok"},
                                              {"type": "tool_use", "id": "a", "name": "read_file", "input": {"path": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "src"},
                                         {"type": "text", "text": "warning"}]}]
    out = M.to_chat_messages("sys", msgs)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool", "user"]
    assert out[2]["tool_calls"][0]["function"] == {"name": "read_file", "arguments": '{"path": "x"}'}
    assert out[2]["content"] == "ok"  # reasoning is never sent back
    assert out[3] == {"role": "tool", "tool_call_id": "a", "content": "src"}
    r = M.from_chat_response({"id": "r1", "choices": [{"finish_reason": "tool_calls", "message": {
        "content": "", "reasoning_content": "think", "tool_calls": [
            {"id": "c", "function": {"name": "run_tests", "arguments": "{}"}}]}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 60}}})
    assert r.stop_reason == "tool_use" and r.content[-1]["name"] == "run_tests" and "invalid" not in r.content[-1]
    assert (r.usage.input_tokens, r.usage.cache_read_tokens, r.usage.output_tokens) == (40, 60, 7)
    assert M.from_chat_response({"choices": [{"finish_reason": "length", "message": {"content": "x"}}]}).stop_reason \
        == "max_tokens"
    as_json = M.from_chat_response({"choices": [{"finish_reason": "stop", "message": {
        "content": '```json\n{\n  "name": "read_file",\n  "arguments": {\n    "path": "x"\n  }\n}\n```'}}]})
    assert as_json.content[-1]["type"] == "invalid_tool_call"
    plain = M.from_chat_response({"choices": [{"finish_reason": "stop", "message": {"content": "All done."}}]})
    assert not any(b["type"] == "invalid_tool_call" for b in plain.content)


def test_gemini_translation_keeps_raw_parts_and_ids():
    raw = [{"text": "plan", "thought": True, "thoughtSignature": "sig"},
           {"functionCall": {"id": "g1", "name": "read_file", "args": {"path": "x"}}, "thoughtSignature": "sig2"}]
    r = M.from_gemini_response({"candidates": [{"content": {"parts": raw}, "finishReason": "STOP"}],
                                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 5,
                                                  "thoughtsTokenCount": 20, "cachedContentTokenCount": 10}})
    assert r.stop_reason == "tool_use"
    tu = [b for b in r.content if b["type"] == "tool_use"][0]
    assert tu["id"] == "g1" and tu["input"] == {"path": "x"}
    assert not any(b["type"] == "text" for b in r.content)  # thoughts are not text
    assert (r.usage.input_tokens, r.usage.cache_read_tokens, r.usage.output_tokens) == (40, 10, 25)
    msgs = [{"role": "user", "content": "task"}, {"role": "assistant", "content": r.content},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "g1", "content": "src"}]}]
    c = M.to_gemini_contents(msgs)
    assert c[1] == {"role": "model", "parts": raw}  # signatures sent back verbatim
    assert c[2]["parts"][0]["functionResponse"] == {"name": "read_file", "response": {"result": "src"}, "id": "g1"}
    mal = M.from_gemini_response({"candidates": [{"finishReason": "MALFORMED_FUNCTION_CALL", "content": {}}]})
    assert any(b["type"] == "invalid_tool_call" for b in mal.content) and mal.stop_reason == "end_turn"


def test_post_json_maps_http_errors(monkeypatch):
    import io
    import urllib.error

    def raiser(code, body):
        def f(req, timeout):
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(body.encode()))
        return f
    monkeypatch.setattr(M.urllib.request, "urlopen", raiser(503, '{"error": {"status": "UNAVAILABLE"}}'))
    with pytest.raises(InfraError) as e:
        M.post_json("http://h", {}, {}, "k")
    assert e.value.status == 503 and e.value.kind == "server"
    monkeypatch.setattr(M.urllib.request, "urlopen", raiser(429, "{}"))
    with pytest.raises(InfraError) as e:
        M.post_json("http://h", {}, {}, "k")
    assert e.value.kind == "rate_limit"
    secret = "sk-proj-SECRETSECRET1234"
    monkeypatch.setattr(M.urllib.request, "urlopen", raiser(401, json.dumps(
        {"error": {"type": "invalid_request_error", "message": f"Incorrect API key provided: {secret}"}})))
    with pytest.raises(M.ProviderError) as e:
        M.post_json("http://h", {}, {}, secret)
    assert "401" in str(e.value) and secret not in str(e.value) and "SECRET" not in str(e.value)

    def timeout(req, timeout):
        raise TimeoutError()
    monkeypatch.setattr(M.urllib.request, "urlopen", timeout)
    with pytest.raises(InfraError) as e:
        M.post_json("http://h", {}, {}, "k")
    assert e.value.kind == "timeout"


def test_responses_translation_round_trip():
    items = [{"type": "reasoning", "id": "rs_1", "encrypted_content": "enc", "summary": []},
             {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read_file", "arguments": '{"path": "x"}'},
             {"type": "function_call", "id": "fc_2", "call_id": "call_2", "name": "run_tests", "arguments": "{oops"}]
    r = M.from_responses_response({"id": "resp", "status": "completed", "output": items,
                                   "usage": {"input_tokens": 100, "output_tokens": 9,
                                             "input_tokens_details": {"cached_tokens": 30}}})
    assert r.stop_reason == "tool_use"
    tus = [b for b in r.content if b["type"] == "tool_use"]
    assert tus[0]["id"] == "call_1" and tus[0]["input"] == {"path": "x"} and "invalid" in tus[1]
    assert (r.usage.input_tokens, r.usage.cache_read_tokens, r.usage.output_tokens) == (70, 30, 9)
    msgs = [{"role": "user", "content": "task"}, {"role": "assistant", "content": r.content},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "src"},
                                         {"type": "text", "text": "note"}]}]
    inp = M.to_responses_input(msgs)
    assert inp[0] == {"role": "user", "content": "task"} and inp[1:4] == items  # raw items back verbatim
    assert inp[4] == {"type": "function_call_output", "call_id": "call_1", "output": "src"}
    assert inp[5] == {"role": "user", "content": "note"}
    cut = M.from_responses_response({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                                     "output": []})
    assert cut.stop_reason == "max_tokens"


def test_benchmark_v2_lineup_and_candidates():
    import yaml
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    lineup = yaml.safe_load((root / "configs" / "benchmark_v2_runs.yaml").read_text())["runs"]
    cfgs = load_config()
    assert "gemini-4-neon" not in {r["model"] for r in lineup} and "gemini-4-neon" in cfgs  # kept, not in the December 2026 benchmark run
    assert all(r["model"] in cfgs and r["attempts"] >= 1 for r in lineup)
    for name in ("qwen3-1.7b", "qwen3-4b-instruct-2507", "qwen3.5-2b", "qwen3.5-4b", "nemotron-3.5-bolt-e4b"):
        c = cfgs[name]
        assert c.provider == "openai_compatible" and c.default_profile == "small" and c.max_context_tokens == 32768
        assert len(c.hf_revision) == 40 and c.base_url.startswith("https://") and c.gpu == "L40S"


def test_small_profile_caps_output_at_8192_and_benchmark_does_not():
    from mutant_test_gym.agent.harness import load_limits
    assert load_limits("small").max_output_tokens == 8192
    assert load_limits("benchmark").max_output_tokens is None
    assert load_limits("small", max_output_tokens=4000).max_output_tokens == 4000  # CLI override wins


def test_small_profile_cap_reaches_every_provider(data, tmp_path):
    seen = []

    class Recorder(ScriptedModel):
        def complete(self, system, messages, tools, max_tokens):
            seen.append(max_tokens)
            return super().complete(system, messages, tools, max_tokens)
    m = Recorder([[("submit", {})]])
    m.config.max_output_tokens = 128000
    from mutant_test_gym.agent.harness import load_limits
    rec = _episode(data, tmp_path, m, limits=load_limits("small"))
    assert seen == [8192] and rec.meta["max_output_tokens"] == 8192
    m2 = Recorder([[("submit", {})]])
    m2.config.max_output_tokens = 128000
    _episode(data, tmp_path, m2, limits=load_limits("benchmark"), name="b")
    assert seen[-1] == 128000


def test_vllm_gets_the_cap_and_falls_back_when_the_context_is_short(monkeypatch):
    cfg = ModelConfig(name="q", provider="openai_compatible", api_model="q", input=0, output=0, base_url="http://h/v1",
                      api_key_env="K", send_max_tokens=False, max_output_tokens=32768)
    monkeypatch.setenv("K", "secret")
    sent = []
    ok = {"choices": [{"finish_reason": "stop", "message": {"content": "hi"}}], "usage": {}}

    def fake(url, headers, payload, secret, timeout=300):
        sent.append(dict(payload))
        if len(sent) == 2:
            raise M.ProviderError("HTTP 400: BadRequestError This model's maximum context length is 32768 tokens")
        return ok
    monkeypatch.setattr(M, "post_json", fake)
    m = M.OpenAICompatModel(cfg)
    m.complete("s", [{"role": "user", "content": "x"}], [], 32768)    # no cap: the server decides
    assert "max_completion_tokens" not in sent[0]
    m.complete("s", [{"role": "user", "content": "x"}], [], 8192)     # capped, overflow, retried without
    assert sent[1]["max_completion_tokens"] == 8192 and "max_completion_tokens" not in sent[2]


def test_call_usage_is_recorded_per_call(data, tmp_path):
    rec = _episode(data, tmp_path, ScriptedModel([[("list_files", {})], [("submit", {})]], usage=Usage(100, 10, 50, 5)))
    assert [c["turn"] for c in rec.call_usage] == [1, 2]
    assert rec.call_usage[0]["cache_read"] == 50 and rec.call_usage[0]["out"] == 10
