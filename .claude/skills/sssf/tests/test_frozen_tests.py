"""Tests for frozen tests: no agent may modify or delete a test that predates its session.

Run from the repo root:
    uv run --with pytest,pydantic,pyyaml,python-dotenv,rich,mcp==2.3.0 pytest .claude/skills/sssf/tests -q
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

SKILL = Path(__file__).resolve().parent.parent
FAKE_CLAUDE = Path(__file__).resolve().parent / "fixtures" / "fake_claude.py"
sys.path.insert(0, str(SKILL / "templates" / "adws"))

from adw_modules import agents, permissions, testing  # noqa: E402
from adw_modules.data_types import PlannedCase, SSSFConfig, TestPlanOutput, TestRequest  # noqa: E402

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
EXISTING = "def test_existing():\n    assert 1 + 1 == 2\n"


def _stamp(tmp_path: Path, **builder) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run([sys.executable, str(SKILL / "scripts" / "install.py")], cwd=root,
                   check=True, capture_output=True)
    config_path = root / "adws" / "adw_sssf_config" / "sssf.config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    for agent in config["agents"]:
        if agent["name"] == "builder":
            agent.update(coding_agent="claude_code", model="anthropic/haiku", harness_engineering=[],
                         tools=[t for t in agent["tools"] if not t.startswith("mcp__")], **builder)
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_existing.py").write_text(EXISTING, encoding="utf-8")
    subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
    subprocess.run(GIT + ["commit", "-qm", "init"], cwd=root, check=True)
    return root


def _builder_writes(root: Path, path: str, adw_id: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    return subprocess.run([sys.executable, "adws/adw_prompt.py", "change things", "--agent", "builder",
                           "--adw-id", adw_id], cwd=root, capture_output=True, text=True, timeout=120,
                          env={**env, "CLAUDE_PATH": str(FAKE_CLAUDE), "FAKE_CLAUDE_WRITE": path})


def _frozen(root: Path, adw_id: str) -> list[str]:
    path = root / "adws" / "adw_data" / "sessions" / adw_id / "frozen_tests.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.fake_claude
def test_the_builder_cannot_weaken_an_existing_test(tmp_path):
    root = _stamp(tmp_path)
    result = _builder_writes(root, "tests/test_existing.py", "frz00001")
    assert result.returncode != 0
    assert "existing test, frozen" in result.stdout + result.stderr
    assert (root / "tests" / "test_existing.py").read_text(encoding="utf-8") == EXISTING
    assert "tests/test_existing.py" in _frozen(root, "frz00001")


@pytest.mark.fake_claude
def test_the_builder_may_add_a_new_test(tmp_path):
    root = _stamp(tmp_path)
    result = _builder_writes(root, "tests/test_new.py", "frz00002")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "tests" / "test_new.py").is_file()
    assert "tests/test_new.py" not in _frozen(root, "frz00002")   # the session's own work


@pytest.mark.fake_claude
def test_an_agent_marked_edit_existing_tests_is_exempt(tmp_path):
    root = _stamp(tmp_path, edit_existing_tests=True)
    result = _builder_writes(root, "tests/test_existing.py", "frz00003")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (root / "tests" / "test_existing.py").read_text(encoding="utf-8") == "x = 1\n"


@pytest.mark.fake_claude
def test_an_empty_pattern_list_turns_freezing_off(tmp_path):
    root = _stamp(tmp_path)
    config_path = root / "adws" / "adw_sssf_config" / "sssf.config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["defaults"]["frozen_tests"] = []
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    subprocess.run(GIT + ["commit", "-qam", "unfreeze"], cwd=root, check=True)
    result = _builder_writes(root, "tests/test_existing.py", "frz00004")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _frozen(root, "frz00004") == []


# ── units ────────────────────────────────────────────────────────────────────

def test_what_counts_as_a_test():
    cfg = SSSFConfig()
    for path in ("tests/test_a.py", "src/test_a.py", "web/a.test.ts", "pkg/a_test.go",
                 "src/__tests__/a.js", "conftest.py", "spec/a_spec.rb"):
        assert permissions.is_test_path(path, cfg), path
    for path in ("src/a.py", "adws/adw_build_test.py", "adws/adw_modules/testing.py", "README.md"):
        assert not permissions.is_test_path(path, cfg), path


def test_the_stamped_config_freezes_the_same_patterns_as_the_default():
    cfg = agents.load_config(str(SKILL / "templates" / "sssf.config.yaml"))
    assert cfg.defaults.frozen_tests == SSSFConfig().defaults.frozen_tests


def test_the_test_plan_may_not_target_an_existing_test(tmp_path):
    (tmp_path / "test_plan.md").write_text("# plan\n", encoding="utf-8")
    run = SimpleNamespace(cfg=SSSFConfig(), context_handoff_dir=tmp_path,
                          frozen_tests={"tests/test_calc.py"})
    testing.record_request(run, TestRequest(target="src/calc.py", tests_dir="tests"))
    plan = TestPlanOutput(status="success", test_files=["tests/test_calc.py"],
                          cases=[PlannedCase(name="a", kind="edge")])
    assert "frozen" in " ".join(testing.plan_complete(plan, run).violations)
    plan = plan.model_copy(update={"test_files": ["tests/test_calc_more.py"]})
    assert testing.plan_complete(plan, run).passed


@pytest.mark.fake_claude
def test_an_uncommitted_existing_test_is_restored_byte_for_byte(tmp_path):
    """Git cannot restore what was never committed; the snapshot's own copy does."""
    root = _stamp(tmp_path)
    draft = "def test_draft():\n    assert 2 * 2 == 4\n"
    (root / "tests" / "test_draft.py").write_text(draft, encoding="utf-8")   # the engineer's, uncommitted
    result = _builder_writes(root, "tests/test_draft.py", "frz00005")
    assert result.returncode != 0 and "restored" in result.stdout + result.stderr
    assert (root / "tests" / "test_draft.py").read_text(encoding="utf-8") == draft
