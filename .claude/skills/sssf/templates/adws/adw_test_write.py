#!/usr/bin/env -S uv run
# /// script
# dependencies = ["pydantic", "python-dotenv", "pyyaml", "rich"]
# ///
"""ADW Test Write — write the approved tests, prove they can fail, repair the TESTS, report real bugs.

Usage:
    uv run adws/adw_test_write.py --adw-id <id from adw_test_plan> [--config adws/adw_sssf_config/sssf.config.yaml]

Phases: engineer(approve) -> tester(write) -> code(test) [-> tester(triage) -> code(test) ... bounded]
        -> code(mutate) [-> tester(strengthen) -> code(test) ... -> code(mutate), bounded]
        -> git(commit) when green and every mutant is caught · code(report) otherwise

Step two of two. Running this IS the approval: it joins the session
adw_test_plan created and follows `context_handoff/test_plan.md` as it stands
now, including any edits the engineer made.

The tester may write only inside the tests folder named at planning time (its
`writes:` is narrowed to that folder for this run), tests that existed before
the session are frozen, and the file under test is restored and the phase
failed if anything changes it. A red run goes back to the tester for triage,
failure by failure:

  * the TEST is wrong (bad expectation, wrong import, typo) -> it repairs the test;
  * the CODE is wrong -> it reports a suspected bug and leaves the test failing.

The triage loop ends when the suite is green, when a round changes nothing
(every remaining failure is a suspected bug), or after MAX_FIX_LOOPS repairs.

Green is not the end. A suite that passes might pass against anything, so the
mutate phase breaks the file under test on purpose, one small change at a time,
and runs the tests against each broken copy (adw_modules/mutation.py). A break
the tests do not notice — a surviving mutant — goes back to the tester, which
adds or sharpens a test for it or shows it cannot change behaviour (an
equivalent mutant). Bounded by MAX_STRENGTHEN_ROUNDS.

Only tests that pass AND catch every mutant (equivalents aside) are committed.
Otherwise nothing is committed, the run exits 1, and the reason is written to
`context_handoff/suspected_bugs.md` (red) or `surviving_mutants.md` (weak).
"""

import argparse
import sys

from adw_modules import agents, quality, session, testing
from adw_modules.data_types import PhaseParams
from adw_modules.testing_loops import MAX_FIX_LOOPS, TestRounds

REQUIRED_AGENTS = ["tester"]


def main(adw_id: str, config: str = "adws/adw_sssf_config/sssf.config.yaml") -> int:
    cfg = agents.load_config(config)
    agents.validate(cfg, REQUIRED_AGENTS)
    if not quality.test_configured():
        raise SystemExit("the test command in adws/adw_modules/quality.py is still the placeholder "
                         "echo, which passes without running anything. Wire the real one first.")
    approved = testing.approved_plan(cfg, adw_id)     # before joining: a bad id costs nothing
    target, tests_dir = approved.request.target, approved.request.tests_dir
    testing.narrow_tester(cfg, tests_dir)             # the tests folder, and nothing else
    run = session.ensure(cfg, adw_id)
    prompt = testing.request_text(target, tests_dir, approved.request.focus)

    with run.phase(PhaseParams(name="approve", kind="engineer", owner=run.engineer,
                               description="Record which plan the engineer approved, and whether "
                                           "they edited it, before any test is written")) as ph:
        ph.log(input=f"approved test plan for {target}", tests_dir=tests_dir, plan=approved.path,
               sha256=approved.sha256[:12], edited_by_engineer=approved.edited,
               frozen_tests=len(run.frozen_tests))
        snap = testing.snapshot_target(run, target)
        if snap.content is None:
            raise SystemExit(f"the file under test, {target}, no longer exists")
    rounds = TestRounds(run, prompt, snap)

    with run.phase(PhaseParams(name="write", kind="agent", owner="tester", retries=1,
                               description="Write the tests the approved plan lists, inside the "
                                           "tests folder only — the file under test stays untouched")) as ph:
        rounds.tester_call(ph, approved.envelope)

    result, exhausted = rounds.test_and_triage()
    result, survivors, checked, exhausted2 = rounds.mutation_rounds(result)
    exhausted = exhausted or exhausted2
    tester = rounds.tester

    green = result.passed
    strong = green and not survivors
    if strong:
        with run.phase(PhaseParams(name="commit", kind="code", owner="git",
                                   description="Land the tests only once they pass against the "
                                               "untouched code and catch every deliberate break")) as ph:
            ph.commit(tester.commit_message or f"Add tests for {target}")
            if checked is not None:
                ph.log(mutants_caught=f"{checked.killed}/{len(checked.mutants)}",
                       equivalent=", ".join(rounds.equivalents) or "-")
    else:
        with run.phase(PhaseParams(name="report", kind="code", owner="quality",
                                   description="Write down why the tests were not committed: the "
                                               "bugs they found, or the breaks they missed")) as ph:
            if not green:
                report = testing.write_bug_report(run, target, tester, exhausted)
                ph.log(report=str(report), suspected_bugs=len(tester.suspected_bugs), exhausted=exhausted)
            else:
                report = testing.write_mutation_report(run, checked, survivors, rounds.equivalents)
                ph.log(report=str(report), surviving_mutants=len(survivors))

    if not green:
        reason = (f"the tests still failed after {MAX_FIX_LOOPS} repair attempt(s)" if exhausted else
                  f"{len(tester.suspected_bugs)} suspected bug(s) in {target} — see "
                  f"context_handoff/{testing.BUG_REPORT}. Next: uv run adws/adw_test_fix.py "
                  f"--adw-id {run.adw_id}")
    else:
        reason = (f"{len(survivors)} deliberate break(s) of {target} went unnoticed by the tests — "
                  f"see context_handoff/{testing.MUTATION_REPORT}")
    code = run.finish(accepted=strong, reason=reason)
    if not strong:
        name = testing.BUG_REPORT if not green else testing.MUTATION_REPORT
        print(f"\nWhy nothing was committed: {run.context_handoff_dir / name}")
        if not green and not exhausted:
            print(f"To have the bugs ruled on and fixed:  uv run adws/adw_test_fix.py --adw-id {run.adw_id}")
    return code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adw-id", required=True, help="the session adw_test_plan created")
    parser.add_argument("--config", default="adws/adw_sssf_config/sssf.config.yaml")
    args = parser.parse_args()
    sys.exit(main(args.adw_id, args.config))
