"""The bounded loops both testing ADWs share: test -> triage, and mutate -> strengthen.

adw_test_write runs them after writing tests; adw_test_fix runs them after the
builder fixed the code those tests caught. Same loops, same phase names, same
bounds, so a session reads the same in the trace whichever ADW produced it.
The ADW scripts keep the sequencing that differs between them.
"""

from __future__ import annotations

from . import gates, mutation, quality, testing
from .data_types import AgentCall, PhaseParams, QualityResult, TargetSnapshot, TesterOutput

MAX_FIX_LOOPS = 3
MAX_STRENGTHEN_ROUNDS = 2


class TestRounds:
    """Phase counters and the tester's latest envelope, across every loop of one run."""

    __test__ = False

    def __init__(self, run, prompt: str, snap: TargetSnapshot, tester: TesterOutput | None = None):
        self.run = run
        self.prompt = prompt
        self.snap = snap                # the file under test as it must stay during tester phases
        self.tester = tester
        self.counts: dict[str, int] = {}
        self.equivalents: dict[str, str] = {}

    def name(self, kind: str) -> str:
        """`test_1`, `test_2`, ... unique across every loop of the run."""
        self.counts[kind] = self.counts.get(kind, 0) + 1
        return f"{kind}_{self.counts[kind]}"

    def tester_call(self, ph, previous, extra_gates=()) -> TesterOutput:
        self.tester = ph.call(AgentCall(output_type=TesterOutput, prompt=self.prompt, previous=previous,
                                        gates=[*extra_gates, testing.tests_declared,
                                               gates.diff_matches_claims]))
        testing.guard_target(self.run, self.snap)
        return self.tester

    def test(self, whole_suite: bool = False) -> QualityResult:
        """One test phase: the tester's files, and with `whole_suite` everything else too."""
        with self.run.phase(PhaseParams(
                name=self.name("test"), kind="code", owner="quality",
                description=("Run the new tests, then the whole suite, with the project's own "
                             "test command" if whole_suite else
                             "Run only the tests this workflow wrote, with the project's own "
                             "test command"))) as ph:
            result = (quality.run_tests_and_suite(self.run, self.tester.test_files) if whole_suite
                      else quality.run_tests(self.run, self.tester.test_files))
            ph.log(passed=result.passed,
                   command=" · ".join(c.command for c in result.checks),
                   artifacts=", ".join(result.artifacts))
        return result

    def test_and_triage(self, whole_suite: bool = False) -> tuple[QualityResult, bool]:
        """Run the tests; route failures to the tester's triage. Returns (result, exhausted).

        Same shape as every fix loop: the suite runs once more than the tester
        repairs, so the last repair is always checked. Ends early when a triage
        round changes nothing — every remaining failure is a suspected bug.
        """
        for i in range(1, MAX_FIX_LOOPS + 2):
            result = self.test(whole_suite)
            if result.passed:
                return result, False
            if i > MAX_FIX_LOOPS:
                return result, True
            with self.run.phase(PhaseParams(
                    name=self.name("triage"), kind="agent", owner="tester", retries=1,
                    description="Sort each failure into a test mistake to repair or a real bug "
                                "to report, never editing the code")) as ph:
                self.tester_call(ph, quality.as_envelope(result, "tests"),
                                 [testing.failures_accounted_for])
                ph.log(repaired=len(self.tester.changed_files),
                       suspected_bugs=len(self.tester.suspected_bugs))
            if not self.tester.changed_files:
                return result, False
        return result, True

    def mutation_rounds(self, result: QualityResult, whole_suite: bool = False):
        """Mutate the file under test until the tests catch every break, bounded.

        Returns (result, survivors, checked, exhausted): the last test result,
        the breaks no test caught and the tester did not show equivalent, the
        last mutation result (None if the suite was never green), and whether
        a red re-test ran out of repairs.
        """
        checked, survivors, exhausted = None, [], False
        target = self.snap.path
        for r in range(1, MAX_STRENGTHEN_ROUNDS + 2):
            if not result.passed:
                break                  # a red suite says nothing about mutants
            with self.run.phase(PhaseParams(
                    name=f"mutate_{self.counts.get('mutate', 0) + 1}", kind="code", owner="quality",
                    description="Break the file under test on purpose, one small change at a "
                                "time, and check the tests notice")) as ph:
                self.counts["mutate"] = self.counts.get("mutate", 0) + 1
                baseline = result.checks[0].duration_seconds if result.checks else 1.0
                checked = mutation.check(self.run, target, self.tester.test_files, baseline)
                testing.guard_target(self.run, self.snap)
                survivors = testing.unexplained(checked, self.equivalents)
                ph.log(mutants=len(checked.mutants), killed=checked.killed,
                       survived=len(checked.survivors), unexplained=len(survivors),
                       note=checked.note or "-")
            if not survivors or r > MAX_STRENGTHEN_ROUNDS:
                break
            with self.run.phase(PhaseParams(
                    name=self.name("strengthen"), kind="agent", owner="tester", retries=1,
                    description="Add or sharpen tests so each break the suite missed fails, "
                                "or show the break cannot change behaviour")) as ph:
                self.tester_call(ph, testing.mutation_envelope(checked, survivors),
                                 [testing.survivors_accounted_for([m.id for m in survivors])])
                self.equivalents.update({e.id: e.reason for e in self.tester.equivalent_mutants})
                survivors = testing.unexplained(checked, self.equivalents)
                ph.log(changed=len(self.tester.changed_files),
                       equivalent=len(self.tester.equivalent_mutants))
            if not self.tester.changed_files:
                break                  # every survivor was answered with an equivalence claim
            result, exhausted = self.test_and_triage(whole_suite)
        return result, survivors, checked, exhausted
