"""OpenAI-compatible vLLM servers on Modal, one app per model.

    scripts/modal_vllm.sh deploy nemotron|qwen     # deploy (the app scales to zero when idle)
    scripts/modal_vllm.sh warm nemotron|qwen       # wait until /health answers (cold start)
    scripts/modal_vllm.sh stop                     # stop both apps (always run after a run)
    MTG_VLLM_MODEL=qwen modal run modal/serve_vllm.py::list_parsers   # parser names in the image
    MTG_VLLM_MODEL=nemotron modal run modal/serve_vllm.py::download   # cache weights (CPU only)

The app is picked by MTG_VLLM_MODEL at deploy time; its name is mtg-vllm-<key>, and its URL is
https://<workspace>--mtg-vllm-<key>-serve.modal.run (the base_url in configs/models.yaml, + /v1).

Choices, with sources:
- Image vllm/vllm-openai:v0.27.1 (unless a model sets its own): the vLLM version the Nemotron card names
  (https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16, "vLLM version").
- Nemotron flags: the card's "1x H100 (vLLM)" command and its Tool Calling section:
  --tool-call-parser qwen3_coder --reasoning-parser nemotron_v3 --enable-auto-tool-choice, plus
  its mamba flags. The latest vLLM docs list the same format as qwen3_xml, so list_parsers checks
  which names exist in this image (result in docs/devlog.md).
- Qwen2.5-Coder: --tool-call-parser hermes (https://docs.vllm.ai/en/latest/features/tool_calling.html,
  "Qwen Models": Qwen2.5's chat template has Hermes-style tool use; checked: the Coder-1.5B
  template has <tool_call>).
- Each model is pinned to an exact Hugging Face commit (revision, also in configs/models.yaml).
- Max context: Nemotron 65536 (benchmark profile), Qwen 32768 (small profile; the model's
  max_position_embeddings).
- Not open: vLLM --api-key from the Modal Secret mtg-vllm-key (VLLM_API_KEY); the same key is
  MODAL_VLLM_KEY in .env. Every /v1 route needs `Authorization: Bearer <key>`.
- Cost guards: min_containers 0, scaledown_window 300 s (scale to zero after 5 idle minutes),
  max_containers 1, and scripts/modal_vllm.sh stop.
- Weights are cached in the Modal Volume mtg-hf-cache, so a cold start reads them from the
  volume instead of Hugging Face after the first time.
"""
import os
import subprocess

import modal

MODELS = {
    "nemotron": {
        "repo": "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16",
        "revision": "a9904d24bcc1d289a1950fa9d2b978c47cf903b9",
        "gpu": "A100-80GB",
        "max_model_len": 65536,
        "args": ["--tool-call-parser", "qwen3_coder", "--reasoning-parser", "nemotron_v3",
                 "--enable-prefix-caching", "--async-scheduling", "--max-num-seqs", "8",
                 "--mamba-backend", "flashinfer", "--mamba-ssm-cache-dtype", "float16",
                 "--enable-mamba-cache-stochastic-rounding", "--mamba-cache-philox-rounds", "5"],
    },
    "qwen": {  # reference: Qwen2.5-Coder-1.5B (the December 2026 benchmark run, part 1)
        "repo": "Qwen/Qwen2.5-Coder-1.5B-Instruct",
        "revision": "2e1fd397ee46e1388853d2af2c993145b0f1098a",
        "gpu": "L40S",
        "max_model_len": 32768,
        "args": ["--tool-call-parser", "hermes", "--enable-prefix-caching", "--max-num-seqs", "8"],
    },
    # ---- training-model candidates (the December 2026 benchmark run, part 2), all on L40S with the small profile (32K).
    # Parsers from each model card (or the Qwen docs for Qwen3: hermes; see the devlog).
    "qwen3-1p7b": {  # thinks by default; card: --reasoning-parser deepseek_r1
        "repo": "Qwen/Qwen3-1.7B",
        "revision": "70d244cc86ccca08cf5af4e1e306ecf908b1ad5e",
        "gpu": "L40S",
        "max_model_len": 32768,
        "args": ["--tool-call-parser", "hermes", "--reasoning-parser", "deepseek_r1", "--enable-prefix-caching",
                 "--max-num-seqs", "8"],
    },
    "qwen3-4b": {  # non-thinking only
        "repo": "Qwen/Qwen3-4B-Instruct-2507",
        "revision": "cdbee75f17c01a7cc42f958dc650907174af0554",
        "gpu": "L40S",
        "max_model_len": 32768,
        "args": ["--tool-call-parser", "hermes", "--enable-prefix-caching", "--max-num-seqs", "8"],
    },
    "qwen35-2b": {  # card: non-thinking by default, --tool-call-parser qwen3_coder; text only
        "repo": "Qwen/Qwen3.5-2B",
        "revision": "15852e8c16360a2fea060d615a32b45270f8a8fc",
        "gpu": "L40S",
        "max_model_len": 32768,
        "args": ["--tool-call-parser", "qwen3_coder", "--language-model-only", "--max-num-seqs", "8"],
    },
    "qwen35-4b": {  # card: thinks by default, --reasoning-parser qwen3 --tool-call-parser qwen3_coder
        "repo": "Qwen/Qwen3.5-4B",
        "revision": "851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a",
        "gpu": "L40S",
        "max_model_len": 32768,
        "args": ["--tool-call-parser", "qwen3_coder", "--reasoning-parser", "qwen3", "--language-model-only",
                 "--max-num-seqs", "8"],
    },
    "bolt-e4b": {  # card: vLLM v0.31.0, --tool-call-parser gemma4 --reasoning-parser gemma4
        "repo": "nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16",
        "revision": "45cdd367821cb229f1484dfa665954f738f710dc",
        "gpu": "L40S",
        "image": "vllm/vllm-openai:v0.31.0",
        "max_model_len": 32768,
        "args": ["--tool-call-parser", "gemma4", "--reasoning-parser", "gemma4", "--dtype", "bfloat16",
                 "--limit-mm-per-prompt", '{"image":0,"video":0,"audio":0}', "--max-num-seqs", "8"],
    },
}

KEY = os.environ.get("MTG_VLLM_MODEL", "qwen")
if KEY not in MODELS:
    raise SystemExit(f"MTG_VLLM_MODEL must be one of {sorted(MODELS)}, got {KEY!r}")
M = MODELS[KEY]
PORT = 8000

image = (modal.Image.from_registry(M.get("image", "vllm/vllm-openai:v0.27.1"), add_python=None)
         .entrypoint([])
         .run_commands("ln -sf \"$(command -v python3)\" /usr/local/bin/python")
         .env({"HF_HUB_ENABLE_HF_TRANSFER": "0", "MTG_VLLM_MODEL": KEY}))
hf_cache = modal.Volume.from_name("mtg-hf-cache", create_if_missing=True)
app = modal.App(f"mtg-vllm-{KEY}")


@app.function(image=image, gpu=M["gpu"], volumes={"/root/.cache/huggingface": hf_cache},
              secrets=[modal.Secret.from_name("mtg-vllm-key")],
              min_containers=0, max_containers=1, scaledown_window=300, timeout=24 * 3600)
@modal.concurrent(max_inputs=16)
@modal.web_server(port=PORT, startup_timeout=30 * 60)
def serve():
    cmd = ["vllm", "serve", M["repo"], "--revision", M["revision"], "--served-model-name", M["repo"],
           "--host", "0.0.0.0", "--port", str(PORT), "--max-model-len", str(M["max_model_len"]),
           "--enable-auto-tool-choice", "--api-key", os.environ["VLLM_API_KEY"], *M["args"]]
    subprocess.Popen(cmd)


@app.function(image=image, timeout=600)
def list_parsers():
    """Tool-call and reasoning parser names registered in this image's vLLM."""
    import importlib
    import vllm
    out = {"vllm": vllm.__version__}
    for label, mods in (("tool", ["vllm.tool_parsers", "vllm.entrypoints.openai.tool_parsers"]),
                        ("reasoning", ["vllm.reasoning"])):
        for m in mods:
            try:
                mod = importlib.import_module(m)
            except Exception:
                continue
            mgr = getattr(mod, "ToolParserManager", None) or getattr(mod, "ReasoningParserManager", None)
            names = None
            for attr in ("tool_parsers", "reasoning_parsers", "lazy_parsers"):
                if mgr is not None and hasattr(mgr, attr):
                    names = sorted({*(names or []), *getattr(mgr, attr).keys()})
            if names:
                out[label] = names
                break
    print(out)
    return out


@app.function(image=image, volumes={"/root/.cache/huggingface": hf_cache}, timeout=3 * 3600)
def download():
    """Fill the weight cache on a CPU container, so a GPU container never waits for a download."""
    from huggingface_hub import snapshot_download
    path = snapshot_download(M["repo"], revision=M["revision"])
    hf_cache.commit()
    print(f"cached {M['repo']}@{M['revision']} at {path}")
