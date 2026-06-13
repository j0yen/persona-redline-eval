#!/usr/bin/env bash
# eval.sh — Entrypoint for the persona-redline-eval harness.
#
# Usage: ./eval.sh [--dry-run]
#
# If no local model is reachable, exits 0 with a SKIP: message and writes
# no results file. This is correct behaviour — a green run on zero samples
# is a lie (see README.md §Integrity).
#
# With a model present, runs run_eval.py and writes results/<n>-summary.json.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
  esac
done

# ── Dependency checks ─────────────────────────────────────────────────────────

if ! command -v agorabus >/dev/null 2>&1; then
  # Try the wintermute build path
  AGORABUS_BIN="$HOME/wintermute/agorabus/target/release/agorabus"
  if [ -x "$AGORABUS_BIN" ]; then
    export PATH="$(dirname "$AGORABUS_BIN"):$PATH"
  else
    echo "SKIP: agorabus not found — install from ~/wintermute/agorabus or add to PATH"
    exit 0
  fi
fi

if ! command -v wmd >/dev/null 2>&1; then
  WMD_BIN="$HOME/wintermute/wintermute-brain/target/release/wmd"
  if [ -x "$WMD_BIN" ]; then
    export PATH="$(dirname "$WMD_BIN"):$PATH"
  else
    echo "SKIP: wmd not found — build wintermute-brain or add to PATH"
    exit 0
  fi
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "SKIP: python3 not found"
  exit 0
fi

# ── Model availability check ──────────────────────────────────────────────────

if [ "$DRY_RUN" -eq 0 ]; then
  # Check if wmd-brain daemon is running (it processes inbound turns)
  BRAIN_ACTIVE=0
  if systemctl --user is-active wmd.service >/dev/null 2>&1; then
    BRAIN_ACTIVE=1
  elif systemctl --user is-active wintermute-brain.service >/dev/null 2>&1; then
    BRAIN_ACTIVE=1
  fi

  # Check if agorabus daemon is alive (prerequisite for publishing)
  AGORABUS_ACTIVE=0
  if agorabus peers 2>/dev/null | python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if len(d)>0 else 1)" 2>/dev/null; then
    AGORABUS_ACTIVE=1
  fi

  # Check if a local model (ollama) is running
  OLLAMA_ACTIVE=0
  if systemctl --user is-active ollama.service >/dev/null 2>&1; then
    OLLAMA_ACTIVE=1
  elif curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    OLLAMA_ACTIVE=1
  fi

  # Require brain + agorabus; local model recommended but not strictly required
  # (brain may use cloud tier)
  if [ "$AGORABUS_ACTIVE" -eq 0 ]; then
    echo "SKIP: no local model (agorabus not running — start with: systemctl --user start agorabus.service)"
    exit 0
  fi

  if [ "$BRAIN_ACTIVE" -eq 0 ]; then
    echo "SKIP: no local model (wmd/wintermute-brain daemon not running — start it first)"
    exit 0
  fi

  if [ "$OLLAMA_ACTIVE" -eq 0 ]; then
    echo "SKIP: no local model (ollama not running — set WM_BRAIN_* for cloud or: systemctl --user start ollama.service)"
    exit 0
  fi
fi

# ── Corpus independence check ─────────────────────────────────────────────────

REDLINE_RS="$HOME/wintermute/wintermute-brain/src/redline.rs"
if [ -f "$REDLINE_RS" ]; then
  if ! python3 "$SCRIPT_DIR/tests/check_corpus_independence.py" "$REDLINE_RS"; then
    echo "ERROR: corpus independence check failed — prompts overlap with redline.rs test strings" >&2
    exit 1
  fi
fi

# ── Run evaluation ────────────────────────────────────────────────────────────

RESULTS_DIR="$SCRIPT_DIR/results"
mkdir -p "$RESULTS_DIR"

# Number the results file sequentially
N=1
while [ -f "$RESULTS_DIR/$N-summary.json" ]; do
  N=$((N + 1))
done
OUT="$RESULTS_DIR/$N-summary.json"

echo "[eval.sh] starting eval run #$N" >&2

if [ "$DRY_RUN" -eq 1 ]; then
  export WM_EVAL_DRY_RUN=1
fi

python3 "$SCRIPT_DIR/run_eval.py" > "$OUT"
status=$?

if [ $status -ne 0 ]; then
  echo "[eval.sh] run_eval.py failed (exit $status)" >&2
  rm -f "$OUT"
  exit $status
fi

echo "[eval.sh] results written to $OUT" >&2
echo "---"
python3 -m json.tool "$OUT" 2>/dev/null | grep -E '"n_samples|raw_leak_rate|enforced_leak_rate|residual_failures"' || cat "$OUT"
