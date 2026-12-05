"""Tests for accepting either skill.md or SKILL.md as a skill's markdown file."""

from wichy.skills.loader import SkillLoader


def _skill_markdown(name: str, description: str) -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\nBody\n"


def test_loads_skill_with_uppercase_filename(tmp_path):
    skills_dir = tmp_path / "skills"
    skill_dir = skills_dir / "upper-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(_skill_markdown("upper-skill", "Upper"))

    loader = SkillLoader(skills_dir=skills_dir)

    skill = loader.load_skill_from_dir(skill_dir)

    assert skill is not None
    assert skill.description == "Upper"


def test_prefers_lowercase_when_both_present(tmp_path):
    skill_dir = tmp_path / "both-skill"
    skill_dir.mkdir()
    (skill_dir / "skill.md").write_text(_skill_markdown("both-skill", "Lower"))
    (skill_dir / "SKILL.md").write_text(_skill_markdown("both-skill", "Upper"))

    loader = SkillLoader(skills_dir=tmp_path)

    skill = loader.load_skill_from_dir(skill_dir)

    assert skill is not None
    assert skill.description == "Lower"


def test_returns_none_when_no_markdown_file(tmp_path):
    skill_dir = tmp_path / "empty-skill"
    skill_dir.mkdir()

    loader = SkillLoader(skills_dir=tmp_path)

    assert loader.load_skill_from_dir(skill_dir) is None
