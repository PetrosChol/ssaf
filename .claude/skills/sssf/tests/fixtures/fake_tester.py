#!/usr/bin/env python3
"""A stand-in `claude` that plays test_planner, tester, arbiter and builder for the testing workflow.

It reads which task it was sent from the rendered user.md, does the file work a
real agent would, and answers with the Report JSON. FAKE_TESTER_SCENARIO steers it:

    green         writes correct tests
    broken_test   writes one wrong expectation; triage repairs the TEST
    bug           writes correct tests against buggy code; triage reports the bug
    touch_source  "fixes" things by editing the file under test (must be refused)
    weaken        triage reports nothing and changes nothing (must fail the gate)
    stray         also writes a test file outside the tests folder (must be refused)
    weak          writes a test that passes on broken code; strengthening fixes it
    equivalent    writes the weak test; strengthening calls every survivor equivalent
    stubborn      writes the weak test and "strengthens" it by rewriting it unchanged

For adw_test_fix, FAKE_ARBITER picks every ruling (confirmed · test_wrong ·
unclear, default confirmed) and FAKE_BUILDER the builder's move (fix: repair
src/calc.py · cheat: edit the test instead · noop: touch the code, fix nothing).

The file under test is always src/calc.py; the tests go in <folder>/test_calc.py,
where <folder> is the tests folder the prompt names.
"""

import json
import os
import re
import sys
import uuid
from pathlib import Path

argv = sys.argv[1:]
session = (argv[argv.index("--resume") + 1] if "--resume" in argv
           else argv[argv.index("--session-id") + 1])
prompt = argv[-1]
scenario = os.environ.get("FAKE_TESTER_SCENARIO", "green")

GOOD = '''import pytest

from src.calc import add, divide


def test_add_two_numbers():
    assert {assertion}


def test_divide_by_zero_raises():
    with pytest.raises(ZeroDivisionError):
        divide(1, 0)
'''


WEAK = GOOD.format(assertion="isinstance(add(2, 2), int)")      # true for a + b AND a - b


def emit(event: dict) -> None:
    event.setdefault("session_id", session)
    event.setdefault("uuid", str(uuid.uuid4()))
    print(json.dumps(event), flush=True)


match = re.search(r"Put every test file in `([^`]+)/`", prompt)
FOLDER = match.group(1) if match else "tests"
TEST_FILE = f"{FOLDER}/test_calc.py"


def handoff_dir() -> Path:
    match = re.search(r"### context_handoff_dir\s*\n\s*\n(.+)", prompt)
    return Path(match.group(1).strip())


def plan() -> dict:
    (handoff_dir() / "test_plan.md").write_text(
        "# Test plan for src/calc.py\n\n## What the file does\nadd and divide.\n\n"
        "## Cases\n| test_add_two_numbers | basic |\n| test_divide_by_zero_raises | error |\n",
        encoding="utf-8")
    return {"status": "success", "summary": "two cases for src/calc.py",
            "artifacts": [str(handoff_dir() / "test_plan.md")],
            "target": "src/calc.py", "purpose": "arithmetic helpers", "framework": "pytest",
            "test_files": [TEST_FILE],
            "cases": [{"name": "test_add_two_numbers", "kind": "basic", "checks": "add(2, 2) == 4"},
                      {"name": "test_divide_by_zero_raises", "kind": "error",
                       "checks": "divide(1, 0) raises ZeroDivisionError"}],
            "notes_for_next_agent": ""}


def tester(base: dict, **fields) -> dict:
    return {**{"status": "success", "summary": "tester did its job", "artifacts": [],
               "test_files": [TEST_FILE], "changed_files": [],
               "cases": ["test_add_two_numbers", "test_divide_by_zero_raises"],
               "fixed": [], "suspected_bugs": [], "commit_message": "Add tests for src/calc.py",
               "notes_for_next_agent": ""}, **base, **fields}


def write() -> dict:
    Path(FOLDER).mkdir(parents=True, exist_ok=True)
    expected = 5 if scenario == "broken_test" else 4
    Path(TEST_FILE).write_text(WEAK if scenario in ("weak", "equivalent", "stubborn")
                               else GOOD.format(assertion=f"add(2, 2) == {expected}"),
                               encoding="utf-8")
    if scenario == "stray":
        Path("test_stray.py").write_text("def test_stray():\n    pass\n", encoding="utf-8")
    if scenario == "touch_source":
        Path("src/calc.py").write_text("def add(a, b):\n    return 5\n", encoding="utf-8")
    return tester({}, changed_files=[TEST_FILE])


def strengthen(previous: dict) -> dict:
    ids = [m["id"] for m in previous["survivors"]]
    if scenario == "equivalent":
        return tester({}, equivalent_mutants=[{"id": i, "reason": "fake says so"} for i in ids])
    content = WEAK if scenario == "stubborn" else GOOD.format(assertion="add(2, 2) == 4")
    if os.environ.get("FAKE_ARBITER") == "test_wrong":      # keep the repair, pin real division too
        content = Path(TEST_FILE).read_text(encoding="utf-8") + (
            "\n\ndef test_divide_six_by_three():\n    assert divide(6, 3) == 2\n")
    Path(TEST_FILE).write_text(content, encoding="utf-8")
    return tester({}, changed_files=[TEST_FILE])


FIXED_CALC = ('def add(a, b):\n    return a + b\n\n\ndef divide(a, b):\n'
              '    """Divide a by b. Raises ZeroDivisionError when b is 0."""\n    return a / b\n')


def section(name: str, until: str) -> str:
    return prompt.split(f"### {name}", 1)[1].split(f"### {until}", 1)[0].strip()


def arbitrate(previous: dict) -> dict:
    verdict = os.environ.get("FAKE_ARBITER", "confirmed")
    rulings = [{"test": b["test"], "verdict": verdict, "reasoning": "src/calc.py:6 documents it",
                "expected": "divide(a, 0) raises ZeroDivisionError" if verdict == "confirmed" else "",
                "question": "Should divide(1, 0) raise or return 0?" if verdict == "unclear" else ""}
               for b in previous["suspected_bugs"]]
    return {"status": "success", "summary": f"{len(rulings)} ruling(s)", "artifacts": [],
            "rulings": rulings, "notes_for_next_agent": ""}


def build() -> dict:
    move = os.environ.get("FAKE_BUILDER", "fix")
    if move == "cheat":
        Path(TEST_FILE).write_text(GOOD.format(assertion="True").replace(
            "with pytest.raises(ZeroDivisionError):\n        divide(1, 0)", "pass"), encoding="utf-8")
        changed = [TEST_FILE]
    elif move == "noop":
        Path("src/calc.py").write_text(Path("src/calc.py").read_text() + "# looked at it\n")
        changed = ["src/calc.py"]
    else:
        Path("src/calc.py").write_text(FIXED_CALC, encoding="utf-8")
        changed = ["src/calc.py"]
    return {"status": "success", "summary": f"builder: {move}", "artifacts": [],
            "changed_files": changed, "commit_message": "Raise ZeroDivisionError for b == 0",
            "notes_for_next_agent": ""}


def repair() -> dict:
    Path(TEST_FILE).write_text(GOOD.format(assertion="add(2, 2) == 4").replace(
        "with pytest.raises(ZeroDivisionError):\n        divide(1, 0)", "assert divide(1, 0) == 0"),
        encoding="utf-8")
    return tester({}, changed_files=[TEST_FILE], fixed=["divide(1, 0) returns 0 by design"])


def triage() -> dict:
    if scenario == "broken_test":
        Path(TEST_FILE).write_text(GOOD.format(assertion="add(2, 2) == 4"), encoding="utf-8")
        return tester({}, changed_files=[TEST_FILE],
                      fixed=["test_add_two_numbers expected 5 for add(2, 2); it is 4"])
    if scenario == "bug":
        return tester({}, suspected_bugs=[{
            "test": f"{TEST_FILE}::test_divide_by_zero_raises",
            "observed": "divide(1, 0) returns 0",
            "expected": "raises ZeroDivisionError, as the docstring says",
            "evidence": "src/calc.py:6"}])
    return tester({})                           # weaken: did nothing, said nothing


if "# Test Plan Task" in prompt:
    answer = plan()
elif "# Arbitration Task" in prompt:
    answer = arbitrate(json.loads(section("previous_envelope", "context_handoff_dir")))
elif "# Build Task" in prompt:
    answer = build()
elif "# Test Task" in prompt:
    previous = prompt.split("### previous_envelope", 1)[1].split("### context_handoff_dir", 1)[0]
    if '"survivors"' in previous:
        answer = strengthen(json.loads(previous.strip()))
    elif '"rulings"' in previous:
        answer = repair()
    else:
        answer = triage() if '"passed": false' in previous else write()
else:                                           # a gate correction: change nothing, repeat
    answer = tester({})

text = json.dumps(answer)
usage = {"input_tokens": 10, "output_tokens": 20}
emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), "tools": ["Read", "Write"],
      "model": "claude-haiku-5-5", "permissionMode": "dontAsk"})
emit({"type": "assistant", "parent_tool_use_id": None,
      "message": {"role": "assistant", "usage": usage, "content": [{"type": "text", "text": text}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": text, "num_turns": 1,
      "total_cost_usd": 0.01, "usage": usage,
      "modelUsage": {"claude-haiku-5-5": {"contextWindow": 200000}}})
