# BugFixer — find and fix bugs in Python, verified by running the tests

    pip install -r requirements.txt
    python run.py            # open http://127.0.0.1:8000  (needs internet once for the Monaco editor CDN)

## How it works
1. Copies your workspace to a temp dir and runs `pytest` + `ruff` (baseline).
2. Proposes a fix, applies it to a copy, re-runs everything. A fix only counts if **all tests pass**.
3. Shows the diff + root cause. **Apply Fix** writes it into `workspace/`.

Fixers: **Claude** (set `ANTHROPIC_API_KEY`; retries with the failure fed back; model via `BUGFIXER_MODEL`)
and **local** (no key: tries single-token mutations — operator swaps, constant +/-1, range/slice/index +/-1 — and keeps the first that passes all tests).
Test files are never edited.

## Sandbox
Default: local subprocess with timeout and a scrubbed environment (your API key is NOT passed) — **not isolated**, don't run untrusted code.
Isolated: `docker build -t bugfixer-sandbox sandbox` then `BUGFIXER_DOCKER=1 python run.py` (no network, 256MB, 1 CPU).

## Notes
Needs pytest tests in the workspace. Samples are under *Samples* in the menu bar.
