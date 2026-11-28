"""Mutation checking: do the tests fail when the code is broken?

A green suite proves the code passes its tests. It does not prove the tests
test anything: `assert result is not None` passes against almost any code. So
after the suite is green, this module breaks the file under test on purpose,
one small change at a time (`==` becomes `!=`, `+` becomes `-`, `True` becomes
`False`, a number moves by one), and runs the tests against each broken copy.
A mutant the tests notice is KILLED. One they do not notice SURVIVED: some
behaviour of the code is not pinned down by any test.

It is code, not an agent — the breaks are mechanical and the verdict is an
exit code — so it is deterministic and costs no tokens.

Safety. The file under test is the one thing the testing workflow promises not
to change, and this module changes it, briefly. So:

  * the original bytes are restored after every mutant, in a `finally`, and
    the caller's target guard checks them afterwards;
  * a copy of the original is written to the session dir before the first
    mutant, so even a SIGKILL mid-run leaves a way back;
  * the original modification time is restored too, and each mutant gets a
    distinct one. Python's bytecode cache (and most test runners' caches) is
    keyed on mtime and size, and `<` -> `>` keeps the size: without this a
    mutant could be served the original's cached bytecode and "survive".
"""

from __future__ import annotations

import io
import os
import re
import shutil
import tokenize
from pathlib import Path

from . import quality
from .data_types import Mutant, MutationResult

MAX_MUTANTS = 20                    # spread evenly over every possible break

SWAPS = {
    "==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">",
    "+": "-", "-": "+", "*": "/", "/": "*", "%": "*",
    "and": "or", "or": "and", "True": "False", "False": "True",
    "&&": "||", "||": "&&", "true": "false", "false": "true", "===": "!==", "!==": "===",
}
_PY_WORDS = {"and", "or", "True", "False"}
# Other languages: operators with spaces around them, and boolean literals. A
# rough lexer on purpose — a mutant that does not compile is simply killed.
_OTHER = re.compile(r"(?<=\s)(===|!==|==|!=|<=|>=|&&|\|\||<|>|\+|-|\*|/|%)(?=\s)"
                    r"|\b(true|false|True|False)\b")
_COMMENT = ("//", "#", "*", "/*", "--")


def _python_candidates(source: str) -> list[tuple[int, int, str, str]]:
    """(line, col, old, new) for every break that still parses."""
    found = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError):
        return []
    for tok in tokens:
        (row, col), text = tok.start, tok.string
        if tok.type == tokenize.OP and text in SWAPS:
            found.append((row, col, text, SWAPS[text]))
        elif tok.type == tokenize.NAME and text in _PY_WORDS:
            found.append((row, col, text, SWAPS[text]))
        elif tok.type == tokenize.NUMBER and text.isdigit():
            found.append((row, col, text, str(int(text) + 1)))
    lines = source.splitlines(keepends=True)
    valid = []
    for row, col, old, new in found:
        try:
            compile(_apply(lines, row, col, old, new), "<mutant>", "exec")
        except (SyntaxError, ValueError):
            continue                # `*args` -> `/args` is no mutant, just a typo
        valid.append((row, col, old, new))
    return valid


def _other_candidates(source: str) -> list[tuple[int, int, str, str]]:
    found = []
    for row, line in enumerate(source.splitlines(keepends=True), start=1):
        if line.lstrip().startswith(_COMMENT):
            continue
        for match in _OTHER.finditer(line):
            text = match.group(0)
            if line[:match.start()].count('"') % 2 or line[:match.start()].count("'") % 2:
                continue            # inside a string literal, most likely
            found.append((row, match.start(), text, SWAPS[text]))
    return found


def _apply(lines: list[str], row: int, col: int, old: str, new: str) -> str:
    line = lines[row - 1]
    assert line[col:col + len(old)] == old
    return "".join(lines[:row - 1] + [line[:col] + new + line[col + len(old):]] + lines[row:])


def candidates(path: str, source: str) -> list[tuple[int, int, str, str]]:
    return _python_candidates(source) if path.endswith(".py") else _other_candidates(source)


def _spread(items: list, limit: int) -> list:
    """At most `limit` items, evenly spaced, deterministic — not the first `limit`."""
    if len(items) <= limit:
        return items
    step = len(items) / limit
    return [items[int(i * step)] for i in range(limit)]


def check(run, target: str, test_files: list[str], baseline_seconds: float) -> MutationResult:
    """Mutate `target`, run `test_files` against each mutant, restore it. See the module doc."""
    path = Path(run.repo_root) / target
    original = path.read_bytes()
    try:
        source = original.decode("utf-8")
    except UnicodeDecodeError:
        return MutationResult(target=target, note="not UTF-8 text; nothing to mutate")
    found = candidates(target, source)
    result = MutationResult(target=target, candidates=len(found))
    if not found:
        result.note = "no operator, comparison, boolean or number to break"
        return result

    backup = Path(run.session_dir) / "mutation" / Path(target).name
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, backup)                     # the way back if this process is killed
    stat = path.stat()
    # Generous for one run of a few test files, but bounded: a mutant can loop forever.
    timeout = max(30, int(baseline_seconds * 10) + 10)
    lines = source.splitlines(keepends=True)
    try:
        for number, (row, col, old, new) in enumerate(_spread(found, MAX_MUTANTS), start=1):
            mutated = _apply(lines, row, col, old, new)
            mutant = Mutant(id=f"L{row}:C{col + 1} {old} -> {new}", line=row,
                            operator=f"{old} -> {new}", original=lines[row - 1].rstrip("\n"),
                            mutated=mutated.splitlines()[row - 1])
            path.write_bytes(mutated.encode("utf-8"))
            # A distinct, past mtime per mutant: no cache keyed on (mtime, size) can match.
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns - number * 1_000_000_000))
            try:
                check_result = quality.run_mutant(run, test_files, f"mutant_{number:02d}", timeout)
            finally:
                path.write_bytes(original)
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            mutant.killed = not check_result.passed
            mutant.output_artifact = check_result.output_artifact
            result.mutants.append(mutant)
    finally:
        if path.read_bytes() != original:      # belt and braces: never leave a mutant behind
            path.write_bytes(original)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    return result
