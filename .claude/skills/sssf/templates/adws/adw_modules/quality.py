"""Deterministic lint, typecheck, build, and test blocks.

A known command is not a judgement call. Anything whose invocation you can write
down belongs here as code — it runs in milliseconds, costs nothing, and returns
the same answer every time. Agents are for the parts that need reading and
deciding.

╔══════════════════════════════════════════════════════════════════════════════╗
║  REPLACE THE PLACEHOLDER COMMANDS BELOW.                                     ║
║                                                                              ║
║  Every block ships as a placeholder, on purpose: a stamped repo has no way    ║
║  to guess your test runner, and a wrong-but-plausible command that silently   ║
║  passes is worse than one that says so out loud. A placeholder is never run   ║
║  and never passes: the check is recorded as unwired, the fix loop stops, and  ║
║  `run.finish()` refuses to accept the run. Nothing is "verified" by default.  ║
║                                                                              ║
║  For each block you want: swap `_placeholder(...)` for the real argv, e.g.    ║
║      argv=["bun", "test", "apps/web/server.test.ts"]                         ║
║      argv=["uv", "run", "pytest", "-q"]                                      ║
║      argv=["npm", "run", "lint"]                                             ║
║  Delete the blocks you don't need, and drop them from run_quality()'s list.   ║
║                                                                              ║
║  Two rules when you write the real command:                                  ║
║    1. argv LIST, never a shell string — no quoting bugs, no shell injection.  ║
║    2. Call binaries by BARE NAME. These blocks inherit the operator's         ║
║       environment (see utils.operator_env), so `bun`, `uv`, `pytest` resolve  ║
║       exactly as they do in their terminal. Never hard-code an absolute path  ║
║       like /Users/you/.bun/bin/bun — that bakes your machine into the trace.  ║
╚══════════════════════════════════════════════════════════════════════════════╝
"""

from __future__ import annotations

import shlex
import subprocess
import time
from pathlib import Path
from typing import Callable

from .data_types import (EventRecord, QualityCheckResult, QualityCheckSpec, QualityResult,
                         VerifyOutput)
from .utils import now_iso, operator_env

# How much of a failing command's output rides back inside the envelope. Enough
# for a builder to act on without opening the artifact; bounded so a runaway
# stack trace can't swamp the next agent's context.
TAIL_CHARS = 4_000


PLACEHOLDER = "PLACEHOLDER"


def _placeholder(name: str) -> list[str]:
    """A command that does nothing and admits it. Replace every call to this."""
    return ["echo", f"{PLACEHOLDER} {name}: edit adws/adw_modules/quality.py and "
                    f"replace this echo with the real {name} command"]


def is_placeholder(argv: list[str]) -> bool:
    return len(argv) == 2 and argv[0] == "echo" and argv[1].startswith(PLACEHOLDER + " ")


def _unwired(spec: QualityCheckSpec, run) -> QualityCheckResult:
    """Record a placeholder block as what it is: a check that verified nothing.

    The shipped `echo` would exit 0, and a chain would then commit code as
    tested when no suite ever ran. So it is not run at all. The check comes
    back not passed and marked `placeholder`, the run remembers it in
    `run.unwired`, and `run.finish()` refuses to accept a run that holds one.
    """
    phase = run.phases[-1]
    output_artifact = _check_dir(run, spec.name) / "command.log"
    message = (f"no {spec.name} command is wired. Replace `_placeholder(\"{spec.name}\")` in "
               f"adws/adw_modules/quality.py with the real argv, or delete the block "
               f"and drop it from run_quality().")
    output_artifact.write_text(f"NOT RUN: {message}\n", encoding="utf-8")
    stamp = now_iso()
    run.tracer.event(EventRecord(
        adw_id=run.adw_id, phase_id=phase.phase_id, type="tool_call",
        name=f"quality:{spec.name}",
        payload={"area": spec.area, "operation": spec.operation, "command": "(placeholder)",
                 "returncode": None, "passed": False, "placeholder": True,
                 "output_artifact": str(output_artifact)},
        started_at=stamp, ended_at=stamp))
    run.console.note(f"quality {spec.name}: NOT WIRED, nothing was verified. {message}")
    if spec.name not in run.unwired:
        run.unwired.append(spec.name)
    return QualityCheckResult(
        name=spec.name, area=spec.area, operation=spec.operation,
        command="(placeholder)", returncode=1, passed=False, placeholder=True,
        duration_seconds=0.0, output_artifact=str(output_artifact), output_tail=message)


def _collect(checks: list[QualityCheckResult]) -> QualityResult:
    """Every check, the verdict, and each failure as the builder should read it.

    A failure is the command, its exit code, and what it actually printed:
    everything a builder needs to repair without opening a log or being told
    what the error "means" by a parser that guessed.
    """
    failures = [
        (f"{check.name}: {check.output_tail}" if check.placeholder else
         f"{check.name}: `{check.command}` exited {check.returncode}\n{check.output_tail}").rstrip()
        for check in checks if not check.passed
    ]
    return QualityResult(
        passed=not failures,
        checks=checks,
        failures=failures,
        artifacts=[check.output_artifact for check in checks],
        unwired=[check.name for check in checks if check.placeholder],
    )


def _decoded(output) -> str:
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output or ""


def _check_dir(run, name: str) -> Path:
    seq = run.phases[-1].seq if run.phases else 0
    path = run.context_handoff_dir / "quality" / f"{seq:02d}_{name}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run(spec: QualityCheckSpec, run) -> QualityCheckResult:
    if is_placeholder(spec.argv):
        return _unwired(spec, run)
    phase = run.phases[-1]
    output_dir = _check_dir(run, spec.name)
    output_artifact = output_dir / "command.log"
    command = shlex.join(spec.argv)
    env = {**operator_env(), **spec.env}   # the engineer's own shell environment

    run.console.note(f"quality {spec.name}: {command}")
    started_at = now_iso()
    clock = time.monotonic()
    stdout = ""
    stderr = ""
    try:
        completed = subprocess.run(
            spec.argv,
            cwd=run.repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=spec.timeout_seconds, encoding="utf-8", errors="replace",
        )
        returncode = completed.returncode
        stdout = completed.stdout
        stderr = completed.stderr
    except subprocess.TimeoutExpired as error:
        returncode = 124
        # A timeout hands back whatever was captured as BYTES, text=True or not.
        stdout = _decoded(error.stdout)
        stderr = _decoded(error.stderr) + f"\nTimed out after {spec.timeout_seconds}s."
    except OSError as error:
        # A missing binary lands here as exit 127 with the real message — no
        # pre-flight probe needed, and none wanted.
        returncode = 127
        stderr = str(error)

    duration = time.monotonic() - clock
    output_artifact.write_text(
        f"$ {command}\nexit: {returncode}\nduration_seconds: {duration:.3f}\n"
        f"\n--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}\n", encoding="utf-8"
    )
    passed = returncode == 0
    run.tracer.event(EventRecord(
        adw_id=run.adw_id,
        phase_id=phase.phase_id,
        type="tool_call",
        name=f"quality:{spec.name}",
        payload={
            "area": spec.area,
            "operation": spec.operation,
            "command": command,
            "returncode": returncode,
            "passed": passed,
            "output_artifact": str(output_artifact),
        },
        started_at=started_at,
        ended_at=now_iso(),
    ))
    run.console.note(
        f"quality {spec.name}: {'passed' if passed else 'failed'} "
        f"(exit {returncode}, {duration:.1f}s)"
    )
    return QualityCheckResult(
        name=spec.name,
        area=spec.area,
        operation=spec.operation,
        command=command,
        returncode=returncode,
        passed=passed,
        duration_seconds=duration,
        output_artifact=str(output_artifact),
        output_tail=(stdout + stderr)[-TAIL_CHARS:],
    )


# ── Blocks ────────────────────────────────────────────────────────────────────
# Replace every argv below. See the banner at the top of this file.

def _test_spec(paths: list[str] | None = None) -> QualityCheckSpec:
    spec = QualityCheckSpec(
        name="test",
        area="backend",
        operation="build",
        argv=_placeholder("test"),        # e.g. ["bun", "test"] or ["uv", "run", "pytest", "-q"]
        timeout_seconds=600,
    )
    # Run only these files: appended as positional arguments, which is how
    # pytest, bun test, jest and vitest all take them. A runner that selects
    # tests some other way (npm test -- ..., go test ./pkg) needs this line
    # adapted. Used by adw_test_write, which runs only the tests it wrote.
    spec.argv = [*spec.argv, *(paths or [])]
    return spec


def test(run, paths: list[str] | None = None) -> QualityCheckResult:
    """Run the project's test suite. The highest-value block to wire up first."""
    return _run(_test_spec(paths), run)


def run_mutant(run, paths: list[str], name: str, timeout_seconds: int) -> QualityCheckResult:
    """The test command over `paths`, against a mutated file under test (see mutation.py).

    No bytecode is written: a mutant must never leave a cache entry that a
    later run — mutant or original — could be served instead of its source.
    """
    spec = _test_spec(paths)
    spec.name = name
    spec.timeout_seconds = timeout_seconds
    spec.env = {"PYTHONDONTWRITEBYTECODE": "1"}
    return _run(spec, run)


def run_tests_and_suite(run, paths: list[str]) -> QualityResult:
    """The given test files, then the whole suite, as one result.

    For a phase that changed CODE (adw_test_fix): the tests it was fixing must
    pass, and nothing else the suite covers may have broken on the way.
    """
    new = _test_spec(paths)
    new.name = "new_tests"
    whole = _test_spec()
    whole.name = "suite"
    return _collect([_run(new, run), _run(whole, run)])


def test_configured() -> bool:
    """False while the test block is still the placeholder.

    A workflow whose whole point is a test run has nothing to do without one,
    so adw_test_write refuses to start instead of spending agent calls first.
    """
    return not is_placeholder(_test_spec().argv)


def test_command() -> str:
    """The test command as it would run — what the test planner is told."""
    return shlex.join(_test_spec().argv)


def lint(run) -> QualityCheckResult:
    return _run(QualityCheckSpec(
        name="lint",
        area="backend",
        operation="lint",
        argv=_placeholder("lint"),        # e.g. ["bun", "x", "oxlint@1.36.0", "src"]
    ), run)


def typecheck(run) -> QualityCheckResult:
    return _run(QualityCheckSpec(
        name="typecheck",
        area="backend",
        operation="typecheck",
        argv=_placeholder("typecheck"),   # e.g. ["bun", "x", "tsc", "--noEmit"]
    ), run)


def build(run) -> QualityCheckResult:
    output_dir = _check_dir(run, "build") / "bundle"
    return _run(QualityCheckSpec(
        name="build",
        area="backend",
        operation="build",
        argv=_placeholder("build"),       # e.g. ["bun", "build", "src/index.ts", "--outdir", str(output_dir)]
    ), run)


def run_tests(run, paths: list[str] | None = None) -> QualityResult:
    """The test suite alone, as a QualityResult — the deterministic test phase.

    This is what replaces an agent RUNNING the tests once the command is written
    down. An agent rediscovering the runner on every run costs a fortune to
    learn what a subprocess already knows; the repair loop is unchanged, because
    a failure still reaches the agent through `as_envelope` below. `paths`
    narrows the run to those test files (see `_test_spec`).
    """
    # Called as test(run) when no paths are given, so a block replaced with a
    # one-argument function keeps working.
    return _collect([test(run, paths) if paths else test(run)])


def as_envelope(result: QualityResult, what: str) -> VerifyOutput:
    """Wrap a deterministic result so an agent can be handed it directly.

    Agents hand each other typed envelopes; code blocks return QualityResult.
    This is the adapter, so a failing lint or test run flows back into the
    builder through exactly the same door an agent's report would — the ADW
    script is the only thing that knows the difference.
    """
    return VerifyOutput(
        status="success" if result.passed else "fail",
        summary=(f"{what}: all {len(result.checks)} check(s) passed" if result.passed
                 else f"{what}: {len(result.failures)} of {len(result.checks)} check(s) failed"),
        artifacts=result.artifacts,
        notes_for_next_agent=("" if result.passed else
                              "Fix every failure below. The output is verbatim from the "
                              "command — trust it over any summary."),
        passed=result.passed,
        failures=result.failures,
    )


def run_quality(run) -> QualityResult:
    """Run every block and collect ALL failures — one pass tells you everything.

    Ordering contract for the caller: a failing block does NOT fail the phase.
    The runner did its job; the CODE is what failed. Hand this result to the
    builder and let the bounded repair loop decide the run's fate.
    """
    blocks: list[Callable] = [
        test,
        lint,
        typecheck,
        build,
    ]
    return _collect([block(run) for block in blocks])
