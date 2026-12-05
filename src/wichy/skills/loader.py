"""Skill loader - discovers and loads skills from disk."""

import json
import logging
import os
import shutil
import stat
from pathlib import Path
from typing import Dict, List

from wichy.config import settings
from wichy.skills.registry import SkillRegistry
from wichy.skills.skill import ScriptInfo, Skill, parse_markdown_frontmatter

logger = logging.getLogger(__name__)

# Default skills bundled with the package
DEFAULT_SKILLS_DIR = Path(__file__).parent / "default"

# Accepted filenames for a skill's markdown file, in priority order.
SKILL_MARKDOWN_FILENAMES = ("skill.md", "SKILL.md")


def find_skill_markdown(skill_dir: Path) -> Path | None:
    """Return the skill's markdown file, or None if neither name is present."""
    for filename in SKILL_MARKDOWN_FILENAMES:
        candidate = skill_dir / filename
        if candidate.exists():
            return candidate
    return None


class SkillLoader:
    """Discovers and loads skills from the skills directories."""

    def __init__(
        self,
        skills_dir: Path | None = None,
        project_skills_dir: Path | None = None,
        home_skills_dir: Path | None = None,
    ):
        """Initialize the loader.

        Args:
            skills_dir: Legacy single directory. If provided, it is used as the
                only source (disables merging). Prefer project_skills_dir/home_skills_dir.
            project_skills_dir: Project-local skills directory. Defaults to
                ``settings.skills_dir_local`` (``.wichy/skills``).
            home_skills_dir: User-home skills directory. Defaults to
                ``settings.skills_dir_home`` (``~/.wichy/skills``).
        """
        if skills_dir is not None:
            self._project_skills_dir: Path | None = Path(skills_dir)
            self._home_skills_dir: Path | None = None
            self._single_dir_mode = True
        else:
            self._project_skills_dir = Path(
                project_skills_dir
                if project_skills_dir is not None
                else settings.skills_dir_local
            )
            self._home_skills_dir = Path(
                home_skills_dir
                if home_skills_dir is not None
                else settings.skills_dir_home
            )
            self._single_dir_mode = False
        self.registry = SkillRegistry()

    @property
    def project_skills_dir(self) -> Path | None:
        """Project-local skills directory, or None when legacy single-dir mode."""
        return self._project_skills_dir

    @property
    def home_skills_dir(self) -> Path | None:
        """User-home skills directory, or None when legacy single-dir mode."""
        return self._home_skills_dir

    @property
    def install_default_skills_dir(self) -> Path:
        """Target directory for installing bundled default skills.

        In merged mode, default skills go into the project-local directory so
        they are isolated per project and tracked with the working directory.
        In legacy single-dir mode, use the given directory, falling back to
        the project-local default if none was provided.
        """
        if self._single_dir_mode:
            return self._project_skills_dir or settings.skills_dir_local
        return self._project_skills_dir or settings.skills_dir_local

    @property
    def install_new_skills_dir(self) -> Path:
        """Target directory for newly user-created skills.

        In merged mode, user-created skills go into the project-local
        directory so they are tracked with the project. In legacy single-dir
        mode, use the given directory, falling back to the project-local
        default if none was provided.
        """
        if self._single_dir_mode:
            return self._project_skills_dir or settings.skills_dir_local
        return self._project_skills_dir or settings.skills_dir_local

    def _all_source_dirs(self) -> List[Path]:
        """Return all active source directories in precedence order.

        Project-local takes precedence over user-home.
        """
        dirs: List[Path] = []
        if self._project_skills_dir is not None and self._project_skills_dir.exists():
            dirs.append(self._project_skills_dir)
        if self._home_skills_dir is not None and self._home_skills_dir.exists():
            dirs.append(self._home_skills_dir)
        return dirs

    def discover_skill_dirs(self) -> List[Path]:
        """Find all potential skill directories across all source dirs."""
        found: List[Path] = []
        seen: set[str] = set()
        for source_dir in self._all_source_dirs():
            for candidate in source_dir.iterdir():
                if candidate.is_dir() and candidate.name not in seen:
                    seen.add(candidate.name)
                    found.append(candidate)
        return found

    def install_default_skills(self) -> int:
        """Install default skills bundled with the package.

        Returns the number of newly installed skills. Directories that already
        exist in the target are skipped so that user modifications are preserved.
        """
        logger.info(
            "Installing default skills from %s to %s",
            DEFAULT_SKILLS_DIR,
            self.install_default_skills_dir,
        )

        if not DEFAULT_SKILLS_DIR.exists():
            logger.warning(
                "Default skills directory does not exist: %s", DEFAULT_SKILLS_DIR
            )
            return 0

        target_dir = self.install_default_skills_dir
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.error(
                "Failed to create target skills directory %s: %s", target_dir, e
            )
            return 0

        source_dirs = [d for d in DEFAULT_SKILLS_DIR.iterdir() if d.is_dir()]
        logger.info("Found %d default skill source directory/ies", len(source_dirs))

        installed_count = 0
        for default_skill_dir in source_dirs:
            target_skill_dir = target_dir / default_skill_dir.name
            logger.debug(
                "Checking default skill %s -> %s",
                default_skill_dir.name,
                target_skill_dir,
            )

            if target_skill_dir.exists():
                logger.debug(
                    "Default skill %s already exists, skipping", default_skill_dir.name
                )
                continue

            try:
                shutil.copytree(default_skill_dir, target_skill_dir, dirs_exist_ok=True)
            except Exception as e:
                logger.error(
                    "Failed to install default skill %s: %s",
                    default_skill_dir.name,
                    e,
                    exc_info=True,
                )
                continue

            # Verify the skill is usable after copy.
            if find_skill_markdown(target_skill_dir) is None:
                logger.error(
                    "Installed default skill %s is missing skill.md",
                    default_skill_dir.name,
                )
                continue

            logger.info("Installed default skill %s", default_skill_dir.name)
            installed_count += 1

        logger.info("Installed %d default skill(s)", installed_count)
        return installed_count

    def load_skill_from_dir(self, skill_dir: Path) -> Skill | None:
        """Load a skill from its directory."""
        skill_name = skill_dir.name
        markdown_path = find_skill_markdown(skill_dir)

        if markdown_path is None:
            # Skip directories without a skill markdown file
            return None

        # Read markdown content
        with open(markdown_path, "r", encoding="utf-8") as f:
            markdown_content = f.read()

        # Parse metadata from frontmatter
        frontmatter, _body = parse_markdown_frontmatter(markdown_content)

        # Extract top-level fields
        name = frontmatter.pop("name", skill_name)
        description = frontmatter.pop("description", "")
        safe_scripts_raw = frontmatter.pop("safe_scripts", [])

        # Parse safe_scripts (can be string or list)
        if isinstance(safe_scripts_raw, str):
            safe_scripts = [s.strip() for s in safe_scripts_raw.split(",")]
        elif isinstance(safe_scripts_raw, list):
            safe_scripts = safe_scripts_raw
        else:
            safe_scripts = []

        # Extract metadata dict if present, everything else goes into metadata too.
        # `or {}` coerces a `metadata: null` value (None) to an empty dict so the
        # {**metadata, **frontmatter} merge below doesn't raise TypeError.
        metadata = frontmatter.pop("metadata", {}) or {}
        # Merge any remaining top-level fields into metadata
        metadata = {**metadata, **frontmatter}

        # Optional JSON config (merge with frontmatter, frontmatter takes precedence)
        json_config_path = skill_dir / "skill.json"
        if json_config_path.exists():
            try:
                with open(json_config_path, "r", encoding="utf-8") as f:
                    json_config = json.load(f)
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(
                    "Failed to read skill config %s: %s", json_config_path, exc
                )
                json_config = {}

            # Guard against non-dict JSON (e.g., a JSON array or scalar).
            if not isinstance(json_config, dict):
                logger.warning(
                    "Skill config %s is not a JSON object; ignoring.",
                    json_config_path,
                )
                json_config = {}

            # Extract known fields from JSON
            json_name = json_config.pop("name", None)
            json_desc = json_config.pop("description", None)
            json_safe = json_config.pop("safe_scripts", [])
            # `or {}` coerces `metadata: null` in JSON to empty dict.
            json_meta = json_config.pop("metadata", {}) or {}
            # JSON metadata and remaining fields
            json_meta = {**json_meta, **json_config}
            # Merge: JSON is base, frontmatter overwrites
            if not name and json_name:
                name = json_name
            if not description and json_desc:
                description = json_desc
            if not safe_scripts and json_safe:
                safe_scripts = (
                    json_safe
                    if isinstance(json_safe, list)
                    else [s.strip() for s in json_safe.split(",")]
                )
            metadata = {**json_meta, **metadata}

        # Discover scripts
        scripts = self._discover_scripts(skill_dir, metadata)

        # Discover references and assets
        references = self._discover_files(skill_dir / "references")
        assets = self._discover_files(skill_dir / "assets")

        skill = Skill(
            name=name,
            path=skill_dir,
            markdown_content=markdown_content,
            description=description,
            safe_scripts=safe_scripts,
            metadata=metadata,
            scripts=scripts,
            references=references,
            assets=assets,
        )
        return skill

    def _discover_files(self, directory: Path) -> List[Path]:
        """Recursively discover all files in a directory."""
        files: List[Path] = []
        if not directory.exists() or not directory.is_dir():
            return files
        for item in directory.rglob("*"):
            if item.is_file():
                files.append(item)
        return files

    def _discover_scripts(self, skill_dir: Path, metadata: Dict) -> List["ScriptInfo"]:
        """Find executable scripts in scripts/ or options/scripts/."""
        scripts = []

        # Check if specific script dirs are configured
        script_dirs_str = metadata.get("script_dirs", ["scripts"])
        if isinstance(script_dirs_str, str):
            script_dirs_str = [script_dirs_str]
        script_dirs = [skill_dir / d for d in script_dirs_str]

        # Also check default "scripts" if not already included
        if "scripts" not in [d.name for d in script_dirs]:
            script_dirs.append(skill_dir / "scripts")

        for script_dir in script_dirs:
            if not script_dir.exists() or not script_dir.is_dir():
                continue
            for script_path in script_dir.iterdir():
                if not script_path.is_file():
                    continue
                if not os.access(script_path, os.X_OK):
                    mode = os.stat(script_path).st_mode | stat.S_IXUSR
                    try:
                        os.chmod(script_path, mode)
                    except (PermissionError, OSError) as exc:
                        # Read-only filesystem or restricted permissions:
                        # skip making this script executable but keep
                        # discovering the rest of the skill's scripts.
                        logger.warning(
                            "Could not make %s executable: %s", script_path, exc
                        )
                        continue
                if os.access(script_path, os.X_OK):
                    script_name = script_path.name
                    # Try to extract description from shebang or first line comment
                    description = self._extract_script_description(script_path)
                    scripts.append(
                        ScriptInfo(
                            name=script_name,
                            path=script_path,
                            executable=True,
                            description=description,
                        )
                    )
        return scripts

    def _extract_script_description(self, script_path: Path) -> str:
        """Extract a short description from script file."""
        try:
            with open(script_path, "r", encoding="utf-8", errors="ignore") as f:
                first_line = f.readline().strip()
                # If it starts with #! it's a shebang, skip to next line
                if first_line.startswith("#!"):
                    first_line = f.readline().strip()
                # If line starts with #, use as description
                if first_line.startswith("#"):
                    return first_line.lstrip("#").strip()
                return ""
        except Exception:
            return ""

    def load_all_skills(self) -> Dict[str, Skill]:
        """Discover and load all skills into the registry.

        Loads from project-local and user-home directories. Project-local skills
        take precedence on name collisions.
        """
        skill_dirs = self.discover_skill_dirs()
        for skill_dir in skill_dirs:
            try:
                skill = self.load_skill_from_dir(skill_dir)
            except Exception as exc:
                # One broken skill (unexpected error, IO failure, etc.) must
                # not prevent the rest of the batch from loading.
                logger.warning("Failed to load skill from %s: %s", skill_dir, exc)
                continue
            if skill:
                self.registry.register(skill)
        return self.registry.list_all()
