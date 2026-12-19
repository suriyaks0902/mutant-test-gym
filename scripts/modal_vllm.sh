#!/usr/bin/env bash
# Deploy, warm up and stop the week 6 vLLM apps on Modal (modal/serve_vllm.py).
#   scripts/modal_vllm.sh deploy <key>         deploy one app (scales to zero after 5 idle minutes)
#   scripts/modal_vllm.sh warm <key>            start a container and wait until /health answers
#   scripts/modal_vllm.sh stop                   stop every mtg-vllm app (run this after every run)
#   scripts/modal_vllm.sh status                 list the mtg-vllm apps and their state
#   keys: see MODELS in modal/serve_vllm.py
set -euo pipefail
cd "$(dirname "$0")/.."
APPS=(nemotron qwen qwen3-1p7b qwen3-4b qwen35-2b qwen35-4b bolt-e4b)
workspace() { modal profile current; }
url() { echo "https://$(workspace)--mtg-vllm-$1-serve.modal.run"; }
case "${1:-}" in
  deploy)
    MTG_VLLM_MODEL="$2" modal deploy modal/serve_vllm.py
    echo "base_url: $(url "$2")/v1" ;;
  warm)
    u="$(url "$2")/health"; t0=$(date +%s)
    until [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 120 "$u")" = "200" ]; do
      [ $(( $(date +%s) - t0 )) -gt 2400 ] && { echo "not healthy after 40 min"; exit 1; }
      sleep 10
    done
    echo "$2 healthy after $(( $(date +%s) - t0 )) s" ;;
  stop)
    for k in "${APPS[@]}"; do modal app stop -y "mtg-vllm-$k" 2>/dev/null && echo "stopped mtg-vllm-$k" || echo "mtg-vllm-$k: not running"; done
    modal app list 2>/dev/null | grep -E "mtg-vllm" || echo "no mtg-vllm apps listed" ;;
  status)
    modal app list 2>/dev/null | grep -E "mtg-vllm" || echo "no mtg-vllm apps listed"
    modal container list 2>/dev/null | grep -E "mtg-vllm" || echo "no mtg-vllm containers running" ;;
  *) sed -n 2,6p "$0"; exit 2 ;;
esac
