# Test Task

## Variables

### prompt

{{prompt}}

### previous_envelope

{{previous_envelope}}

### context_handoff_dir

{{context_handoff_dir}}

## Task

Four kinds of send arrive here. Tell them apart by `previous_envelope`:

**Write** — `previous_envelope` is the test plan (`TestPlanOutput`). Read `<context_handoff_dir>/test_plan.md` — the approved plan, possibly edited by the engineer — and write every case it lists, in the files it names, all inside the tests folder named in `prompt`. Do not change the file under test.

**Triage** — `previous_envelope` has `"passed": false` and `failures`: the project's test command ran your tests and they failed. The output in `failures` is verbatim; the full log is in its `artifacts`. Triage each failure as your instructions say: repair the tests that are wrong, report the bugs that are real, change nothing else.

**Strengthen** — `previous_envelope` has `survivors`: your tests pass, but they ALSO passed when the file under test was deliberately broken in each way listed (`original` vs `mutated` line). For each survivor, add or sharpen a test that passes on the real code and fails on the mutated line. If a change truly cannot alter behaviour (for example `x * 1` -> `x / 1`), list it in `equivalent_mutants` with the reason instead — the engineer reads every claim. Do not change the file under test, and keep every test you already have passing.

**Repair** — `previous_envelope` has `rulings` with `"verdict": "test_wrong"`: an independent arbiter ruled these tests wrong. Read each `reasoning`, fix the test so it checks what the code is meant to do, and remove the test from `suspected_bugs`. Change nothing else.

Then emit your `Report` JSON.

## Report

Respond with ONLY valid JSON matching `TesterOutput` — no prose before or after:

```json
{
  "status": "success",
  "summary": "<one sentence: what you wrote, or what you repaired and what you reported>",
  "test_files": ["tests/test_calc.py"],
  "changed_files": ["tests/test_calc.py"],
  "cases": ["test_add_two_numbers", "test_divide_by_zero_raises"],
  "fixed": ["test_add_two_numbers expected 5 for add(2, 2); corrected to 4"],
  "suspected_bugs": [
    {
      "test": "tests/test_calc.py::test_divide_by_zero_raises",
      "observed": "divide(1, 0) returns 0",
      "expected": "raises ZeroDivisionError, as its docstring says",
      "evidence": "src/calc.py:12 — 'Raises ZeroDivisionError when b is 0'"
    }
  ],
  "equivalent_mutants": [
    {"id": "L7:C14 * -> /", "reason": "multiplies by 1, so dividing by 1 gives the same result"}
  ],
  "artifacts": [],
  "commit_message": "<imperative one-line git subject for adding these tests>",
  "notes_for_next_agent": ""
}
```

- `test_files`: EVERY test file this workflow has written so far, not just this send's. The next test run runs exactly these.
- `changed_files`: only what THIS send changed. Empty when every failure is a suspected bug — that ends the loop.
- `suspected_bugs`: the full CURRENT list, every test still failing because of the code. Not only the new ones.
- `equivalent_mutants`: only on a Strengthen send, only for survivors you were sent, each with a reason. Empty otherwise.
- `status` is `success` when you did your job, even if bugs remain: finding them is the job.
