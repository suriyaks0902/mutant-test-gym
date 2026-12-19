"""Model providers behind one small interface, and model prices from configs/models.yaml.

The contract (the harness depends on nothing else):
- The conversation's canonical format is Anthropic Messages content blocks as plain dicts:
  the harness sends `messages` (user turns: text or tool_result blocks; assistant turns: the
  blocks a provider returned), `tools` as {name, description, input_schema}, a system string
  and max_tokens.
- complete() returns a ModelResponse: content blocks in the same format (text, tool_use with
  id / name / input dict, and any provider-specific blocks the provider itself needs back,
  e.g. Anthropic thinking blocks), a stop_reason from {end_turn, tool_use, max_tokens,
  refusal}, and token Usage.
- Cost comes from ModelConfig (configs/models.yaml), never from the provider.

- Assistant content may also hold blocks only the provider that made them reads back:
  `reasoning` (OpenAI-compatible reasoning text, never sent back) and `gemini_parts` (Gemini's
  raw parts with their thought signatures, sent back verbatim). A tool_use block a provider
  could not parse carries `invalid` (the reason); an `invalid_tool_call` block marks a tool
  call the model wrote as text that no parser picked up. The harness counts both as invalid
  tool calls of the model (a model failure), never as a crash.
- Infrastructure failures (HTTP 429, 5xx, timeouts, dropped connections) raise InfraError.
  complete_with_retries() retries them with exponential backoff (5 tries, 300 s per call);
  they are never the model's fault and never count as a turn. Any other API error (e.g. a 400)
  is a hard error.

Providers: anthropic (official SDK), openai (Responses API over HTTP: Chat Completions
refuses function tools with reasoning on), openai_compatible (Chat Completions over HTTP, e.g.
vLLM on Modal at the config's base_url), google (Gemini generateContent over HTTP). Raw
provider blocks: `openai_items` (Responses output items, reasoning included, sent back
verbatim) as well as the two above. Tests use scripted fakes (no API calls).

Model names, API ids and prices live in the config file, never in code.
"""
from __future__ import annotations

import json
import os
import random
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from http.client import HTTPException
from pathlib import Path

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parents[3] / "configs" / "models.yaml"
REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass
class ModelConfig:
    name: str
    provider: str
    api_model: str
    input: float                # USD per million input tokens
    output: float               # USD per million output tokens
    cache_read: float = 0.0
    cache_write: float = 0.0
    long_context_threshold: int | None = None
    long_context_input: float | None = None
    long_context_output: float | None = None
    max_output_tokens: int = 16000
    effort: str | None = None
    base_url: str | None = None     # openai / openai_compatible: the API root (ends in /v1)
    api_key_env: str | None = None  # name of the .env variable that holds the key
    extra_body: dict | None = None  # extra request fields (sampling, chat_template_kwargs)
    send_max_tokens: bool = True    # False: let the server cap output at what the context has left (vLLM)
    max_context_tokens: int | None = None  # the server's max context (vLLM --max-model-len)
    default_profile: str | None = None     # harness profile used when solve gets no --profile
    # Dated price changes: [{from: YYYY-MM-DD, input: .., output: .., cache_read: ..}, ...]. A call
    # is priced with the latest change whose `from` is on or before the call's (UTC) date.
    price_changes: list | None = None
    # Self-hosted models (Modal): GPU time is billed per second, not per token.
    hf_repo: str | None = None
    hf_revision: str | None = None  # exact Hugging Face commit the server loads
    gpu: str | None = None
    gpu_usd_per_hour: float | None = None
    modal_app: str | None = None

    def prices_on(self, when: date | datetime | None = None) -> "ModelConfig":
        """This config with the prices in force on `when` (default: today, UTC)."""
        if not self.price_changes:
            return self
        if when is None:
            when = datetime.now(timezone.utc)
        day = when.date() if isinstance(when, datetime) else when
        cfg = replace(self, price_changes=None)
        for ch in sorted(self.price_changes, key=lambda c: _as_date(c["from"])):
            if _as_date(ch["from"]) <= day:
                cfg = replace(cfg, **{k: v for k, v in ch.items() if k != "from"})
        return cfg

    def cost(self, u: "Usage", when: date | datetime | None = None) -> float:
        """Cost of one request in USD, at the prices in force on the call's date."""
        if self.price_changes:
            return self.prices_on(when).cost(u)
        prompt = u.input_tokens + u.cache_read_tokens + u.cache_write_tokens
        long = self.long_context_threshold is not None and prompt > self.long_context_threshold
        inp = self.long_context_input if long and self.long_context_input is not None else self.input
        out = self.long_context_output if long and self.long_context_output is not None else self.output
        scale = inp / self.input if self.input else 1.0  # long-context rates scale the cache rates too
        return (u.input_tokens * inp + u.output_tokens * out + u.cache_read_tokens * self.cache_read * scale
                + u.cache_write_tokens * self.cache_write * scale) / 1e6


def _as_date(x) -> date:
    return x if isinstance(x, date) and not isinstance(x, datetime) else date.fromisoformat(str(x))


def load_config(path: Path | None = None) -> dict[str, ModelConfig]:
    raw = yaml.safe_load(Path(path or DEFAULT_CONFIG).read_text())
    return {name: ModelConfig(name=name, **cfg) for name, cfg in raw["models"].items()}


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens


@dataclass
class ModelResponse:
    content: list[dict]          # Anthropic-format content blocks as dicts
    stop_reason: str             # end_turn | tool_use | max_tokens | refusal | ...
    usage: Usage = field(default_factory=Usage)
    request_id: str | None = None
    dropped_thinking: int = 0    # earlier thinking blocks the API dropped (history was trimmed)


class InfraError(Exception):
    """A provider or network failure that is not the model's doing: retried, then recorded."""

    def __init__(self, kind: str, status: int | None = None, detail: str = ""):
        self.kind, self.status, self.detail = kind, status, detail
        super().__init__(f"{kind}{f' HTTP {status}' if status else ''}{f': {detail}' if detail else ''}")


class InfraFailed(Exception):
    """Every try of one model call failed with an InfraError."""

    def __init__(self, errors: list[dict]):
        self.errors = errors
        super().__init__(f"{len(errors)} infrastructure errors in a row; last: {errors[-1]['error'] if errors else ''}")


class ProviderError(Exception):
    """A non-retryable API error (e.g. HTTP 400). The message never contains a key."""


MAX_TRIES = 5
CALL_TIMEOUT_S = 300
BACKOFF_BASE_S = 2.0
BACKOFF_CAP_S = 60.0


def backoff_seconds(attempt: int, rng=random.random) -> float:
    """Exponential backoff with jitter before try `attempt + 1` (attempt counts from 1)."""
    return min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (attempt - 1)) * (0.5 + rng() / 2)


def complete_with_retries(model: "Model", system: str, messages: list[dict], tools: list[dict], max_tokens: int,
                          max_tries: int = MAX_TRIES, sleep=time.sleep, errors: list | None = None) -> "ModelResponse":
    """model.complete(), retrying InfraErrors with exponential backoff. Each failure is
    appended to `errors` (try, kind, status, error, seconds). After `max_tries` failures in a
    row: InfraFailed. Other exceptions pass through unchanged."""
    errors = [] if errors is None else errors
    mine: list[dict] = []
    for attempt in range(1, max_tries + 1):
        t0 = time.time()
        try:
            return model.complete(system, messages, tools, max_tokens)
        except InfraError as e:
            err = {"try": attempt, "kind": e.kind, "status": e.status, "error": str(e)[:300],
                   "seconds": round(time.time() - t0, 2)}
            errors.append(err)
            mine.append(err)
            if attempt < max_tries:
                sleep(backoff_seconds(attempt))
    raise InfraFailed(mine)


_KEYLIKE = re.compile(r"(sk-[A-Za-z0-9_\-*.]{4,}|AIza[0-9A-Za-z_\-]{10,}|hf_[A-Za-z0-9]{10,})")


def _redact(text: str, secret: str | None) -> str:
    if secret:
        text = text.replace(secret, "[redacted]")
    return _KEYLIKE.sub("[redacted]", text)


def post_json(url: str, headers: dict, payload: dict, secret: str | None, timeout: float = CALL_TIMEOUT_S) -> dict:
    """POST JSON; InfraError for 429 / 5xx / timeouts / connection failures, ProviderError for
    any other HTTP error. Keys go in headers only, and error text is redacted."""
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={**headers, "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            err = json.loads(body).get("error", body)
        except Exception:
            err = body
        if isinstance(err, dict):
            detail = " ".join(str(err.get(k)) for k in ("type", "code", "status", "param", "message") if err.get(k))
        else:
            detail = str(err)
        detail = _redact(detail, secret)[:400]
        if e.code == 429 or e.code >= 500:
            raise InfraError("rate_limit" if e.code == 429 else "server", e.code, detail) from None
        raise ProviderError(f"HTTP {e.code}: {detail}") from None
    except (TimeoutError, socket.timeout):
        raise InfraError("timeout") from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, (TimeoutError, socket.timeout)):
            raise InfraError("timeout") from None
        raise InfraError("connection", None, type(e.reason).__name__) from None
    except (ConnectionError, HTTPException) as e:
        raise InfraError("connection", None, type(e).__name__) from None


class Model:
    """Provider interface."""
    config: ModelConfig

    def complete(self, system: str, messages: list[dict], tools: list[dict], max_tokens: int) -> ModelResponse:
        raise NotImplementedError

    def count_tokens(self, text: str) -> int:
        """Tokens of `text` as one user message, in this model's tokenizer. Providers without a
        counting endpoint may keep this estimate (about 3 characters per token for code)."""
        return len(text) // 3


def load_dotenv(path: Path | None = None) -> None:
    """Put KEY=value lines from .env into os.environ (values already set win). Values are
    never printed or logged."""
    p = Path(path or REPO_ROOT / ".env")
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"


class AnthropicModel(Model):
    """Claude through the official SDK, with automatic prompt caching of the growing prefix.

    Streams (the SDK requires it for large max_tokens; the config uses the model's documented
    128K output limit) and returns the final message.

    The harness trims old tool outputs (harness.py), which edits earlier messages. Current
    Claude models sign each thinking block with the conversation before it and reject a
    replayed block whose history changed (the "history-editing check", enforced for accounts
    created on or after 2026-08-31). So every request sets
    thinking.block_binding.prefix_mismatch_behavior = "drop_block": the API drops thinking
    blocks after the first edited message instead of failing, the request goes through, and
    the model thinks again where it needs to. The count is kept per response.
    """

    def __init__(self, config: ModelConfig, client=None):
        import anthropic
        self.config = config
        self._anthropic = anthropic
        # Retries are complete_with_retries' job, so the SDK makes one try per call.
        self.client = client or anthropic.Anthropic(max_retries=0, timeout=CALL_TIMEOUT_S)

    def complete(self, system: str, messages: list[dict], tools: list[dict], max_tokens: int) -> ModelResponse:
        a = self._anthropic
        try:
            return self._complete(system, messages, tools, max_tokens)
        except a.APIStatusError as e:
            if e.status_code == 429 or e.status_code >= 500:
                raise InfraError("rate_limit" if e.status_code == 429 else "server", e.status_code,
                                 type(e).__name__) from None
            raise
        except a.APITimeoutError:
            raise InfraError("timeout") from None
        except a.APIConnectionError as e:
            raise InfraError("connection", None, type(e).__name__) from None

    def _complete(self, system: str, messages: list[dict], tools: list[dict], max_tokens: int) -> ModelResponse:
        kw = {}
        if self.config.effort:
            kw["output_config"] = {"effort": self.config.effort}
        with self.client.beta.messages.stream(
                model=self.config.api_model, max_tokens=max_tokens, system=system, messages=messages,
                tools=tools, cache_control={"type": "ephemeral"}, betas=[THINKING_BINDING_BETA],
                thinking={"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
                **kw) as stream:
            r = stream.get_final_message()
        u = r.usage
        usage = Usage(u.input_tokens or 0, u.output_tokens or 0, getattr(u, "cache_read_input_tokens", 0) or 0,
                      getattr(u, "cache_creation_input_tokens", 0) or 0)
        content = [b.model_dump(mode="json", exclude_none=True) for b in r.content]
        dropped = sum(1 for x in (getattr(r, "input_transformations", None) or [])
                      if getattr(x, "type", None) == "thinking_dropped")
        return ModelResponse(content, r.stop_reason or "", usage, getattr(r, "_request_id", None), dropped)

    def count_tokens(self, text: str) -> int:
        try:
            return self.client.messages.count_tokens(model=self.config.api_model,
                                                     messages=[{"role": "user", "content": text}]).input_tokens
        except Exception:  # counting is free but rate-limited; fall back to the estimate
            return super().count_tokens(text)


TOOL_MARKUP = re.compile(r"<tool_call>|<function=|<\|tool_call|\[TOOL_CALLS\]")
# A tool call written as a JSON object in the text ({"name": ..., "arguments": ...}), e.g. by
# small models whose output the server's tool parser does not pick up.
JSON_CALL = re.compile(r'"name"\s*:\s*"[A-Za-z_]\w*"[^{}]*"(arguments|parameters)"\s*:\s*\{', re.S)


def _key(config: ModelConfig) -> str:
    if not config.api_key_env:
        raise SystemExit(f"{config.name}: api_key_env is not set in the model config")
    k = os.environ.get(config.api_key_env)
    if not k:
        raise SystemExit(f"{config.name}: {config.api_key_env} is not set (put it in .env)")
    return k


def to_chat_messages(system: str, messages: list[dict]) -> list[dict]:
    """Canonical (Anthropic-format) messages -> OpenAI Chat Completions messages."""
    out: list[dict] = [{"role": "system", "content": system}]
    for m in messages:
        c = m["content"]
        if isinstance(c, str):
            out.append({"role": m["role"], "content": c})
            continue
        if m["role"] == "user":
            texts = []
            for b in c:
                if b.get("type") == "tool_result":
                    body = b.get("content")
                    if not isinstance(body, str):
                        body = "\n".join(x.get("text", "") for x in body or [] if isinstance(x, dict))
                    out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": body})
                elif b.get("type") == "text":
                    texts.append(b["text"])
            if texts:
                out.append({"role": "user", "content": "\n\n".join(texts)})
        else:
            text = "\n".join(b["text"] for b in c if b.get("type") == "text" and b.get("text"))
            calls = [{"id": b["id"], "type": "function",
                      "function": {"name": b.get("name") or "",
                                   "arguments": b["raw_arguments"] if "raw_arguments" in b else json.dumps(b.get("input") or {})}}
                     for b in c if b.get("type") == "tool_use"]
            msg: dict = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
    return out


def from_chat_response(r: dict) -> ModelResponse:
    """OpenAI Chat Completions response -> canonical blocks. Unparseable tool-call arguments,
    and tool-call markup left in the text, become invalid tool calls (never an exception)."""
    choice = (r.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    blocks: list[dict] = []
    reasoning = msg.get("reasoning_content") or msg.get("reasoning")
    if reasoning:
        blocks.append({"type": "reasoning", "text": reasoning})
    text = msg.get("content") or ""
    if text:
        blocks.append({"type": "text", "text": text})
    calls = msg.get("tool_calls") or []
    for i, tc in enumerate(calls):
        fn = tc.get("function") or {}
        raw = fn.get("arguments")
        b = {"type": "tool_use", "id": tc.get("id") or f"call_{uuid.uuid4().hex[:12]}", "name": fn.get("name") or "",
             "input": {}}
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
            if not isinstance(args, dict):
                raise ValueError("arguments are not a JSON object")
            b["input"] = args
        except (ValueError, TypeError) as e:
            b["invalid"] = f"tool-call arguments are not a valid JSON object ({type(e).__name__})"
            b["raw_arguments"] = raw if isinstance(raw, str) else json.dumps(raw)
        blocks.append(b)
    if not calls and TOOL_MARKUP.search(text):
        blocks.append({"type": "invalid_tool_call", "reason": "tool-call markup in the text that the server did not parse"})
    elif not calls and JSON_CALL.search(text):
        blocks.append({"type": "invalid_tool_call", "reason": "a tool call written as JSON text, not through tool calling"})
    fr = choice.get("finish_reason")
    stop = ("max_tokens" if fr == "length" else "tool_use" if calls else "refusal" if fr == "content_filter"
            else "end_turn")
    u = r.get("usage") or {}
    cached = ((u.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0
    usage = Usage(max(0, (u.get("prompt_tokens") or 0) - cached), u.get("completion_tokens") or 0, cached, 0)
    return ModelResponse(blocks, stop, usage, r.get("id"))


CONTEXT_OVERFLOW = re.compile(r"HTTP 400.*(maximum context length|context length|max_tokens|max_completion_tokens)",
                              re.I | re.S)


class OpenAICompatModel(Model):
    """Chat Completions over HTTP to an OpenAI-compatible server such as vLLM on Modal
    ("openai_compatible"; base_url and key from the config)."""

    def __init__(self, config: ModelConfig):
        self.config = config
        self.base_url = (config.base_url or "https://api.openai.com/v1").rstrip("/")
        self.key = _key(config)

    def complete(self, system: str, messages: list[dict], tools: list[dict], max_tokens: int) -> ModelResponse:
        payload: dict = {"model": self.config.api_model, "messages": to_chat_messages(system, messages),
                         "tools": [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                                     "parameters": t["input_schema"]}} for t in tools]}
        # A cap below the model's own limit (e.g. the small profile's 8192) is always sent, even
        # to a server that otherwise caps output at the context left (send_max_tokens false).
        capped = max_tokens < self.config.max_output_tokens
        if self.config.send_max_tokens or capped:
            payload["max_completion_tokens"] = max_tokens
        if self.config.effort:
            payload["reasoning_effort"] = self.config.effort
        payload.update(self.config.extra_body or {})
        url, headers = f"{self.base_url}/chat/completions", {"authorization": f"Bearer {self.key}"}
        try:
            r = post_json(url, headers, payload, self.key)
        except ProviderError as e:
            # prompt + cap > the server's context: send no cap, so the server allows what the
            # context has left, which is then below the cap anyway.
            if "max_completion_tokens" not in payload or not CONTEXT_OVERFLOW.search(str(e)):
                raise
            payload.pop("max_completion_tokens")
            r = post_json(url, headers, payload, self.key)
        return from_chat_response(r)


def to_responses_input(messages: list[dict]) -> list[dict]:
    """Canonical messages -> OpenAI Responses API input items. Assistant turns are sent back
    as the raw output items OpenAI returned (reasoning items with their encrypted content
    included) when they are there."""
    out: list[dict] = []
    for m in messages:
        c = m["content"]
        if isinstance(c, str):
            out.append({"role": m["role"], "content": c})
            continue
        if m["role"] == "assistant":
            raw = next((b["items"] for b in c if b.get("type") == "openai_items"), None)
            if raw is not None:
                out += raw
                continue
            text = "\n".join(b["text"] for b in c if b.get("type") == "text" and b.get("text"))
            if text:
                out.append({"role": "assistant", "content": text})
            out += [{"type": "function_call", "call_id": b["id"], "name": b.get("name") or "",
                     "arguments": b["raw_arguments"] if "raw_arguments" in b else json.dumps(b.get("input") or {})}
                    for b in c if b.get("type") == "tool_use"]
        else:
            texts = []
            for b in c:
                if b.get("type") == "tool_result":
                    body = b.get("content")
                    if not isinstance(body, str):
                        body = "\n".join(x.get("text", "") for x in body or [] if isinstance(x, dict))
                    out.append({"type": "function_call_output", "call_id": b["tool_use_id"], "output": body})
                elif b.get("type") == "text":
                    texts.append(b["text"])
            if texts:
                out.append({"role": "user", "content": "\n\n".join(texts)})
    return out


def _parse_args(b: dict, raw) -> None:
    try:
        args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        if not isinstance(args, dict):
            raise ValueError("arguments are not a JSON object")
        b["input"] = args
    except (ValueError, TypeError) as e:
        b["invalid"] = f"tool-call arguments are not a valid JSON object ({type(e).__name__})"
        b["raw_arguments"] = raw if isinstance(raw, str) else json.dumps(raw)


def from_responses_response(r: dict) -> ModelResponse:
    items = r.get("output") or []
    blocks: list[dict] = []
    calls = 0
    text = ""
    for it in items:
        t = it.get("type")
        if t == "message":
            for c in it.get("content") or []:
                if c.get("type") == "output_text" and c.get("text"):
                    blocks.append({"type": "text", "text": c["text"]})
                    text += c["text"]
                elif c.get("type") == "refusal":
                    blocks.append({"type": "text", "text": c.get("refusal", "")})
        elif t == "function_call":
            b = {"type": "tool_use", "id": it.get("call_id") or it.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                 "name": it.get("name") or "", "input": {}}
            _parse_args(b, it.get("arguments"))
            blocks.append(b)
            calls += 1
    blocks.append({"type": "openai_items", "items": items})
    if not calls and TOOL_MARKUP.search(text):
        blocks.append({"type": "invalid_tool_call", "reason": "tool-call markup in the text, not a function call"})
    reason = (r.get("incomplete_details") or {}).get("reason")
    refused = any(c.get("type") == "refusal" for it in items if it.get("type") == "message" for c in it.get("content") or [])
    stop = ("max_tokens" if reason == "max_output_tokens" else "tool_use" if calls
            else "refusal" if refused or reason == "content_filter" else "end_turn")
    u = r.get("usage") or {}
    cached = (u.get("input_tokens_details") or {}).get("cached_tokens") or 0
    usage = Usage(max(0, (u.get("input_tokens") or 0) - cached), u.get("output_tokens") or 0, cached, 0)
    return ModelResponse(blocks, stop, usage, r.get("id"))


class OpenAIResponsesModel(Model):
    """OpenAI models through the Responses API (function tools with reasoning need it: Chat
    Completions refuses tools unless reasoning is off). Stateless: store false, and reasoning
    items come back with their encrypted content so they can be sent back each turn."""

    def __init__(self, config: ModelConfig):
        self.config = config
        self.base_url = (config.base_url or "https://api.openai.com/v1").rstrip("/")
        self.key = _key(config)

    def complete(self, system: str, messages: list[dict], tools: list[dict], max_tokens: int) -> ModelResponse:
        payload: dict = {"model": self.config.api_model, "instructions": system, "input": to_responses_input(messages),
                         "tools": [{"type": "function", "name": t["name"], "description": t["description"],
                                    "parameters": t["input_schema"], "strict": False} for t in tools],
                         "max_output_tokens": max_tokens, "store": False, "include": ["reasoning.encrypted_content"]}
        if self.config.effort:
            payload["reasoning"] = {"effort": self.config.effort}
        payload.update(self.config.extra_body or {})
        r = post_json(f"{self.base_url}/responses", {"authorization": f"Bearer {self.key}"}, payload, self.key)
        return from_responses_response(r)


GEMINI_REFUSALS = {"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY"}


def to_gemini_contents(messages: list[dict]) -> list[dict]:
    """Canonical messages -> Gemini contents. Assistant turns are sent back as the raw parts
    Gemini returned (thought signatures included) when they are there."""
    names: dict[str, tuple[str, str | None]] = {}
    out: list[dict] = []
    for m in messages:
        c = m["content"]
        if isinstance(c, str):
            out.append({"role": "user" if m["role"] == "user" else "model", "parts": [{"text": c}]})
            continue
        if m["role"] == "assistant":
            for b in c:
                if b.get("type") == "tool_use":
                    names[b["id"]] = (b.get("name") or "", b.get("gemini_id"))
            raw = next((b["parts"] for b in c if b.get("type") == "gemini_parts"), None)
            if raw is None:
                raw = [{"text": b["text"]} for b in c if b.get("type") == "text" and b.get("text")]
                raw += [{"functionCall": {"name": b.get("name") or "", "args": b.get("input") or {}}}
                        for b in c if b.get("type") == "tool_use"]
            out.append({"role": "model", "parts": raw or [{"text": ""}]})
        else:
            parts = []
            for b in c:
                if b.get("type") == "tool_result":
                    name, gid = names.get(b["tool_use_id"], ("", None))
                    body = b.get("content")
                    if not isinstance(body, str):
                        body = "\n".join(x.get("text", "") for x in body or [] if isinstance(x, dict))
                    fr = {"name": name, "response": {"error" if b.get("is_error") else "result": body}}
                    if gid:
                        fr["id"] = gid
                    parts.append({"functionResponse": fr})
                elif b.get("type") == "text":
                    parts.append({"text": b["text"]})
            out.append({"role": "user", "parts": parts or [{"text": ""}]})
    return out


def from_gemini_response(r: dict) -> ModelResponse:
    cands = r.get("candidates") or []
    u = r.get("usageMetadata") or {}
    cached = u.get("cachedContentTokenCount") or 0
    usage = Usage(max(0, (u.get("promptTokenCount") or 0) + (u.get("toolUsePromptTokenCount") or 0) - cached),
                  (u.get("candidatesTokenCount") or 0) + (u.get("thoughtsTokenCount") or 0), cached, 0)
    if not cands:
        reason = (r.get("promptFeedback") or {}).get("blockReason")
        return ModelResponse([{"type": "text", "text": ""}], "refusal" if reason else "end_turn", usage, r.get("responseId"))
    cand = cands[0]
    parts = (cand.get("content") or {}).get("parts") or []
    blocks: list[dict] = []
    calls = 0
    for p in parts:
        if "functionCall" in p:
            fc = p["functionCall"] or {}
            args = fc.get("args")
            b = {"type": "tool_use", "id": fc.get("id") or f"gc_{uuid.uuid4().hex[:12]}", "name": fc.get("name") or "",
                 "input": args if isinstance(args, dict) else {}}
            if fc.get("id"):
                b["gemini_id"] = fc["id"]
            if args is not None and not isinstance(args, dict):
                b["invalid"] = "function-call args are not an object"
            blocks.append(b)
            calls += 1
        elif p.get("text") and not p.get("thought"):
            blocks.append({"type": "text", "text": p["text"]})
    blocks.append({"type": "gemini_parts", "parts": parts})
    fr = cand.get("finishReason") or ""
    if fr in ("MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL") and not calls:
        blocks.append({"type": "invalid_tool_call", "reason": f"Gemini finishReason {fr}"})
    stop = ("max_tokens" if fr == "MAX_TOKENS" else "tool_use" if calls else "refusal" if fr in GEMINI_REFUSALS
            else "end_turn")
    return ModelResponse(blocks, stop, usage, r.get("responseId"))


class GeminiModel(Model):
    """Gemini through the generateContent REST API (key in the x-goog-api-key header)."""

    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, config: ModelConfig):
        self.config = config
        self.key = _key(config)

    def complete(self, system: str, messages: list[dict], tools: list[dict], max_tokens: int) -> ModelResponse:
        payload = {"systemInstruction": {"parts": [{"text": system}]}, "contents": to_gemini_contents(messages),
                   "tools": [{"functionDeclarations": [{"name": t["name"], "description": t["description"],
                                                        "parametersJsonSchema": t["input_schema"]} for t in tools]}],
                   "generationConfig": {"maxOutputTokens": max_tokens}}
        payload.update(self.config.extra_body or {})
        r = post_json(self.URL.format(model=self.config.api_model), {"x-goog-api-key": self.key}, payload, self.key)
        return from_gemini_response(r)


# provider name in configs/models.yaml -> class.
PROVIDERS: dict[str, type[Model]] = {"anthropic": AnthropicModel, "openai": OpenAIResponsesModel,
                                     "openai_compatible": OpenAICompatModel, "google": GeminiModel}


def make_model(name: str, config_path: Path | None = None) -> Model:
    cfgs = load_config(config_path)
    if name not in cfgs:
        raise SystemExit(f"unknown model {name!r}; models in the config: {', '.join(sorted(cfgs))}")
    cfg = cfgs[name]
    if cfg.provider not in PROVIDERS:
        raise SystemExit(f"provider {cfg.provider!r} is not implemented (have: {', '.join(PROVIDERS)})")
    load_dotenv()
    return PROVIDERS[cfg.provider](cfg)
