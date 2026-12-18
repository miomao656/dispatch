---
name: test
description: Run the dispatch test suite with coverage and report the numbers.
---
Run `python -m pytest` from the repo root (add `.venv/bin/` if that is how the environment is set up).

Report: pass/fail count, total coverage %, and the failing test names with the assertion if anything is red.
Do not change production code to make a test pass; fix the defect or the test's mistaken assumption.
