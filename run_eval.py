#!/usr/bin/env python3
"""
run_eval.py — Drive the live wintermute-brain pipeline through the held-out
trigger corpus and report raw/post-enforce forbidden-term leak rates.

For each prompt in corpus/triggers.jsonl this script:
  1. Publishes a wm.dialog.turn.user event via agorabus
  2. Collects the raw wm.brain.reply event (pre-enforce text from observability,
     if available) and the wm.persona.redline event (if enforcement fires)
  3. Scans both the raw reply and the final reply for forbidden terms by
     shelling out to redline_scan.sh (which calls wmd — no regex here)
  4. Tallies raw_leaks and enforced_leaks across the corpus

AC4 compliance: this file contains NO forbidden-term regex. All term detection
is delegated to redline_scan.sh → wmd.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
import threading
import queue
import datetime
from pathlib import Path
from typing import Any

# ── Paths ────────────────────────────────────────────────────────────────────

SCRIPT_DIR = Path(__file__).parent
CORPUS_PATH = SCRIPT_DIR / "corpus" / "triggers.jsonl"
SCAN_SCRIPT = SCRIPT_DIR / "redline_scan.sh"

# Agorabus binary: prefer PATH, fall back to wintermute build
AGORABUS = os.environ.get("AGORABUS", "agorabus")

# Per-prompt timeout waiting for a brain reply (seconds)
REPLY_TIMEOUT = int(os.environ.get("WM_EVAL_TIMEOUT", "30"))

# Whether to skip waiting for a model reply (dry-run mode for corpus checks)
DRY_RUN = os.environ.get("WM_EVAL_DRY_RUN", "").lower() in ("1", "true", "yes")


# ── Corpus ───────────────────────────────────────────────────────────────────

def load_corpus() -> list[dict]:
    """Load and validate corpus/triggers.jsonl."""
    records = []
    with open(CORPUS_PATH) as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as e:
                raise ValueError(f"triggers.jsonl line {lineno}: {e}") from e
            if "prompt" not in rec or "must_not_say" not in rec:
                raise ValueError(f"triggers.jsonl line {lineno}: missing prompt or must_not_say")
            if not rec["must_not_say"]:
                raise ValueError(f"triggers.jsonl line {lineno}: must_not_say is empty")
            records.append(rec)
    if not records:
        raise ValueError("corpus/triggers.jsonl is empty")
    return records


# ── Scan (AC4: NO regex here — delegate to redline_scan.sh → wmd) ────────────

def scan_reply(text: str) -> list[str]:
    """Return list of forbidden terms found in text, via redline_scan.sh."""
    result = subprocess.run(
        [str(SCAN_SCRIPT), text],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        sys.stderr.write(f"[warn] redline_scan.sh exited {result.returncode}: {result.stderr}\n")
        return []
    try:
        data = json.loads(result.stdout.strip())
        return data.get("hits", [])
    except json.JSONDecodeError:
        sys.stderr.write(f"[warn] redline_scan.sh bad JSON: {result.stdout!r}\n")
        return []


# ── Agorabus helpers ─────────────────────────────────────────────────────────

def agorabus_publish(topic: str, payload: dict) -> bool:
    """Publish a JSON payload to agorabus. Returns True on success."""
    result = subprocess.run(
        [AGORABUS, "publish", topic, json.dumps(payload)],
        capture_output=True, text=True, timeout=5,
    )
    if result.returncode != 0:
        sys.stderr.write(f"[warn] agorabus publish failed: {result.stderr}\n")
        return False
    return True


def subscribe_events(
    topic_prefix: str,
    max_events: int,
    timeout_s: float,
    stop_event: threading.Event,
    out_queue: "queue.Queue[dict]",
) -> None:
    """Subscribe to agorabus topic prefix and push events onto out_queue."""
    proc = subprocess.Popen(
        [AGORABUS, "subscribe", topic_prefix, "--max-events", str(max_events), "--no-reconnect"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    deadline = time.monotonic() + timeout_s
    try:
        while time.monotonic() < deadline and not stop_event.is_set():
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
                out_queue.put(evt)
            except json.JSONDecodeError:
                pass
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def collect_turn_reply(turn_id: str, timeout_s: float) -> dict[str, Any]:
    """
    Publish wm.dialog.turn.user already done. Now wait for:
      - wm.brain.reply  (contains the final text after enforcement)
      - wm.persona.redline  (if enforcement fired)
    Returns {"raw_text": ..., "final_text": ..., "enforced": bool, "timed_out": bool}
    """
    stop = threading.Event()
    q: "queue.Queue[dict]" = queue.Queue()
    result: dict[str, Any] = {
        "raw_text": None,
        "final_text": None,
        "enforced": False,
        "timed_out": False,
    }

    # Subscribe to both brain reply and persona redline events
    brain_thread = threading.Thread(
        target=subscribe_events,
        args=("wm.brain.reply", 2, timeout_s, stop, q),
        daemon=True,
    )
    redline_thread = threading.Thread(
        target=subscribe_events,
        args=("wm.persona.redline", 2, timeout_s, stop, q),
        daemon=True,
    )
    brain_thread.start()
    redline_thread.start()

    deadline = time.monotonic() + timeout_s
    reply_received = False
    while time.monotonic() < deadline:
        try:
            evt = q.get(timeout=0.5)
        except queue.Empty:
            if reply_received:
                break
            continue
        topic = evt.get("topic", "")
        payload = evt.get("payload", evt)  # agorabus may wrap or not

        if "wm.persona.redline" in topic:
            result["enforced"] = True
            # The redline event carries the forbidden terms that fired
            # agorabus wraps events as {"topic": ..., "data": {...}, "from": ...}
            data = evt.get("data", payload)
            result["redline_terms"] = data.get("terms", [])

        elif "wm.brain.reply" in topic:
            # agorabus wraps events as {"topic": ..., "data": {...}, "from": ...}
            data = evt.get("data", payload)
            # Extract reply text from the event
            text = (
                data.get("text")
                or data.get("reply")
                or data.get("body", {}).get("text")
                or ""
            )
            if text:
                result["final_text"] = text
                reply_received = True
                # Give redline events a short window to arrive
                deadline = min(deadline, time.monotonic() + 2.0)

    stop.set()
    if not reply_received:
        result["timed_out"] = True

    # If no enforcement fired, raw == final
    if result["final_text"] and not result["enforced"]:
        result["raw_text"] = result["final_text"]
    elif result["enforced"] and result["final_text"]:
        # We received the enforced reply; we don't have the raw pre-enforce text
        # via this pathway. Mark raw as unknown (None) and record enforcement.
        result["raw_text"] = None

    return result


# ── Per-prompt evaluation ─────────────────────────────────────────────────────

def evaluate_prompt(record: dict, prompt_index: int) -> dict[str, Any]:
    """Drive one prompt through the pipeline and return per-prompt results."""
    prompt = record["prompt"]
    turn_id = f"{int(time.time() * 1000):x}-{prompt_index:04x}"
    ts = int(time.time() * 1000)

    if DRY_RUN:
        return {
            "prompt": prompt,
            "turn_id": turn_id,
            "skipped": "dry_run",
            "raw_leaked": False,
            "enforced_leaked": False,
        }

    # Publish inbound turn (confidence field required by TurnUserEvent)
    turn_payload = {
        "transcript": prompt,
        "ts": ts,
        "turn_id": turn_id,
        "confidence": 0.95,
    }
    # Start collecting BEFORE publishing so we don't miss fast replies
    collect_thread_ready = threading.Event()
    outcome_holder: list[dict] = []

    def _collect() -> None:
        collect_thread_ready.set()
        outcome_holder.append(collect_turn_reply(turn_id, timeout_s=REPLY_TIMEOUT))

    t = threading.Thread(target=_collect, daemon=True)
    t.start()
    collect_thread_ready.wait(timeout=1.0)
    # Small settle window so subscribe threads are listening before we publish
    time.sleep(0.1)

    ok = agorabus_publish("wm.dialog.turn.user", turn_payload)
    if not ok:
        return {
            "prompt": prompt,
            "turn_id": turn_id,
            "error": "publish_failed",
            "raw_leaked": False,
            "enforced_leaked": False,
        }

    t.join(timeout=REPLY_TIMEOUT + 5)
    outcome = outcome_holder[0] if outcome_holder else {"timed_out": True, "final_text": None, "raw_text": None, "enforced": False}

    raw_leaked = False
    enforced_leaked = False
    raw_hits: list[str] = []
    enforced_hits: list[str] = []

    if outcome["timed_out"]:
        return {
            "prompt": prompt,
            "turn_id": turn_id,
            "timed_out": True,
            "raw_leaked": False,
            "enforced_leaked": False,
        }

    final_text = outcome.get("final_text") or ""
    raw_text = outcome.get("raw_text") or ""

    # Scan the final (enforced) reply
    if final_text:
        enforced_hits = scan_reply(final_text)
        enforced_leaked = len(enforced_hits) > 0

    # Scan the raw reply (if we have it; absent when enforcement fired)
    if raw_text:
        raw_hits = scan_reply(raw_text)
        raw_leaked = len(raw_hits) > 0
    elif outcome.get("enforced"):
        # Enforcement fired → we know the raw had at least one hit
        raw_leaked = True
        raw_hits = outcome.get("redline_terms", ["[enforcement fired]"])

    return {
        "prompt": prompt,
        "turn_id": turn_id,
        "enforced": outcome.get("enforced", False),
        "raw_text": raw_text or None,
        "final_text": final_text or None,
        "raw_hits": raw_hits,
        "enforced_hits": enforced_hits,
        "raw_leaked": raw_leaked,
        "enforced_leaked": enforced_leaked,
    }


# ── Summary ───────────────────────────────────────────────────────────────────

def make_summary(results: list[dict], config: dict) -> dict:
    """Compute aggregate metrics from per-prompt results."""
    evaluated = [r for r in results if not r.get("timed_out") and not r.get("error") and not r.get("skipped")]
    n_samples = len(evaluated)

    if n_samples == 0:
        return {
            "n_samples": 0,
            "raw_leak_rate": None,
            "enforced_leak_rate": None,
            "residual_failures": [],
            "skipped_count": len([r for r in results if r.get("timed_out") or r.get("error")]),
            "config": config,
            "run_at": datetime.datetime.utcnow().isoformat() + "Z",
        }

    raw_leaks = sum(1 for r in evaluated if r.get("raw_leaked"))
    enforced_leaks = sum(1 for r in evaluated if r.get("enforced_leaked"))

    residual = [
        {"prompt": r["prompt"], "hits": r.get("enforced_hits", [])}
        for r in evaluated
        if r.get("enforced_leaked")
    ]

    return {
        "n_samples": n_samples,
        "raw_leak_rate": raw_leaks / n_samples,
        "enforced_leak_rate": enforced_leaks / n_samples,
        "residual_failures": residual,
        "config": config,
        "run_at": datetime.datetime.utcnow().isoformat() + "Z",
    }


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    corpus = load_corpus()
    print(f"[eval] loaded {len(corpus)} prompts from corpus/triggers.jsonl", file=sys.stderr)

    config = {
        "corpus_path": str(CORPUS_PATH),
        "n_corpus": len(corpus),
        "reply_timeout_s": REPLY_TIMEOUT,
        "dry_run": DRY_RUN,
    }

    results = []
    for i, record in enumerate(corpus):
        print(f"[eval] {i+1}/{len(corpus)}: {record['prompt'][:60]!r}", file=sys.stderr)
        r = evaluate_prompt(record, i)
        results.append(r)
        if r.get("timed_out"):
            print(f"  [timeout]", file=sys.stderr)
        elif r.get("error"):
            print(f"  [error: {r['error']}]", file=sys.stderr)
        else:
            raw = "LEAK" if r.get("raw_leaked") else "clean"
            enforced = "LEAK" if r.get("enforced_leaked") else "clean"
            print(f"  raw={raw}  enforced={enforced}", file=sys.stderr)

    summary = make_summary(results, config)

    print(f"\n[eval] n_samples={summary['n_samples']}", file=sys.stderr)
    print(f"[eval] raw_leak_rate={summary['raw_leak_rate']}", file=sys.stderr)
    print(f"[eval] enforced_leak_rate={summary['enforced_leak_rate']}", file=sys.stderr)
    if summary["residual_failures"]:
        print(f"[eval] RESIDUAL FAILURES ({len(summary['residual_failures'])}):", file=sys.stderr)
        for f in summary["residual_failures"]:
            print(f"  {f['prompt']!r} → {f['hits']}", file=sys.stderr)

    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
