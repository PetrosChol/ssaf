#!/usr/bin/env -S uv run
# /// script
# dependencies = ["pydantic", "python-dotenv", "pyyaml", "rich"]
# ///
"""ADW Test Fix — an independent arbiter rules on each suspected bug; the code is fixed, the tests prove it.

Usage:
    uv run adws/adw_test_fix.py --adw-id <id from adw_test_write> [--rule "TEST=bug:what it should do"] [--rule "TEST=test:why"] [--config ...]

Phases: engineer(request) -> [arbiter(arbitrate)] -> code(rulings)
        -> stop here if any ruling is a question for the engineer
        -> [tester(repair) for tests ruled wrong]
        -> [builder(fix) -> code(test) [-> builder(fix) -> code(test) ... bounded]] for confirmed bugs
        -> code(mutate) [-> tester(strengthen) -> code(test) ... bounded]
        -> git(commit_fix) -> git(commit_tests) · code(report) otherwise

Step three, after adw_test_write left suspected bugs. The tester believes its
failing tests are right and the code is wrong; that is one agent's opinion, so
a SECOND, read-only agent — the arbiter, on its own model — rules on each one:

  * confirmed  -> the builder fixes the code. The new tests are frozen for it,
                  so the only way to green is a real fix; the whole suite runs
                  after every fix, so nothing else may break on the way;
  * test_wrong -> the tester repairs that test, the code is not touched;
  * unclear    -> a product question (404 or 422?). The run stops and asks.
                  Answer with --rule and run it again; settled rulings are
                  kept, so the arbiter is not asked twice.

Green tests are then mutation-checked against the FIXED code, exactly as in
adw_test_write, and land as two commits: the fix, then the tests.
"""

import argparse
import sys

from adw_modules import agents, gates, quality, session, testing
from adw_modules.data_types import AgentCall, ArbiterOutput, BuildOutput, PhaseParams, TesterOutput
from adw_modules.testing_loops import MAX_FIX_LOOPS, TestRounds

REQUIRED_AGENTS = ["arbiter", "tester", "builder"]


def main(adw_id: str, rules: list[str], config: str = "adws/adw_sssf_config/sssf.config.yaml") -> int:
    cfg = agents.load_config(config)
    agents.validate(cfg, REQUIRED_AGENTS)
    if not quality.test_configured():
        raise SystemExit("the test command in adws/adw_modules/quality.py is still the placeholder.")
    approved = testing.approved_plan(cfg, adw_id)     # before joining: a bad id costs nothing
    tester = testing.last_tester(cfg, adw_id)
    if not tester.suspected_bugs:
        raise SystemExit(f"session {adw_id} reported no suspected bugs — nothing to fix")
    engineer_rulings = testing.parse_rules(rules)
    target, tests_dir = approved.request.target, approved.request.tests_dir
    testing.narrow_tester(cfg, tests_dir)
    run = session.ensure(cfg, adw_id)
    prompt = testing.request_text(target, tests_dir, approved.request.focus)
    bugs = [b.test for b in tester.suspected_bugs]

    with run.phase(PhaseParams(name="fix_request", kind="engineer", owner=run.engineer,
                               description="Record which suspected bugs are up for a ruling and "
                                           "any the engineer has already ruled on")) as ph:
        unknown = [r.test for r in engineer_rulings if r.test not in bugs]
        if unknown:
            raise SystemExit(f"--rule names test(s) that are not suspected bugs: {unknown}. "
                             f"The suspected bugs are: {bugs}")
        ph.log(input=f"rule on and fix {len(bugs)} suspected bug(s) in {target}",
               engineer_rulings=len(engineer_rulings))

    rulings = {**testing.saved_rulings(run), **{r.test: r for r in engineer_rulings}}
    pending = [b for b in tester.suspected_bugs if b.test not in rulings]
    if pending:
        with run.phase(PhaseParams(name="arbitrate", kind="agent", owner="arbiter", retries=1,
                                   description="Rule independently on each suspected bug: is the "
                                               "code wrong, the test wrong, or is it a question")) as ph:
            sent = tester.model_copy(update={"suspected_bugs": pending})
            ruled = ph.call(AgentCall(output_type=ArbiterOutput, prompt=prompt, previous=sent,
                                      gates=[testing.rulings_cover([b.test for b in pending])]))
            rulings.update({r.test: r.model_copy(update={"by": "arbiter"}) for r in ruled.rulings})

    ordered = [rulings[b] for b in bugs]
    by_verdict = {v: [r for r in ordered if r.verdict == v] for v in ("confirmed", "test_wrong", "unclear")}
    with run.phase(PhaseParams(name="rulings", kind="code", owner="record",
                               description="Write the rulings down for the engineer and for a re-run, "
                                           "so a settled question is never asked twice")) as ph:
        report = testing.save_rulings(run, ordered)
        ph.log(report=str(report), **{v: len(rs) for v, rs in by_verdict.items()})

    if by_verdict["unclear"]:
        code = run.finish(accepted=False,
                          reason=f"{len(by_verdict['unclear'])} question(s) for the engineer — see "
                                 f"context_handoff/{testing.RULINGS_REPORT}")
        print(f"\nThe arbiter needs your call: {run.context_handoff_dir / testing.RULINGS_REPORT}")
        print(f'Answer and re-run:  uv run adws/adw_test_fix.py --adw-id {adw_id} '
              f'--rule "<test>=bug:<what it should do>"   (or =test:<why the test is wrong>)')
        return code

    rounds = TestRounds(run, prompt, testing.snapshot_target(run, target), tester)
    if by_verdict["test_wrong"]:
        with run.phase(PhaseParams(name="repair", kind="agent", owner="tester", retries=1,
                                   description="Repair the tests the arbiter ruled wrong, leaving the "
                                               "code exactly as it is")) as ph:
            rounds.tester_call(ph, ArbiterOutput(status="success", rulings=by_verdict["test_wrong"],
                                                 summary="these tests are wrong; repair them"),
                               [testing.repairs_made])

    builder = None
    exhausted = False
    if by_verdict["confirmed"]:
        ask = testing.fix_request(target, rounds.tester.test_files, by_verdict["confirmed"])
        previous = ArbiterOutput(status="success", rulings=by_verdict["confirmed"],
                                 summary="confirmed bugs: fix the code")
        with testing.frozen_during(run, rounds.tester.test_files):
            for i in range(1, MAX_FIX_LOOPS + 2):
                with run.phase(PhaseParams(name=f"fix_{i}", kind="agent", owner="builder", retries=1,
                                           description="Fix the code the confirmed bugs live in; the "
                                                       "tests that caught them are frozen")) as ph:
                    builder = ph.call(AgentCall(output_type=BuildOutput, prompt=ask, previous=previous,
                                                gates=[gates.diff_matches_claims]))
                result = rounds.test(whole_suite=True)
                if result.passed:
                    break
                if i > MAX_FIX_LOOPS:
                    exhausted = True
                    break
                previous = quality.as_envelope(result, "tests")
    else:
        result, exhausted = rounds.test_and_triage(whole_suite=True)

    survivors, checked = [], None
    if result.passed:
        rounds.snap = testing.snapshot_target(run, target)     # the FIXED code is the one to keep
        result, survivors, checked, exhausted2 = rounds.mutation_rounds(result, whole_suite=True)
        exhausted = exhausted or exhausted2

    strong = result.passed and not survivors
    tests = rounds.tester.test_files
    if strong:
        if builder is not None:
            with run.phase(PhaseParams(name="commit_fix", kind="code", owner="git",
                                       description="Land the code fix on its own, in the builder's "
                                                   "words, before the tests that prove it")) as ph:
                ph.commit(builder.commit_message or f"Fix bugs in {target} found by its new tests",
                          leave_out=tuple(tests))
        with run.phase(PhaseParams(name="commit_tests", kind="code", owner="git",
                                   description="Land the tests, now green against the fixed code and "
                                               "catching every deliberate break")) as ph:
            ph.commit(rounds.tester.commit_message or f"Add tests for {target}")
            if checked is not None:
                ph.log(mutants_caught=f"{checked.killed}/{len(checked.mutants)}")
        return run.finish(accepted=True)

    with run.phase(PhaseParams(name="report", kind="code", owner="quality",
                               description="Write down why nothing was committed, so the engineer "
                                           "starts from the evidence")) as ph:
        if result.passed:
            report = testing.write_mutation_report(run, checked, survivors, rounds.equivalents)
            reason = f"{len(survivors)} deliberate break(s) of {target} went unnoticed by the tests"
        else:
            note = (f"The suite still fails after {MAX_FIX_LOOPS} fix attempt(s)." if exhausted else
                    "The suite still fails; the tester now reports these as suspected bugs.")
            report = testing.write_fix_report(run, ordered, result, note)
            reason = note
        ph.log(report=str(report))
    code = run.finish(accepted=False, reason=reason)
    print(f"\nWhy nothing was committed: {report}")
    return code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adw-id", required=True, help="the session adw_test_write ran in")
    parser.add_argument("--rule", action="append", default=[],
                        help='your own ruling, repeatable: "TEST=bug:what it should do" or "TEST=test:why"')
    parser.add_argument("--config", default="adws/adw_sssf_config/sssf.config.yaml")
    args = parser.parse_args()
    sys.exit(main(args.adw_id, args.rule, args.config))
