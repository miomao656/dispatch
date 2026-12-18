# Testing rules

- Every behaviour change gets a test; every bug fix gets a regression test that fails before the fix.
- The suite must end at **100 % coverage**; `pytest` exits non-zero below 95 % (hard gate).
- Prefer exercising real code paths (Manager, HTTP handler, agent, runner) over mocks; mocks only at process edges.
- Keep tests deterministic: no sleeps over 10 ms, no network, no real docker in unit tests (agent execution is
  tested with an injected runner).
- Name tests after the use case they prove (`test_...`) and point to them from `USE-CASES.md`.
