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

So another backend is one new class plus a PROVIDERS entry. An OpenAI-compatible endpoint
(e.g. vLLM serving a local model; not built yet) would translate on the way in (tool_use ->
assistant tool_calls, tool_result -> role "tool" messages, tools -> {"type": "function",
"function": {name, description, parameters: input_schema}}) and back on the way out
(tool_calls -> tool_use blocks with json-parsed arguments, finish_reason "length" ->
max_tokens, "tool_calls" -> tool_use, "stop" -> end_turn), take its endpoint from a
`base_url` in the config, and price at 0 (or GPU cost) in the config. The harness and the
trajectory format stay as they are. Tests use scripted fakes (no API calls).

Model names, API ids and prices live in the config file, never in code.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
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
    base_url: str | None = None  # for self-hosted / OpenAI-compatible providers (none built yet)

    def cost(self, u: "Usage") -> float:
        """Cost of one request in USD."""
        prompt = u.input_tokens + u.cache_read_tokens + u.cache_write_tokens
        long = self.long_context_threshold is not None and prompt > self.long_context_threshold
        inp = self.long_context_input if long and self.long_context_input is not None else self.input
        out = self.long_context_output if long and self.long_context_output is not None else self.output
        scale = inp / self.input if self.input else 1.0  # long-context rates scale the cache rates too
        return (u.input_tokens * inp + u.output_tokens * out + u.cache_read_tokens * self.cache_read * scale
                + u.cache_write_tokens * self.cache_write * scale) / 1e6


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
        self.client = client or anthropic.Anthropic(max_retries=4)

    def complete(self, system: str, messages: list[dict], tools: list[dict], max_tokens: int) -> ModelResponse:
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


# provider name in configs/models.yaml -> class. An OpenAI-compatible (vLLM) provider would
# be added here as "openai_compatible".
PROVIDERS: dict[str, type[Model]] = {"anthropic": AnthropicModel}


def make_model(name: str, config_path: Path | None = None) -> Model:
    cfgs = load_config(config_path)
    if name not in cfgs:
        raise SystemExit(f"unknown model {name!r}; models in the config: {', '.join(sorted(cfgs))}")
    cfg = cfgs[name]
    if cfg.provider not in PROVIDERS:
        raise SystemExit(f"provider {cfg.provider!r} is not implemented (have: {', '.join(PROVIDERS)})")
    load_dotenv()
    return PROVIDERS[cfg.provider](cfg)
