# Quickstart Validation: Usable End-to-End Interview UI

Run from the repository root after implementation.

## 1. Launch

```bash
./run.sh
```

Then open `http://localhost:7860/setup`.

## 2. Automated tests

```bash
PYTHONPATH=. .venv/bin/python -m pytest tests/test_voxeval.py -q
PYTHONPATH=. .venv/bin/python scripts/verify.py
```

## 3. Browser end-to-end smoke

Requires `agent-browser` and Chrome/Chromium and a running server:

```bash
PYTHONPATH=. .venv/bin/python scripts/ui_smoke.py
```

Expected: real `/setup` form submission, rubric review, WebRTC connect, transcript turn, call end, scorecard generated.

## 4. Manual walkthrough

1. `/setup`: fill candidate and role, submit; confirm the rubric review lists all questions and expected concepts.
2. From review, open the interview room; allow the mic; press **Join interview**; confirm connection state, timer, progress and transcript.
3. Force a disconnect (network or device); confirm a retry action appears and works.
4. Press **End interview**; wait for **Scorecard ready** and open the scorecard.
5. Download JSON and Markdown; confirm `/sessions` and `/observe` show the session with consistent styling.
