"""Check that each provider key in .env works, with one minimal call per provider.

Prints only OK / FAIL per check, with an error type on failure (HTTP status and the
provider's error type/code field). It never prints, logs or writes a key, not even
partly: provider error *messages* are not printed because some of them echo a masked key.
Keys go in request headers only (never in a URL), so they cannot leak through a URL in a
traceback either.

Usage: .venv/bin/python scripts/check_keys.py [--env .env]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TIMEOUT = 30

ANTHROPIC_MODEL = "claude-haiku-5-5"
OPENAI_MODELS = ["gpt-6-luna", "gpt-6.2-sol"]
OPENAI_CALL_MODEL = "gpt-6-luna"
GOOGLE_MODELS = ["gemini-3.8-flash", "gemini-4-argon"]
GOOGLE_CALL_MODEL = "gemini-3.8-flash"
HF_REPOS = ["Qwen/Qwen2.5-Coder-1.5B-Instruct"]
HF_NEMOTRON_SEARCH = "Nemotron-3.5"  # the exact Nemotron 3.5 Lightning repo id is looked up


def read_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class CallError(Exception):
    """A failed call, carrying only a safe error type (never a message or a key)."""


def _error_type(body: bytes) -> str:
    try:
        err = json.loads(body).get("error")
    except Exception:
        return "non-JSON body"
    if isinstance(err, dict):
        return str(err.get("type") or err.get("code") or err.get("status") or "unknown")
    if isinstance(err, str):  # Hugging Face returns {"error": "<message>"}; keep it short
        return "error"
    return "unknown"


def http(method: str, url: str, headers: dict[str, str], payload: dict | None = None,
         timeout: int = TIMEOUT) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={**headers, "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        raise CallError(f"HTTP {e.code} {_error_type(e.read())}") from None
    except urllib.error.URLError as e:
        raise CallError(f"network {type(e.reason).__name__}") from None
    except TimeoutError:
        raise CallError("timeout") from None
    return json.loads(body) if body else {}


def report(name: str, fn) -> bool:
    try:
        detail = fn()
    except CallError as e:
        print(f"FAIL  {name}: {e}")
        return False
    except Exception as e:  # never print str(e): it could contain request data
        print(f"FAIL  {name}: {type(e).__name__}")
        return False
    print(f"OK    {name}" + (f" ({detail})" if detail else ""))
    return True


def need(env: dict[str, str], key: str) -> str:
    if not env.get(key):
        raise CallError(f"{key} missing from .env")
    return env[key]


def check_anthropic(env):
    key = need(env, "ANTHROPIC_API_KEY")
    r = http("POST", "https://api.anthropic.com/v1/messages",
             {"x-api-key": key, "anthropic-version": "2023-06-01"},
             {"model": ANTHROPIC_MODEL, "max_tokens": 5,
              "messages": [{"role": "user", "content": "Say OK"}]})
    return f"{r.get('model')}, {r.get('usage', {}).get('output_tokens')} output tokens"


def check_openai_models(env):
    key = need(env, "OPENAI_API_KEY")
    ids = {m["id"] for m in http("GET", "https://api.openai.com/v1/models",
                                 {"authorization": f"Bearer {key}"})["data"]}
    missing = [m for m in OPENAI_MODELS if m not in ids]
    if missing:
        raise CallError(f"not listed: {', '.join(missing)}")
    return "listed: " + ", ".join(OPENAI_MODELS)


def check_openai_call(env):
    # Chat Completions, not Responses: the Responses API rejects max_output_tokens below 16
    # (integer_below_min_value), and the check must stay at 5 tokens or fewer.
    key = need(env, "OPENAI_API_KEY")
    r = http("POST", "https://api.openai.com/v1/chat/completions", {"authorization": f"Bearer {key}"},
             {"model": OPENAI_CALL_MODEL, "messages": [{"role": "user", "content": "Say OK"}],
              "max_completion_tokens": 5})
    return f"{r.get('model')}, {r.get('usage', {}).get('completion_tokens')} output tokens"


def check_google_models(env):
    key = need(env, "GOOGLE_API_KEY")
    names: set[str] = set()
    token = ""
    while True:
        url = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000"
        if token:
            url += "&pageToken=" + urllib.parse.quote(token)
        r = http("GET", url, {"x-goog-api-key": key})
        names |= {m["name"].removeprefix("models/") for m in r.get("models", [])}
        token = r.get("nextPageToken", "")
        if not token:
            break
    missing = [m for m in GOOGLE_MODELS if m not in names]
    if missing:
        raise CallError(f"not listed: {', '.join(missing)}")
    return "listed: " + ", ".join(GOOGLE_MODELS)


def check_google_call(env):
    # Seen 2026-12-19: this endpoint sometimes answers 503 UNAVAILABLE at once, and sometimes
    # takes ~115 s for a 5-token reply. So: a long timeout, and up to 3 tries on 503.
    key = need(env, "GOOGLE_API_KEY")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GOOGLE_CALL_MODEL}:generateContent"
    payload = {"contents": [{"parts": [{"text": "Say OK"}]}], "generationConfig": {"maxOutputTokens": 5}}
    for attempt in range(1, 4):
        t0 = time.monotonic()
        try:
            r = http("POST", url, {"x-goog-api-key": key}, payload, timeout=240)
            break
        except CallError as e:
            if not str(e).startswith("HTTP 503") or attempt == 3:
                raise CallError(f"{e} (try {attempt}/3)") from None
            time.sleep(10 * attempt)
    usage = r.get("usageMetadata", {})
    return (f"{r.get('modelVersion')}, {usage.get('candidatesTokenCount', 0)} output tokens, "
            f"{time.monotonic() - t0:.0f} s, try {attempt}/3")


def _hf_headers(env):
    return {"authorization": f"Bearer {need(env, 'HUGGINGFACE_API_KEY')}"}


def check_hf_whoami(env):
    r = http("GET", "https://huggingface.co/api/whoami-v2", _hf_headers(env))
    return f"user {r.get('name')}, token role {r.get('auth', {}).get('accessToken', {}).get('role')}"


def hf_find_nemotron(env) -> str:
    q = urllib.parse.urlencode({"search": HF_NEMOTRON_SEARCH, "author": "nvidia", "limit": 100})
    ids = [m["id"] for m in http("GET", f"https://huggingface.co/api/models?{q}", _hf_headers(env))]
    hits = [i for i in ids if "lightning" in i.lower() and "30b" in i.lower() and "a3b" in i.lower()]
    if not hits:
        raise CallError(f"no Nemotron 3.5 Lightning 30B-A3B repo found ({len(ids)} Nemotron-3.5 repos listed)")
    # prefer the plain instruct/base weights over quantised variants
    hits.sort(key=lambda i: (any(t in i.lower() for t in ("fp8", "nvfp4", "gguf", "awq", "int4")), len(i)))
    return hits[0]


def check_hf_repo(env, repo: str):
    h = _hf_headers(env)
    info = http("GET", f"https://huggingface.co/api/models/{repo}", h)
    # Reading config.json proves read access to the files (gated repos refuse this without access).
    req = urllib.request.Request(f"https://huggingface.co/{repo}/resolve/main/config.json", method="HEAD",
                                 headers=h)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT):
            pass
    except urllib.error.HTTPError as e:
        raise CallError(f"files HTTP {e.code}") from None
    gated = info.get("gated") or False
    return f"files readable, gated={gated}"


def check_modal():
    def run(*args):
        p = subprocess.run(["modal", *args], capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise CallError(f"`modal {' '.join(args)}` exit {p.returncode}")
        return p.stdout.strip()
    profile = run("profile", "current")
    run("app", "list")
    return f"profile {profile}, app list ok"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", type=Path, default=Path(__file__).resolve().parents[1] / ".env")
    env = read_env(ap.parse_args().env)

    results = [
        report(f"Anthropic {ANTHROPIC_MODEL} 5-token call", lambda: check_anthropic(env)),
        report("OpenAI model list", lambda: check_openai_models(env)),
        report(f"OpenAI {OPENAI_CALL_MODEL} 5-token call", lambda: check_openai_call(env)),
        report("Google model list", lambda: check_google_models(env)),
        report(f"Google {GOOGLE_CALL_MODEL} 5-token call", lambda: check_google_call(env)),
        report("Hugging Face whoami", lambda: check_hf_whoami(env)),
    ]
    for repo in HF_REPOS:
        results.append(report(f"Hugging Face read {repo}", lambda repo=repo: check_hf_repo(env, repo)))
    nemotron: list[str] = []
    results.append(report("Hugging Face find Nemotron 3.5 Lightning 30B-A3B",
                          lambda: nemotron.append(hf_find_nemotron(env)) or nemotron[0]))
    if nemotron:
        results.append(report(f"Hugging Face read {nemotron[0]}", lambda: check_hf_repo(env, nemotron[0])))
    results.append(report("Modal CLI authenticated", check_modal))
    print(f"\n{sum(results)}/{len(results)} checks OK")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
