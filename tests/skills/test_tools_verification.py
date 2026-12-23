"""Skill-script verification: direct grants, safe scripts, and no leakage."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest

import wichy.tools.human_verification as hv
from wichy.config.settings import settings
from wichy.skills.registry import SkillRegistry
from wichy.skills.skill import ScriptInfo, Skill
from wichy.skills.tools import SkillScriptTool
from wichy.tools import kill_registry
from wichy.tools.base import BaseTool, ParametersModel


class _SkillParams(ParametersModel):
    skill_name: str
    script_name: str
    args: list[str] = []


@pytest.fixture(autouse=True)
def _isolated_skills_and_records():
    kill_registry._reset_for_tests()
    SkillRegistry().clear()
    hv.PIPELINE_MODE = False
    settings.skip_human_verification = False
    yield
    kill_registry._reset_for_tests()
    SkillRegistry().clear()
    hv.PIPELINE_MODE = False
    settings.skip_human_verification = False


@pytest.fixture
def skill_env(tmp_path):
    safe = tmp_path / "safe.sh"
    unsafe = tmp_path / "danger.sh"
    safe.write_text("#!/bin/sh\necho safe\n")
    unsafe.write_text("#!/bin/sh\necho danger\n")
    safe.chmod(0o755)
    unsafe.chmod(0o755)
    skill = Skill(
        name="alpha",
        path=tmp_path,
        markdown_content="",
        safe_scripts=["safe.sh"],
        scripts=[
            ScriptInfo("safe.sh", safe, True),
            ScriptInfo("danger.sh", unsafe, True),
        ],
    )
    SkillRegistry().register(skill)
    return tmp_path


def _run_result():
    return MagicMock(returncode=0, stdout="ok", stderr="")


class TestSafeAndNonSafeScripts:
    def test_safe_script_runs_without_prompt_or_grant(self, skill_env):
        tool = SkillScriptTool()
        with (
            patch(
                "wichy.skills.tools.subprocess.run", return_value=_run_result()
            ) as run,
            patch("wichy.skills.tools.prompt_session") as session,
        ):
            result = tool.validate_and_execute(
                skill_name="alpha", script_name="safe.sh"
            )

        assert "Exit code: 0" in result
        assert "STDOUT:\nok" in result
        assert run.call_count == 1
        session.prompt.assert_not_called()

    def test_non_safe_script_without_grant_prompts_and_denies(self, skill_env):
        tool = SkillScriptTool()
        with (
            patch("wichy.skills.tools.subprocess.run") as run,
            patch("wichy.skills.tools.prompt_session") as session,
        ):
            session.prompt.return_value = "n"
            result = tool.validate_and_execute(
                skill_name="alpha", script_name="danger.sh"
            )

        assert "error:" in result.lower()
        assert "denied" in result.lower()
        run.assert_not_called()
        assert session.prompt.call_count == 1

    def test_direct_grant_runs_non_safe_script_without_global_change(self, skill_env):
        tool = SkillScriptTool()
        with (
            patch(
                "wichy.skills.tools.subprocess.run", return_value=_run_result()
            ) as run,
            patch("wichy.skills.tools.prompt_session") as session,
        ):
            result = tool.validate_and_execute(
                skill_name="alpha",
                script_name="danger.sh",
                _verification_granted=True,
            )

        assert "Exit code: 0" in result
        assert run.call_count == 1
        assert session.prompt.call_count == 0
        assert settings.skip_human_verification is False

    def test_non_true_grant_does_not_authorize(self, skill_env):
        tool = SkillScriptTool()
        with (
            patch("wichy.skills.tools.subprocess.run") as run,
            patch("wichy.skills.tools.prompt_session") as session,
        ):
            session.prompt.return_value = "n"
            result = tool.validate_and_execute(
                skill_name="alpha",
                script_name="danger.sh",
                _verification_granted=1,
            )

        assert "denied" in result.lower()
        run.assert_not_called()
        assert session.prompt.call_count == 1

    def test_active_grant_does_not_bypass_pipeline_mode(self, skill_env):
        tool = SkillScriptTool()
        hv.PIPELINE_MODE = True
        with (
            patch("wichy.skills.tools.subprocess.run") as run,
            patch("wichy.skills.tools.prompt_session") as session,
        ):
            result = tool.validate_and_execute(
                skill_name="alpha",
                script_name="danger.sh",
                _verification_granted=True,
            )

        assert "pipeline mode" in result.lower()
        run.assert_not_called()
        session.prompt.assert_not_called()


class _OuterSkillTool(BaseTool):
    name = "skill_outer"
    description = "Calls a nested skill script"
    parameters_model = _SkillParams

    def __init__(self, action=None):
        self.action = action

    def execute(self, **kwargs):
        return self.action() if self.action is not None else "ok"


class TestNoInheritanceOrLeakage:
    def test_same_thread_descendant_does_not_inherit_grant(self, skill_env):
        inner = SkillScriptTool()
        observed = {}

        def action():
            outer = kill_registry.current_record()
            observed["outer"] = outer.verification_granted
            return inner.validate_and_execute(
                skill_name="alpha", script_name="danger.sh"
            )

        outer = _OuterSkillTool(action)
        with (
            patch("wichy.skills.tools.subprocess.run") as run,
            patch("wichy.skills.tools.prompt_session") as session,
        ):
            session.prompt.return_value = "n"
            result = outer.validate_and_execute(
                skill_name="alpha",
                script_name="danger.sh",
                _verification_granted=True,
            )

        assert observed["outer"] is True
        assert "denied" in result.lower()
        run.assert_not_called()
        assert session.prompt.call_count == 1

    def test_child_thread_does_not_inherit_grant(self, skill_env):
        inner = SkillScriptTool()
        box = {}

        def action():
            thread = threading.Thread(
                target=lambda: box.setdefault(
                    "result",
                    inner.validate_and_execute(
                        skill_name="alpha", script_name="danger.sh"
                    ),
                )
            )
            thread.start()
            thread.join(timeout=5)
            assert not thread.is_alive()
            return box["result"]

        outer = _OuterSkillTool(action)
        with (
            patch("wichy.skills.tools.subprocess.run") as run,
            patch("wichy.skills.tools.prompt_session") as session,
        ):
            session.prompt.return_value = "n"
            result = outer.validate_and_execute(
                skill_name="alpha",
                script_name="danger.sh",
                _verification_granted=True,
            )

        assert "denied" in result.lower()
        run.assert_not_called()
        assert session.prompt.call_count == 1

    def test_grant_does_not_leak_to_later_call(self, skill_env):
        tool = SkillScriptTool()
        with (
            patch("wichy.skills.tools.subprocess.run", return_value=_run_result()),
            patch("wichy.skills.tools.prompt_session") as session,
        ):
            granted = tool.validate_and_execute(
                skill_name="alpha",
                script_name="danger.sh",
                _verification_granted=True,
            )
            session.prompt.return_value = "n"
            later = tool.validate_and_execute(
                skill_name="alpha", script_name="danger.sh"
            )

        assert "Exit code: 0" in granted
        assert "denied" in later.lower()
        assert session.prompt.call_count == 1
