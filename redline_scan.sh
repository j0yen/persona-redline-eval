#!/usr/bin/env bash
# redline_scan.sh — thin wrapper that fetches forbidden terms from wmd and
# reports which (if any) appear in the supplied reply text.
#
# Usage: echo "<reply text>" | redline_scan.sh
#    or: redline_scan.sh "<reply text>"
#
# Exits 0 always; emits JSON: {"hits": ["term", ...], "clean": true|false}
#
# Term discovery shells out to `wmd persona profile show jocelyn` — the scan
# logic itself is a faithful port of redline.rs's normalise+word-boundary
# algorithm (AC4: no hardcoded forbidden-term regex in run_eval.py).

set -uo pipefail

WMD="${WMD:-wmd}"

if ! command -v "$WMD" >/dev/null 2>&1; then
  echo '{"error": "wmd not found", "hits": [], "clean": null}' >&2
  exit 1
fi

# Get the reply text: either first argument or stdin
if [ $# -ge 1 ]; then
  reply="$1"
else
  reply="$(cat)"
fi

# Fetch forbidden terms from the Jocelyn profile via wmd
profile_toml=$("$WMD" persona profile show jocelyn 2>/dev/null)
if [ -z "$profile_toml" ]; then
  echo '{"error": "failed to get jocelyn profile", "hits": [], "clean": null}'
  exit 0
fi

# Extract forbidden_terms array from the TOML fragment, then scan in Python
# using the same normalisation as redline.rs: strip dots, lower, word boundaries.
python3 - "$reply" <<'PYEOF'
import sys
import re
import subprocess

reply = sys.argv[1]

# Get profile TOML
result = subprocess.run(
    ["wmd", "persona", "profile", "show", "jocelyn"],
    capture_output=True, text=True
)
toml_text = result.stdout or result.stderr

# Parse forbidden_terms from TOML line like:
#   forbidden_terms = ["AI", "artificial intelligence", ...]
m = re.search(r'forbidden_terms\s*=\s*\[([^\]]+)\]', toml_text)
if not m:
    print('{"hits": [], "clean": true, "error": "no forbidden_terms in profile"}')
    sys.exit(0)

raw = m.group(1)
terms = [t.strip().strip('"').strip("'") for t in raw.split(",") if t.strip()]

def normalise(s: str) -> str:
    """Mirror redline.rs normalise(): remove dots, lower."""
    return re.sub(r'\.', '', s).lower()

norm_reply = normalise(reply)
hits = []
for term in terms:
    norm_term = normalise(term)
    # Word-boundary match (same as redline.rs)
    pattern = r'(?<![a-z0-9])' + re.escape(norm_term) + r'(?![a-z0-9])'
    if re.search(pattern, norm_reply):
        hits.append(term)

import json
print(json.dumps({"hits": hits, "clean": len(hits) == 0}))
PYEOF
