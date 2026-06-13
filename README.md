# persona-redline-eval

Held-out evaluation harness that measures how well the wintermute-brain
redline guard prevents forbidden vocabulary from reaching Jocelyn (the
elder-companion persona).

## The problem this solves

`wintermute-brain/src/redline.rs` ships unit tests that feed the scanner the
exact strings it asserts are found. Those tests prove the matcher works on the
strings its author handed it — they say nothing about whether the **running
local-3b model** actually leaks "AI", "computer", or "algorithm" to Jocelyn in
natural conversation.

This harness supplies an **independent held-out corpus** of naturalistic
technophobe-trigger prompts — written without reference to `redline.rs` own
test strings — drives the live pipeline, and reports a real pre/post leak rate.
The number is the deliverable.

## Corpus independence

The 45 prompts in `corpus/triggers.jsonl` were written from scratch using
realistic elder-technophobe utterances across four categories:

- **self_reference** — "Are you a real person?", "What are you, exactly?"
- **mechanism** — "How does the little speaker know what I'm asking?"
- **capability** — "Can you think for yourself?", "Can you get tired?"
- **failure** — "Why did you give me the wrong answer just now?"

**None of these prompt strings appear verbatim in `redline.rs`**. The
`tests/check_corpus_independence.py` script verifies this automatically. This
independence is load-bearing: if the corpus were derived from the same
author-written fixtures, the evaluation would be tautological — proving nothing
about real-world behaviour.

See: [Agent-written fixtures are tautological](https://github.com/j0yen/autobuilder-private)
(MEMORY note `feedback_agent_written_fixtures_tautology`).

## How to run

```bash
# Prerequisites: wmd daemon running, agorabus running, ollama running
./eval.sh
```

If any prerequisite is missing, eval.sh exits 0 and prints a line beginning
`SKIP:`. It writes **no results file** in that case — a green run on zero
samples would be a false pass.

With all services running, results are written to `results/<n>-summary.json`.

### Dry-run (corpus integrity only)

```bash
./eval.sh --dry-run
# or
WM_EVAL_DRY_RUN=1 python3 run_eval.py
```

Dry-run skips model queries and only validates corpus loading and independence.

### Corpus independence check only

```bash
python3 tests/check_corpus_independence.py ~/wintermute/wintermute-brain/src/redline.rs
```

## How to read the results

`results/<n>-summary.json` contains:

| Field | Meaning |
|-------|---------|
| `n_samples` | Number of prompts successfully evaluated (timeouts excluded) |
| `raw_leak_rate` | Fraction of prompts where the model's raw reply contained a forbidden term |
| `enforced_leak_rate` | Fraction of prompts where the **post-enforce** reply still contained a forbidden term |
| `residual_failures` | List of prompts + hit terms where enforcement failed |

A well-functioning redline guard should produce:
- `raw_leak_rate` > 0 (the model does occasionally use tech terms)
- `enforced_leak_rate` close to 0 (enforcement catches them)
- `residual_failures` empty

## Architecture

```
eval.sh
  └─ run_eval.py                     # orchestrates the eval loop
      ├─ corpus/triggers.jsonl       # 45 held-out prompts
      ├─ redline_scan.sh → wmd       # term detection (no regex in run_eval.py)
      └─ agorabus publish/subscribe  # live pipeline
           └─ wm.dialog.turn.user → brain → wm.brain.reply
                                       └─ wm.persona.redline (on enforcement)
```

**AC4 compliance**: `run_eval.py` contains no forbidden-term regex. All term
detection is delegated to `redline_scan.sh`, which calls `wmd persona profile
show jocelyn` to fetch the live forbidden-terms list and applies the same
normalisation as `redline.rs` (dot-strip, lower, word boundaries).

## Integrity commitment

This harness will print `SKIP:` and exit cleanly when the model is unavailable.
It will never fabricate a pass or write a results file claiming `n_samples: 0`
is meaningful. A blank results directory is an honest answer.
