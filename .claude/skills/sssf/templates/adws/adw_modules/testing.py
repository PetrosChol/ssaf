"""Testing an existing file: the logic behind adw_test_plan and adw_test_write.

The workflow is split in two on purpose. A headless ADW cannot stop and ask, so
the engineer's confirmation is the gap between two runs of the same session:

    adw_test_plan.py <file> <dir>    test_planner analyses the file, proposes tests in <dir>
        (the engineer reads, edits if they like, and approves)
    adw_test_write.py --adw-id <id>  tester writes them; code runs them; failures
                                     go back to the tester, bounded

Three rules make "never touch the original code" a fact rather than a request:

  * the tester may write ONLY inside the tests folder the engineer named — its
    `writes:` is narrowed to that folder for the run (`narrow_tester`), and
    permissions.py rolls back anything else and fails the phase;
  * the file under test is snapshotted before the tester runs and compared
    after every tester phase, so even a target that happens to match a test
    glob cannot be edited (`guard_target`);
  * tests that existed before the session are frozen (permissions.py), so the
    tester adds new test files and never edits the ones already there;
  * a failing test the tester believes is CORRECT is reported as a suspected
    bug and left failing. Rewriting a test until it agrees with the code would
    turn a found bug into a passing test that guarantees the bug stays.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path

from . import agents, permissions
from .data_types import (ApprovedPlan, ArbiterOutput, BugRuling, GateReport, Mutant, MutationOutput,
                         MutationResult, QualityResult, SSSFConfig, TargetSnapshot, TesterOutput,
                         TestPlanOutput, TestRequest)

REQUEST_FILE = "test_request.json"   # target + tests folder, written by code, not by an agent
PLAN_FILE = "test_plan.md"
PLAN_DIGEST = "test_plan.sha256"      # the planner's version, to tell if the engineer edited it
BUG_REPORT = "suspected_bugs.md"
MUTATION_REPORT = "surviving_mutants.md"
RULINGS_FILE = "rulings.json"         # arbiter rulings kept for a re-run, so it is not asked twice
RULINGS_REPORT = "rulings.md"
FIX_REPORT = "fix_report.md"
ARBITER = "arbiter"
VERDICT_WORDS = {"bug": "confirmed", "confirmed": "confirmed", "test": "test_wrong",
                 "test_wrong": "test_wrong"}
PLANNER = "test_planner"
TESTER = "tester"


# ── the file under test ──────────────────────────────────────────────────────

def target_path(arg: str, root: Path | None = None) -> str:
    """The file to test, repo-relative and POSIX, or a SystemExit saying why not."""
    root = (root or Path.cwd()).resolve()
    path = Path(arg)
    path = (path if path.is_absolute() else root / path).resolve()
    if not path.is_file():
        raise SystemExit(f"not a file: {arg}")
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        raise SystemExit(f"{arg} is outside this repo ({root}) — run from the repo root")


def _literal_dir(pattern: str) -> str:
    """The fixed directory part of a path pattern: `adws/adw_*.py` -> `adws/`."""
    head = pattern.split("*", 1)[0].split("?", 1)[0]
    return head if head.endswith("/") else head.rsplit("/", 1)[0] + "/" if "/" in head else ""


def tests_dir_path(arg: str, target: str, cfg: SSSFConfig, root: Path | None = None) -> str:
    """The folder the tests go in, repo-relative, or a SystemExit saying why not.

    It becomes the tester's ENTIRE write permission, so it is refused when that
    would hand over more than test files: the repo root, the folder holding the
    file under test, or anything overlapping the factory's protected paths or
    its runtime (naming a path in `writes` unlocks it even when protected).
    """
    root = (root or Path.cwd()).resolve()
    path = Path(arg)
    path = (path if path.is_absolute() else root / path).resolve()
    if path.exists() and not path.is_dir():
        raise SystemExit(f"tests folder {arg} exists and is not a folder")
    try:
        folder = path.relative_to(root).as_posix()
    except ValueError:
        raise SystemExit(f"tests folder {arg} is outside this repo ({root})")
    if folder in ("", "."):
        raise SystemExit("the tests folder cannot be the repo root — name a folder, e.g. tests")
    prefix = folder + "/"
    if target.startswith(prefix):
        raise SystemExit(f"the tests folder {folder}/ contains the file under test ({target}); "
                         f"the tester may write anything in it, so pick a folder of its own")
    fenced = [*cfg.defaults.protected_files, cfg.defaults.data_dir.rstrip("/") + "/"]
    for pattern in fenced:
        guarded = _literal_dir(pattern)
        if guarded and (guarded.startswith(prefix) or prefix.startswith(guarded)):
            raise SystemExit(f"the tests folder {folder}/ overlaps {pattern}, which the factory "
                             f"protects — pick another folder")
    return folder


def narrow_tester(cfg: SSSFConfig, tests_dir: str) -> None:
    """For this run, the tester may write the tests folder and nothing else."""
    agents.resolve(cfg, TESTER).writes = [tests_dir.rstrip("/") + "/"]


def request_text(target: str, tests_dir: str, focus: str = "") -> str:
    """The request every agent of the workflow sees as {{prompt}}."""
    text = (f"Write tests for the existing file `{target}`. Put every test file in "
            f"`{tests_dir}/` and nowhere else. Do not change `{target}`.")
    return f"{text}\n\nEngineer's focus: {focus.strip()}" if focus.strip() else text


def record_request(run, request: TestRequest) -> None:
    (Path(run.context_handoff_dir) / REQUEST_FILE).write_text(
        request.model_dump_json(indent=2), encoding="utf-8")


def load_request(handoff_dir) -> TestRequest:
    return TestRequest.model_validate_json(
        (Path(handoff_dir) / REQUEST_FILE).read_text(encoding="utf-8-sig"))


def snapshot_target(run, target: str) -> TargetSnapshot:
    path = Path(run.repo_root) / target
    return TargetSnapshot(path=target, content=path.read_bytes() if path.is_file() else None)


def guard_target(run, snap: TargetSnapshot) -> None:
    """Restore the file under test and fail the phase if anything changed it."""
    path = Path(run.repo_root) / snap.path
    now = path.read_bytes() if path.is_file() else None
    if now == snap.content:
        return
    if snap.content is None:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(snap.content)
    raise permissions.PermissionBreach(
        f"the file under test, {snap.path}, was modified during a tester phase — "
        f"restored to its original content. Tests must be fixed in the tests, never in "
        f"the code they test.")


# ── the plan and its approval ────────────────────────────────────────────────

def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def plan_path(run) -> Path:
    return Path(run.context_handoff_dir) / PLAN_FILE


def record_plan(run) -> str:
    """Remember the plan as the planner wrote it; returns its digest."""
    digest = _digest(plan_path(run))
    (Path(run.context_handoff_dir) / PLAN_DIGEST).write_text(digest + "\n", encoding="utf-8")
    return digest


def approved_plan(cfg: SSSFConfig, adw_id: str) -> ApprovedPlan:
    """Load the plan of session `adw_id`, or a SystemExit before anything starts.

    Checked BEFORE the session is joined: `session.ensure` creates a session
    that does not exist, and a mistyped id should cost nothing, not leave an
    empty session in the trace.
    """
    session = Path(cfg.defaults.data_dir) / "sessions" / adw_id
    plan = session / "context_handoff" / PLAN_FILE
    envelope = session / PLANNER / "envelope.json"
    request = session / "context_handoff" / REQUEST_FILE
    if not (plan.is_file() and envelope.is_file() and request.is_file()):
        raise SystemExit(f"session {adw_id} has no test plan ({plan}). Plan first:\n"
                         f"  uv run adws/adw_test_plan.py <file>")
    parsed = TestPlanOutput.model_validate(json.loads(envelope.read_text(encoding="utf-8-sig")))
    digest = _digest(plan)
    recorded = session / "context_handoff" / PLAN_DIGEST
    original = recorded.read_text(encoding="utf-8").strip() if recorded.is_file() else digest
    return ApprovedPlan(envelope=parsed, request=load_request(request.parent), path=str(plan),
                        sha256=digest, edited=digest != original)


# ── gates ────────────────────────────────────────────────────────────────────

def plan_complete(envelope: TestPlanOutput, run) -> GateReport:
    """The proposal must be something the engineer can approve and the tester can carry out."""
    report = GateReport()
    plan = plan_path(run)
    report.check(str(plan), plan.is_file() and plan.stat().st_size > 0,
                 "written" if plan.is_file() and plan.stat().st_size > 0
                 else f"write the plan to {plan}")
    report.check("cases", bool(envelope.cases),
                 f"{len(envelope.cases)} case(s)" if envelope.cases else "the plan names no test case")
    edge = [c for c in envelope.cases if c.kind in ("edge", "error")]
    report.check("edge cases", bool(edge),
                 f"{len(edge)} edge/error case(s)" if edge
                 else "no case has kind 'edge' or 'error' — plan at least one")
    report.check("test_files", bool(envelope.test_files),
                 ", ".join(envelope.test_files) or "name the test file(s) the tests will live in")
    folder = load_request(run.context_handoff_dir).tests_dir + "/"
    frozen = set(getattr(run, "frozen_tests", ()) or ())
    for path in envelope.test_files:
        ok = path.startswith(folder) and path not in frozen
        report.check(path, ok, f"inside {folder}, a new file" if ok else
                     f"outside the tests folder {folder} — the only place the tester may write"
                     if not path.startswith(folder) else
                     "an existing test — frozen for this session; plan a NEW test file")
    return report


def tests_declared(envelope: TesterOutput, run) -> GateReport:
    """Every test file the tester names must exist and hold something."""
    report = GateReport()
    report.check("test_files", bool(envelope.test_files),
                 f"{len(envelope.test_files)} file(s)" if envelope.test_files
                 else "list every test file this run wrote in test_files")
    folder = load_request(run.context_handoff_dir).tests_dir + "/"
    for name in envelope.test_files:
        path = Path(run.repo_root) / name
        ok = path.is_file() and path.stat().st_size > 0 and name.startswith(folder)
        report.check(name, ok, "exists" if ok else
                     f"not inside the tests folder {folder}" if not name.startswith(folder)
                     else "declared test file is missing or empty")
    return report


def failures_accounted_for(envelope: TesterOutput, run) -> GateReport:
    """After a red run, the tester must either have repaired a test or named a bug.

    Doing neither leaves the suite exactly as red as it was, with no reason
    given — the one outcome that is never acceptable.
    """
    report = GateReport()
    acted = bool(envelope.changed_files or envelope.suspected_bugs)
    report.check("triage", acted,
                 f"{len(envelope.changed_files)} file(s) repaired, "
                 f"{len(envelope.suspected_bugs)} suspected bug(s)" if acted else
                 "the suite failed, but you neither repaired a test nor reported a suspected bug")
    for bug in envelope.suspected_bugs:
        report.check(bug.test, bool(bug.evidence.strip()),
                     "evidence given" if bug.evidence.strip()
                     else "a suspected bug needs evidence: file:line, docstring, or plan entry")
    return report


# ── the outcome ──────────────────────────────────────────────────────────────

def write_bug_report(run, target: str, tester: TesterOutput, exhausted: bool) -> Path:
    """The engineer-facing record of a red suite. Deterministic: rendered from the envelope."""
    lines = [f"# Suspected bugs in `{target}`", "",
             f"Session `{run.adw_id}`. These tests fail, and the tester believes the TESTS are "
             f"right and the code is wrong. They were left failing on purpose and nothing was "
             f"committed. Confirm each one, then fix the code or correct the test.", ""]
    if exhausted:
        lines += ["> The repair loop ran out of attempts, so some failures below may still be "
                  "test mistakes rather than bugs. Read the last test log before trusting this list.", ""]
    for bug in tester.suspected_bugs:
        lines += [f"## `{bug.test}`", "", f"- **Observed:** {bug.observed}",
                  f"- **Expected:** {bug.expected}", f"- **Evidence:** {bug.evidence}", ""]
    if not tester.suspected_bugs:
        lines += ["No suspected bug was named. The failures are unexplained — read the last test log.", ""]
    path = Path(run.context_handoff_dir) / BUG_REPORT
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ── mutation: can the new tests fail? ────────────────────────────────────────

def unexplained(result: MutationResult, equivalents: dict[str, str]) -> list[Mutant]:
    """Survivors the tester has not shown to be equivalent."""
    return [m for m in result.survivors if m.id not in equivalents]


def mutation_envelope(result: MutationResult, survivors: list[Mutant]) -> MutationOutput:
    """Hand the survivors to the tester through the one door every handoff uses."""
    return MutationOutput(
        status="fail", target=result.target, killed=result.killed, total=len(result.mutants),
        survivors=survivors,
        summary=(f"mutation check: {result.killed} of {len(result.mutants)} deliberate breaks in "
                 f"{result.target} were caught; {len(survivors)} went unnoticed"),
        notes_for_next_agent=("Each survivor is a change to the code that every test still passes "
                              "with. Add or sharpen a test that fails on it, or, if the change cannot "
                              "alter behaviour, list it in equivalent_mutants with the reason."))


def survivors_accounted_for(survivor_ids: list[str]):
    """Gate factory: every survivor sent must be answered by a test change or an equivalence claim."""
    def gate(envelope: TesterOutput, run) -> GateReport:
        report = GateReport()
        claimed = {e.id: e.reason for e in envelope.equivalent_mutants}
        changed = bool(envelope.changed_files)
        for mutant_id in survivor_ids:
            reason = claimed.get(mutant_id, "").strip()
            report.check(mutant_id, changed or bool(reason),
                         f"equivalent: {reason}" if reason else "tests changed to catch it"
                         if changed else "neither caught by a new or sharper test nor shown equivalent")
        for mutant_id, reason in claimed.items():
            if mutant_id in survivor_ids and not reason.strip():
                report.check(mutant_id, False, "an equivalence claim needs a reason")
        return report
    gate.__name__ = "survivors_accounted_for"
    return gate


def write_mutation_report(run, result: MutationResult, survivors: list[Mutant],
                          equivalents: dict[str, str]) -> Path:
    """The engineer-facing record of tests that pass even when the code is broken."""
    lines = [f"# Surviving mutants in `{result.target}`", "",
             f"Session `{run.adw_id}`. The new tests pass, but they also pass when the code is "
             f"deliberately broken in the ways below — {result.killed} of {len(result.mutants)} "
             f"breaks were caught. Nothing was committed. Each survivor is behaviour no test pins "
             f"down: add a test for it, or accept it as equivalent.", ""]
    for mutant in survivors:
        lines += [f"## `{mutant.id}`", "", "```diff", f"- {mutant.original}", f"+ {mutant.mutated}",
                  "```", f"Test log with this break: `{mutant.output_artifact}`", ""]
    if equivalents:
        lines += ["## Claimed equivalent by the tester", ""]
        lines += [f"- `{mutant_id}`: {reason}" for mutant_id, reason in equivalents.items()]
        lines.append("")
    path = Path(run.context_handoff_dir) / MUTATION_REPORT
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ── fixing what the tests found (adw_test_fix) ───────────────────────────────

def last_tester(cfg: SSSFConfig, adw_id: str) -> TesterOutput:
    """The tester's last envelope in session `adw_id`: its test files and suspected bugs."""
    path = Path(cfg.defaults.data_dir) / "sessions" / adw_id / TESTER / "envelope.json"
    if not path.is_file():
        raise SystemExit(f"session {adw_id} has no tests yet ({path}). Write them first:\n"
                         f"  uv run adws/adw_test_write.py --adw-id {adw_id}")
    return TesterOutput.model_validate(json.loads(path.read_text(encoding="utf-8-sig")))


def parse_rules(args: list[str]) -> list[BugRuling]:
    """`--rule TEST=bug[:expected behaviour]` or `--rule TEST=test[:why the test is wrong]`.

    The engineer's own rulings. They override the arbiter's and answer its questions.
    """
    rulings = []
    for arg in args:
        test, sep, rest = arg.partition("=")
        word, _, text = rest.partition(":")
        verdict = VERDICT_WORDS.get(word.strip().lower())
        if not (sep and test.strip() and verdict):
            raise SystemExit(f"--rule {arg!r}: expected TEST=bug[:expected behaviour] or "
                             f"TEST=test[:why the test is wrong]")
        rulings.append(BugRuling(test=test.strip(), verdict=verdict, by="engineer",
                                 reasoning=text.strip() or "the engineer's ruling",
                                 expected=text.strip() if verdict == "confirmed" else ""))
    return rulings


def saved_rulings(run) -> dict[str, BugRuling]:
    """The arbiter's settled rulings from an earlier run of this session. Questions are not kept."""
    path = Path(run.context_handoff_dir) / RULINGS_FILE
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    rulings = [BugRuling.model_validate(r) for r in data]
    return {r.test: r for r in rulings if r.verdict != "unclear"}


def save_rulings(run, rulings: list[BugRuling]) -> Path:
    """rulings.json for the next run, rulings.md for the engineer."""
    handoff = Path(run.context_handoff_dir)
    (handoff / RULINGS_FILE).write_text(
        json.dumps([r.model_dump() for r in rulings], indent=2), encoding="utf-8")
    words = {"confirmed": "BUG — fix the code", "test_wrong": "TEST WRONG — fix the test",
             "unclear": "QUESTION FOR YOU"}
    lines = [f"# Rulings on the suspected bugs — session `{run.adw_id}`", ""]
    for r in rulings:
        lines += [f"## `{r.test}`", "", f"- **Ruling:** {words[r.verdict]} (by the {r.by})",
                  f"- **Why:** {r.reasoning}"]
        if r.expected:
            lines.append(f"- **The fix must:** {r.expected}")
        if r.question:
            lines += [f"- **Question:** {r.question}", f"- **Answer with:** "
                      f"`--rule \"{r.test}=bug:<what it should do>\"` or `--rule \"{r.test}=test:<why>\"`"]
        lines.append("")
    path = handoff / RULINGS_REPORT
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def rulings_cover(bug_tests: list[str]):
    """Gate factory: exactly one complete ruling for every suspected bug sent."""
    def gate(envelope: ArbiterOutput, run) -> GateReport:
        report = GateReport()
        by_test: dict[str, list[BugRuling]] = {}
        for r in envelope.rulings:
            by_test.setdefault(r.test, []).append(r)
        for test in bug_tests:
            found = by_test.get(test, [])
            if len(found) != 1:
                report.check(test, False, "no ruling" if not found else f"{len(found)} rulings; give one")
                continue
            r = found[0]
            missing = ("reasoning" if not r.reasoning.strip() else
                       "expected" if r.verdict == "confirmed" and not r.expected.strip() else
                       "question" if r.verdict == "unclear" and not r.question.strip() else "")
            report.check(test, not missing, f"{r.verdict}" if not missing
                         else f"a {r.verdict} ruling needs `{missing}`")
        for test in by_test:
            if test not in bug_tests:
                report.check(test, False, "ruled on a test that was not sent")
        return report
    gate.__name__ = "rulings_cover"
    return gate


def repairs_made(envelope: TesterOutput, run) -> GateReport:
    """A tester sent rulings of `test_wrong` must actually change a test."""
    return GateReport().check("repair", bool(envelope.changed_files),
                              f"{len(envelope.changed_files)} file(s) repaired" if envelope.changed_files
                              else "the arbiter ruled these tests wrong, but no test was changed")


@contextmanager
def frozen_during(run, paths: list[str]):
    """Freeze `paths` too, for as long as the block runs: the builder may not edit the yardstick."""
    added = set(paths) - set(run.frozen_tests)
    run.frozen_tests |= added
    try:
        yield
    finally:
        run.frozen_tests -= added


def fix_request(target: str, test_files: list[str], confirmed: list[BugRuling]) -> str:
    """What the builder is asked: fix these bugs in the code, the tests are right and frozen."""
    bugs = "\n".join(f"- `{r.test}`: {r.expected} ({r.reasoning})" for r in confirmed)
    return (f"Fix the code so these confirmed bugs are gone. They were found by tests written for "
            f"`{target}`; the bug may live in that file or in code it calls.\n\n{bugs}\n\n"
            f"The tests in {', '.join(f'`{t}`' for t in test_files)} are correct and frozen: you cannot "
            f"change them. Make the smallest change that makes them pass without breaking any other "
            f"test in the suite.")


def write_fix_report(run, rulings: list[BugRuling], result: QualityResult | None, note: str) -> Path:
    """Why adw_test_fix committed nothing: the rulings, and what still fails."""
    lines = [f"# Fix not landed — session `{run.adw_id}`", "", note, "",
             f"Rulings: `{RULINGS_REPORT}`.", ""]
    if result is not None and result.failures:
        lines += ["## Still failing", ""] + [f"```\n{f}\n```" for f in result.failures] + [""]
    path = Path(run.context_handoff_dir) / FIX_REPORT
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
