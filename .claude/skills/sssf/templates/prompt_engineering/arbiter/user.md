# Arbitration Task

## Variables

### prompt

{{prompt}}

### previous_envelope

{{previous_envelope}}

### context_handoff_dir

{{context_handoff_dir}}

## Task

`previous_envelope` is the tester's report. Rule on EVERY entry in its `suspected_bugs` — each names a failing test, what the code does (`observed`), what the tester says it should do (`expected`), and its evidence. The test files are in `test_files`; the approved plan is `<context_handoff_dir>/test_plan.md`.

Rule on each one exactly once, then emit your `Report` JSON.

## Report

Respond with ONLY valid JSON matching `ArbiterOutput` — no prose before or after:

```json
{
  "status": "success",
  "summary": "<one sentence: how many confirmed, wrong, unclear>",
  "rulings": [
    {
      "test": "tests/test_calc.py::test_divide_by_zero_raises",
      "verdict": "confirmed",
      "reasoning": "src/calc.py:6 documents ZeroDivisionError for b == 0, but line 8 returns 0",
      "expected": "divide(a, 0) raises ZeroDivisionError",
      "question": ""
    },
    {
      "test": "tests/test_api.py::test_huge_id",
      "verdict": "unclear",
      "reasoning": "a 500 is wrong either way, but nothing says which 4xx the API promises",
      "expected": "",
      "question": "For an id above the int64 limit, should the API answer 404 Not Found or 422 Unprocessable Entity?"
    }
  ],
  "artifacts": [],
  "notes_for_next_agent": ""
}
```

- `test` is copied exactly from the suspected bug it rules on.
- `confirmed` needs `expected`; `unclear` needs `question`; every ruling needs `reasoning`.
