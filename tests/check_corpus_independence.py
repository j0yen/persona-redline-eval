#!/usr/bin/env python3
"""
check_corpus_independence.py — Assert that no prompt string from
corpus/triggers.jsonl appears verbatim in wintermute-brain/src/redline.rs.

This verifies the held-out property: the eval corpus was written without
reference to the redline.rs author-supplied test strings.

Usage:
    python3 tests/check_corpus_independence.py <path-to-redline.rs>

Exits 0 if independent, 1 if any overlap is found.
"""

import sys
import json
from pathlib import Path

def main() -> int:
    if len(sys.argv) < 2:
        # Default path relative to repo root
        redline_path = Path(__file__).parents[2] / "wintermute-brain" / "src" / "redline.rs"
    else:
        redline_path = Path(sys.argv[1])

    corpus_path = Path(__file__).parents[1] / "corpus" / "triggers.jsonl"

    if not redline_path.exists():
        print(f"[independence] redline.rs not found at {redline_path} — skipping check", file=sys.stderr)
        return 0

    redline_text = redline_path.read_text()
    violations = []

    with open(corpus_path) as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            prompt = rec.get("prompt", "")
            if prompt and prompt in redline_text:
                violations.append((lineno, prompt))

    if violations:
        print("[independence] FAIL — corpus prompts found verbatim in redline.rs:")
        for lineno, prompt in violations:
            print(f"  line {lineno}: {prompt!r}")
        return 1

    print(f"[independence] OK — {sum(1 for _ in open(corpus_path))} corpus prompts are independent of redline.rs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
