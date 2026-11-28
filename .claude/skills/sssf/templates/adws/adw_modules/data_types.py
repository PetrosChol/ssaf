"""Concrete data types for the SSSF ADW system.

RULE (four-param rule): any function that takes more than 4 parameters takes
ONE of these objects instead. AgentCall and PhaseParams are the pattern.

Every agent call declares a concrete output type — an EnvelopeBase subclass —
that its final JSON response is parsed against. No untyped handoffs.
"""

from __future__ import annotations

from typing import Any, Callable, Literal, Optional, Type

from pydantic import BaseModel, Field, ValidationInfo, field_validator

PhaseKind = Literal["engineer", "agent", "code"]
PhaseStatus = Literal["queued", "running", "success", "fail"]


# ── Phases ────────────────────────────────────────────────────────────────────

class PhaseParams(BaseModel):
    """Everything run.phase() needs. Passed as one object, never loose params."""

    name: str                       # short id, unique within the run: "plan", "build"
    kind: PhaseKind                 # which lane the block renders in
    owner: str                      # engineer's name, "git", or an agent name from config
    description: str                # REQUIRED: what this phase does and why — see below
    retries: int = 0                # agent phases: gate-failure retries via continue

    @field_validator("description")
    @classmethod
    def _description_must_be_earned(cls, value: str, info: ValidationInfo) -> str:
        """A phase name identifies; a description explains. Both are required.

        The description is the only sentence the trace, the console, and the
        phase block in the UI ever show about intent — everything else is ids,
        statuses, and timings. `commit_plan: "Commit the plan"` tells a reader
        nothing they could not already see, so an echo is rejected the same way
        a blank one is. This is a construction-time error on purpose: it fires
        before the phase opens, not after a run is already in the trace.
        """
        text = " ".join(value.split())
        name = str(info.data.get("name", "?"))
        if not text:
            raise ValueError(
                f"phase {name!r}: description is required — one sentence on what this "
                f"phase does and why. It is what the trace and the UI show.")
        if text.rstrip(".").casefold() == name.replace("_", " ").casefold():
            raise ValueError(
                f"phase {name!r}: description {text!r} only restates the phase name — "
                f"say what it does and why instead.")
        return text


class Phase(BaseModel):
    """The persisted phase record — PhaseParams plus lifecycle."""

    phase_id: str
    adw_id: str
    seq: int
    params: PhaseParams
    status: PhaseStatus = "fail"    # success must be earned
    attempt: int = 0
    error: Optional[str] = None
    started_at: Optional[str] = None
    ended_at: Optional[str] = None


# ── Envelopes (agent output types) ───────────────────────────────────────────

class EnvelopeBase(BaseModel):
    """Base of every agent's final JSON response. Output types extend this."""

    status: Literal["success", "fail"]
    summary: str = ""
    artifacts: list[str] = Field(default_factory=list)
    notes_for_next_agent: str = ""


class GenericOutput(EnvelopeBase):
    pass


class PlanOutput(EnvelopeBase):
    # Subject for committing the PLAN — the spec file the planner wrote, not the
    # implementation it describes. Each agent's commit_message covers its own
    # work product, so a chain that commits per step never reuses one agent's
    # words for another agent's diff.
    commit_message: str = ""


class BuildOutput(EnvelopeBase):
    changed_files: list[str] = Field(default_factory=list)
    commit_message: str = ""        # consumed by the git commit phase


class ScoutFinding(BaseModel):
    file: str
    note: str = ""


class ScoutOutput(EnvelopeBase):
    findings: list[ScoutFinding] = Field(default_factory=list)


class ReviewFinding(BaseModel):
    """One thing the request (or plan) asked for, and whether it is there."""

    requirement: str                # the ask, in the requester's words
    met: bool
    evidence: str = ""              # where it lives, or what is missing


class ReviewOutput(EnvelopeBase):
    """Confirmation that what was built is what was asked for — not a test run."""

    approved: bool = False
    findings: list[ReviewFinding] = Field(default_factory=list)
    blocking: list[str] = Field(default_factory=list)   # what must change before approval


class DocumentOutput(EnvelopeBase):
    """Where the write-up of a completed change landed."""

    document_path: str = ""         # the doc in the repo, e.g. app_docs/<adw_id>_<slug>.md
    documented_files: list[str] = Field(default_factory=list)
    commit_message: str = ""


# ── Testing an existing file (adw_test_plan -> engineer approval -> adw_test_write)

class PlannedCase(BaseModel):
    """One test the plan proposes, before any of it is written."""

    name: str                       # what the test will be called
    kind: Literal["basic", "edge", "error"] = "basic"
    checks: str = ""                # the behaviour it pins down, in one sentence


class TestPlanOutput(EnvelopeBase):
    """The test_planner's proposal, which the engineer approves or edits.

    The plan FILE (`context_handoff/test_plan.md`) is what gets approved — the
    engineer may edit it before approving, so the tester follows the file, and
    these fields are the planner's summary of what it first proposed.
    """

    __test__ = False                # a Test* class, but not one pytest should collect

    target: str = ""                # the file under test, repo-relative
    purpose: str = ""               # what the file is for, in the planner's words
    framework: str = ""             # the runner the tests are written for, e.g. pytest
    test_files: list[str] = Field(default_factory=list)   # where the tests will live
    cases: list[PlannedCase] = Field(default_factory=list)


class SuspectedBug(BaseModel):
    """A failing test the tester believes is RIGHT — the code under test is wrong.

    Reported, never "fixed": changing the test until it agrees with the code
    would turn a found bug into a passing test that guarantees the bug stays.
    """

    test: str                       # the failing test, e.g. tests/test_calc.py::test_div_zero
    observed: str                   # what the code actually does
    expected: str                   # what it should do, and on whose authority
    evidence: str = ""              # file:line in the code, docstring, or plan entry


class TesterOutput(EnvelopeBase):
    """What the tester wrote or repaired, and what it refused to repair."""

    test_files: list[str] = Field(default_factory=list)      # EVERY test file of this run, cumulative
    changed_files: list[str] = Field(default_factory=list)   # what THIS send changed
    cases: list[str] = Field(default_factory=list)           # one line per test written
    fixed: list[str] = Field(default_factory=list)           # test mistakes repaired this send
    suspected_bugs: list[SuspectedBug] = Field(default_factory=list)   # the CURRENT full list
    # Surviving mutants the tester says no test CAN catch, because the change
    # does not alter behaviour. Recorded for the engineer, never taken on trust.
    equivalent_mutants: list["EquivalentMutant"] = Field(default_factory=list)
    commit_message: str = ""        # subject for committing the tests


Verdict = Literal["confirmed", "test_wrong", "unclear"]


class BugRuling(BaseModel):
    """An independent ruling on one suspected bug: who is wrong, the code or the test?"""

    test: str                       # the SuspectedBug.test it rules on
    verdict: Verdict                # confirmed: fix the code · test_wrong: fix the test · unclear: ask
    reasoning: str = ""             # why, with file:line or the spec it rests on
    expected: str = ""              # confirmed: the behaviour the fix must produce
    question: str = ""              # unclear: the one question the engineer must answer
    by: Literal["arbiter", "engineer"] = "arbiter"


class ArbiterOutput(EnvelopeBase):
    """The arbiter's rulings, one per suspected bug it was sent."""

    rulings: list[BugRuling] = Field(default_factory=list)


class Mutant(BaseModel):
    """One deliberate break in the file under test, and whether the tests noticed."""

    id: str                         # stable across rounds: "L12:C8 == -> !="
    line: int
    operator: str                   # what was swapped: "==" -> "!="
    original: str                   # the source line before
    mutated: str                    # and after
    killed: Optional[bool] = None   # True: a test failed, as it should. False: survived.
    output_artifact: str = ""       # the test run's log


class MutationResult(BaseModel):
    """Every mutant a mutation check ran, and its verdict."""

    target: str
    mutants: list[Mutant] = Field(default_factory=list)
    candidates: int = 0             # how many breaks were possible; at most MAX_MUTANTS are run
    note: str = ""                  # why nothing ran, when nothing did

    @property
    def survivors(self) -> list[Mutant]:
        return [m for m in self.mutants if m.killed is False]

    @property
    def killed(self) -> int:
        return sum(1 for m in self.mutants if m.killed)


class MutationOutput(EnvelopeBase):
    """Surviving mutants, shaped as an envelope so the tester can be handed them."""

    target: str = ""
    killed: int = 0
    total: int = 0
    survivors: list[Mutant] = Field(default_factory=list)


class EquivalentMutant(BaseModel):
    id: str                         # a Mutant.id the tester was sent
    reason: str                     # why no test can tell this change apart


class TestRequest(BaseModel):
    """What the engineer asked for, recorded by code: the file and where its tests go."""

    __test__ = False

    target: str                     # the file under test, repo-relative
    tests_dir: str                  # the folder the tests go in — the tester's only write path
    focus: str = ""


class TargetSnapshot(BaseModel):
    """The file under test, exactly as it was before any tester ran."""

    path: str                       # repo-relative
    content: Optional[bytes] = None # None: the file did not exist


class ApprovedPlan(BaseModel):
    """The plan the engineer approved by running adw_test_write against its session."""

    envelope: TestPlanOutput        # the planner's envelope
    request: TestRequest            # target and tests folder, as the engineer gave them
    path: str                       # context_handoff/test_plan.md — the approved text
    sha256: str                     # of the file at approval time
    edited: bool = False            # the engineer changed it after the planner wrote it


# ── Deterministic quality blocks ─────────────────────────────────────────────

QualityArea = Literal["frontend", "backend"]
QualityOperation = Literal["lint", "typecheck", "build"]


class QualityCheckSpec(BaseModel):
    """One deterministic quality command."""

    name: str
    area: QualityArea
    operation: QualityOperation
    argv: list[str]
    timeout_seconds: int = 120
    env: dict[str, str] = Field(default_factory=dict)    # added to the operator's environment


class QualityCheckResult(BaseModel):
    """Captured evidence from one quality command."""

    name: str
    area: QualityArea
    operation: QualityOperation
    command: str
    returncode: int
    passed: bool
    # True when the block still holds the shipped placeholder: nothing ran, so
    # nothing was verified. Never `passed`.
    placeholder: bool = False
    duration_seconds: float
    output_artifact: str
    # The tail of stdout+stderr, verbatim and unparsed. A failure has to travel
    # back to the builder as an envelope, and the builder cannot open a log file
    # it was never handed — so the evidence rides along. Deliberately raw: every
    # runner formats failures differently and a generic parser would be
    # confidently wrong. The full log is always at output_artifact.
    output_tail: str = ""


class QualityResult(BaseModel):
    """Aggregate result from a quality block: every check it ran, and the verdict."""

    passed: bool
    checks: list[QualityCheckResult] = Field(default_factory=list)
    failures: list[str] = Field(default_factory=list)
    artifacts: list[str] = Field(default_factory=list)
    # Names of the blocks that are still placeholders. A builder cannot repair
    # these (quality.py is protected), so fix loops stop instead of spending on it.
    unwired: list[str] = Field(default_factory=list)


# ── Change capture (git diff, deterministic) ─────────────────────────────────

class ChangeCapture(BaseModel):
    """Everything documentation.capture() needs. One object, never loose params."""

    base: str = "main"              # the ref the work is measured against
    max_diff_lines: int = 2000      # the diff artifact is truncated past this
    include_untracked: bool = True  # a brand-new file is part of the change


class BaseRef(BaseModel):
    """The commit a change is measured from, and why that one.

    `reason` is the line the trace shows. A diff is only as trustworthy as the
    thing it was taken against, so the ADW records that choice instead of
    leaving the reader to infer it.
    """

    ref: str                        # what was asked for: "main", or a pinned sha
    commit: str                     # the commit actually diffed against
    reason: str = ""

    @property
    def label(self) -> str:
        """Display form — a named ref as itself, a pinned raw sha shortened."""
        if len(self.ref) == 40 and all(c in "0123456789abcdef" for c in self.ref):
            return self.ref[:7]
        return self.ref


class ChangeSet(BaseModel):
    """What changed since the base commit — pure git facts, no judgement."""

    base: BaseRef
    files: list[str] = Field(default_factory=list)
    untracked: list[str] = Field(default_factory=list)
    insertions: int = 0
    deletions: int = 0
    stat: str = ""                  # `git diff --stat` output, verbatim
    diff_path: str = ""             # the full diff, written into context_handoff/
    truncated: bool = False

    @property
    def empty(self) -> bool:
        return not (self.files or self.untracked)


class ChangesOutput(EnvelopeBase):
    """A ChangeSet shaped as an envelope so an agent can be handed it directly.

    Same adapter idea as VerifyOutput: code computes the diff, the documenter
    consumes it through the one door every agent handoff uses.
    """

    base: str = ""                  # "<ref> @ <commit> — <reason>"
    changed_files: list[str] = Field(default_factory=list)
    insertions: int = 0
    deletions: int = 0
    stat: str = ""
    diff_path: str = ""             # read this for the full diff


class DocsOutput(EnvelopeBase):
    """The docs phase's result, shaped as an envelope for the next agent.

    Code output, not an agent call: Python fetched these files through the
    Context7 MCP server, so the triad rule (type, user.md example, call site)
    does not apply. `artifacts` lists the doc files; `libraries` names what
    they cover as `name@version`.
    """

    libraries: list[str] = Field(default_factory=list)


class VerifyOutput(EnvelopeBase):
    """A deterministic result, shaped as an envelope so an agent can consume it.

    Agents hand each other typed envelopes; code blocks return QualityResult.
    This is the adapter, so a failing lint or test run flows back into the
    builder through exactly the same door a tester agent's report used to —
    the ADW script is the only thing that knows the difference.
    """

    passed: bool = False
    failures: list[str] = Field(default_factory=list)


# ── Library docs (Context7, deterministic) ───────────────────────────────────

DocsStatus = Literal["ok", "cached", "skipped", "error"]


class DocsLibrary(BaseModel):
    """One library the docs phase looked at, and what became of it."""

    name: str                       # as the manifest (or config) spells it
    version: Optional[str] = None   # pinned version; None = latest docs
    version_source: str = ""        # "uv.lock", "package.json", ... — where the pin came from
    ecosystem: str = ""             # "python" | "npm" | "" (configured, not in a manifest)
    requested_by: Literal["config", "request"] = "request"
    library_id: str = ""            # Context7 id, as configured or resolved
    status: DocsStatus = "skipped"
    path: str = ""                  # context_handoff/docs/<name>@<version>.md
    chars: int = 0
    truncated: bool = False
    note: str = ""                  # why skipped / errored, or the server's version note


class DocsResult(BaseModel):
    """Everything the docs phase did: per-library outcomes and its Context7 spend."""

    libraries: list[DocsLibrary] = Field(default_factory=list)
    artifacts: list[str] = Field(default_factory=list)
    context7_calls: int = 0         # MCP tool calls made by THIS run (0 on a full cache hit)
    cache_hits: int = 0


# ── Agent calls ──────────────────────────────────────────────────────────────

class GateCheck(BaseModel):
    """One thing a gate looked at, and what it found.

    `note` is the evidence — "exists, 2.1KB", "exit 0", "not in the diff". On a
    failed check it doubles as the reason, so it is what the agent is told.
    """

    item: str                       # what was checked: a path, a command, a test
    ok: bool
    note: str = ""


class GateReport(BaseModel):
    """What every gate returns: the checks it ran. Violations are derived.

    Authoring stays a one-liner per item — `report.check(...)` appends and
    returns self, so a gate is a loop and a return.
    """

    checks: list[GateCheck] = Field(default_factory=list)

    def check(self, item: str, ok: bool, note: str = "") -> "GateReport":
        self.checks.append(GateCheck(item=item, ok=ok, note=note))
        return self

    @property
    def violations(self) -> list[str]:
        return [f"{c.item}: {c.note or 'failed'}" for c in self.checks if not c.ok]

    @property
    def passed(self) -> bool:
        return not self.violations


class AgentCall(BaseModel):
    """One agent invocation: prompt in, typed envelope out, gates verified."""

    model_config = {"arbitrary_types_allowed": True}

    output_type: Type[EnvelopeBase]
    prompt: str
    previous: Optional[EnvelopeBase] = None
    gates: list[Callable] = Field(default_factory=list)   # gate(envelope, run) -> list[str]


# ── Config ───────────────────────────────────────────────────────────────────

class PromptEngineering(BaseModel):
    system: str                     # path to system.md
    user: str                       # path to user.md


class AgentConfig(BaseModel):
    name: str
    coding_agent: Literal["pi", "claude_code"] = "pi"
    model: str = "google/gemini-3.6-flash"
    thinking: str = "medium"        # off | minimal | low | medium | high | xhigh | max
    color: str = ""                 # hex swatch for this agent's lane in the UI
    purpose: str = ""
    prompt_engineering: PromptEngineering
    harness_engineering: list[str] = Field(default_factory=list)
    tools: Optional[list[str]] = None    # allowlist; None = all tools usable
    # What this agent may MODIFY in the repo, enforced in code after every call
    # (see adw_modules/permissions.py). `tools` cannot express this: `bash` runs
    # anything and `write` reaches any path, so an agent's capability list is a
    # statement of intent that nothing checks.
    #   None  -> unrestricted, except the roster-wide `protected_files` paths
    #   []    -> read-only: may modify nothing tracked
    #   [...] -> only these. A trailing "/" means a directory prefix; a "*"
    #            makes it a glob; anything else is an exact path.
    writes: Optional[list[str]] = None
    # Tests that existed when the session began (`defaults.frozen_tests`) are
    # off-limits to every agent: an agent that may edit the tests it is judged
    # by can turn a red suite green by weakening them. True exempts this agent.
    edit_existing_tests: bool = False
    # Ceiling on ONE send to this agent (a retry or correction is a new send).
    # Past it the agent's process group is killed and the phase fails. 0 = none.
    timeout_s: int = 3600


# What a test file looks like, across the common layouts. Deliberately no
# "**/*_test.py": it matches adws/adw_build_test.py, which is not a test.
DEFAULT_TEST_PATTERNS = (
    "tests/", "test/", "__tests__/", "spec/", "**/tests/**", "**/__tests__/**",
    "test_*.py", "**/test_*.py", "conftest.py", "**/conftest.py",
    "*.test.*", "**/*.test.*", "*.spec.*", "**/*.spec.*", "*_test.go", "**/*_test.go",
)


class ConfigDefaults(BaseModel):
    coding_agent: Literal["pi", "claude_code"] = "pi"
    model: str = "google/gemini-3.6-flash"
    thinking: str = "medium"
    color: str = ""
    harness_engineering: list[str] = Field(default_factory=list)
    tools: Optional[list[str]] = None    # roster-wide allowlist; None = all tools usable
    # Off-limits to every agent that has not named them in its own `writes`.
    # The factory's own code is the default: an agent must not be able to edit
    # the machinery that decides whether its work passed.
    protected_files: list[str] = Field(default_factory=lambda: [
        "adws/adw_modules/", "adws/adw_sssf_config/", "adws/adw_*.py",
        "adws/conftest.py",
    ])
    data_dir: str = "adws/adw_data"
    timeout_s: int = 3600           # per agent send, seconds; 0 = no deadline
    # Test files that already exist when a session starts are frozen for that
    # session: no agent may modify or delete them (new test files are fine).
    # These patterns say what counts as a test. [] turns freezing off.
    frozen_tests: list[str] = Field(default_factory=lambda: list(DEFAULT_TEST_PATTERNS))


class ObservabilityConfig(BaseModel):
    db: str = "adws/adw_data/sssf.db"
    poll_ms: int = 500


CONTEXT7_SERVER_URL = "https://mcp.context7.com/mcp"


class Context7Library(BaseModel):
    """A library the docs phase always fetches. `id` skips resolution."""

    name: str
    id: Optional[str] = None        # e.g. /vercel/next.js


class Context7Config(BaseModel):
    """The optional `context7:` section — Layer 2, the docs code phase.

    Layer 1 (Context7 as an agent tool) is per agent, through the
    `context7.mcp.json` harness file; both layers talk to `server_url`.
    """

    enabled: bool = False
    # False: Context7 being down or rate-limited costs the run its docs, not its
    # life — the phase records the error and the planner starts without them.
    # True: the run stops instead (for chains that must not plan on stale APIs).
    required: bool = False
    # What leaves the machine. The docs query is the library name plus, when
    # this is set, the first 300 characters of the request, so Context7 can rank
    # snippets by topic. Off: only library names and versions are sent.
    send_request: bool = True
    server_url: str = CONTEXT7_SERVER_URL
    libraries: list[Context7Library] = Field(default_factory=list)   # always fetched
    from_request: bool = True       # also fetch manifest deps the request names
    manifests: list[str] = Field(default_factory=lambda: [
        "package.json", "pyproject.toml", "requirements.txt"])
    lockfiles: list[str] = Field(default_factory=lambda: [
        "package-lock.json", "uv.lock", "poetry.lock"])
    max_chars_per_library: int = 20_000    # protects the context window
    max_chars_total: int = 60_000          # across every library in one run
    timeout_s: int = 30

    @field_validator("libraries", mode="before")
    @classmethod
    def _bare_names(cls, value):
        """`libraries: [next.js]` is shorthand for `[{name: next.js}]`."""
        return [{"name": v} if isinstance(v, str) else v for v in value or []]


class SSSFConfig(BaseModel):
    defaults: ConfigDefaults = Field(default_factory=ConfigDefaults)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    context7: Context7Config = Field(default_factory=Context7Config)
    agents: list[AgentConfig] = Field(default_factory=list)


# ── Tracing ──────────────────────────────────────────────────────────────────

class EventRecord(BaseModel):
    """One traced event, always logged against adw_id + phase."""

    adw_id: str
    phase_id: str = ""
    type: str                       # phase_start | agent_start | tool_call | handoff | gate_pass | gate_fail | log | agent_end | phase_end | error
    name: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    parent_id: str = ""
    tokens: Optional[int] = None
    # Spans: set both when an event covers real elapsed time (a tool call), so
    # the UI lays it out on a time axis without parsing payload JSON. Left unset,
    # the tracer stamps started_at with the moment the event was recorded.
    started_at: Optional[str] = None
    ended_at: Optional[str] = None


# ── Pi coding agent interface ────────────────────────────────────────────────

class PiRequest(BaseModel):
    """Everything one non-interactive pi run needs."""

    prompt: str
    system_prompt: str
    model: str                      # registry pattern, resolved to provider + id
    thinking: str = "medium"
    session_id: str                 # pi --session-id: creates or continues
    session_dir: str
    raw_output_path: str            # JSONL stream lands here
    tools: Optional[list[str]] = None
    extensions: list[str] = Field(default_factory=list)
    cwd: str = "."                  # set from run.repo_root — the codebase root agents work in
    timeout_s: int = 0              # kill the child after this long; 0 = no deadline


# Both backends (agent_pi, agent_cc) take and return the same shapes; the Pi
# names stay for compatibility, these are the backend-neutral spellings.
AgentRequest = PiRequest


class UsageBreakdown(BaseModel):
    """Tokens and the dollars they cost, per component, summed over a call.

    Mirrors pi's `usage` shape one-for-one so the numbers reconcile with what
    pi itself reports: `input` EXCLUDES cache reads, which bill at their own
    (cheaper) rate — add them to learn the size of the prompt that was sent.
    """
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Thinking tokens. NOT a fifth component: measured across every session on
    # disk, reasoning is always <= output and the four components above always
    # sum to totalTokens, so reasoning is the thinking SHARE of output, billed
    # at the output rate. Report it nested under output, never added to it.
    reasoning_tokens: int = 0
    total_tokens: int = 0
    input_cost: float = 0.0
    output_cost: float = 0.0
    cache_read_cost: float = 0.0
    cache_write_cost: float = 0.0
    total_cost: float = 0.0

    def add_turn(self, usage: dict, total_tokens: int) -> None:
        """Fold in one pi `message_end` usage object.

        `total_tokens` is passed in rather than re-derived: the caller already
        computes it pi's way (totalTokens, else the sum of the parts).
        """
        cost = usage.get("cost") or {}
        self.input_tokens += usage.get("input") or 0
        self.output_tokens += usage.get("output") or 0
        self.cache_read_tokens += usage.get("cacheRead") or 0
        self.cache_write_tokens += usage.get("cacheWrite") or 0
        self.reasoning_tokens += usage.get("reasoning") or 0
        self.total_tokens += total_tokens
        self.input_cost += cost.get("input") or 0.0
        self.output_cost += cost.get("output") or 0.0
        self.cache_read_cost += cost.get("cacheRead") or 0.0
        self.cache_write_cost += cost.get("cacheWrite") or 0.0
        self.total_cost += cost.get("total") or 0.0

    def add_claude_code(self, usage: dict, cost: float) -> None:
        """Fold in one Claude Code `result` event's usage for THIS run.

        Claude Code's `usage` is the run's own sum over its API calls, with
        `input_tokens` excluding cache reads — the same split pi reports.
        Cost arrives only as a total (per-part costs stay 0), and the caller
        passes this run's share of it, since Claude Code reports the whole
        conversation's running total on a resumed session.
        """
        parts = {
            "input_tokens": usage.get("input_tokens") or 0,
            "output_tokens": usage.get("output_tokens") or 0,
            "cache_read_tokens": usage.get("cache_read_input_tokens") or 0,
            "cache_write_tokens": usage.get("cache_creation_input_tokens") or 0,
        }
        for field, value in parts.items():
            setattr(self, field, getattr(self, field) + int(value))
        details = usage.get("output_tokens_details") or {}
        self.reasoning_tokens += int(details.get("thinking_tokens") or 0)
        self.total_tokens += sum(int(v) for v in parts.values())
        self.total_cost += cost

    def merge(self, other: "UsageBreakdown") -> None:
        """Add another call's usage — a phase that retries spends more than once."""
        for field in self.model_fields:
            setattr(self, field, getattr(self, field) + getattr(other, field))


class PiResult(BaseModel):
    text: str = ""
    returncode: int = 0
    session_id: str = ""
    tokens: int = 0
    cost: float = 0.0
    usage: UsageBreakdown = Field(default_factory=UsageBreakdown)
    # Context occupancy after the LAST turn — not a sum. `tokens` bills every
    # turn; this is how full the window is right now, which is what the
    # visualizer's context bar measures against `context_window`.
    context_tokens: int = 0
    context_window: int = 0         # 0 when the registry declares no ceiling


AgentResult = PiResult


TesterOutput.model_rebuild()
