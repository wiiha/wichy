"""YAML-based configuration layer for wichy.

Loads optional user-home and project-local ``settings.yaml`` files and exposes
their contents as read-only namespaced attributes on the ``settings`` singleton.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


class SettingsNamespace:
    """Read-only attribute access into a settings namespace."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = dict(data)

    def __getattr__(self, name: str) -> Any:
        try:
            return self._data[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "_data":
            super().__setattr__(name, value)
            return
        raise AttributeError("settings namespaces are read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("settings namespaces are read-only")

    def __contains__(self, name: str) -> bool:
        return name in self._data

    @property
    def data(self) -> dict[str, Any]:
        return dict(self._data)

    def __bool__(self) -> bool:
        return bool(self._data)

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self._data!r})"


def _load_yaml_file(path: Path) -> dict[str, Any]:
    """Load a single YAML settings file.

    Returns an empty dict if the file is missing or empty. Raises ``ValueError``
    if the YAML is invalid or if any top-level key is not a namespace mapping.
    """
    if not path.exists():
        return {}

    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML in settings file {path}: {exc}") from exc

    if raw is None:
        return {}

    if not isinstance(raw, dict):
        raise ValueError(
            f"settings file {path} must contain a YAML mapping at the top level"
        )

    for key, value in raw.items():
        if not isinstance(value, dict):
            raise ValueError(
                f"settings file {path}: top-level key {key!r} must be a namespace (mapping)"
            )

    return raw


_DEEP_MERGE_NAMESPACE = "llm_backend"
_DEEP_MERGE_KEY = "log"


def _merge_namespace(
    namespace: str,
    home: dict[str, Any],
    project: dict[str, Any],
) -> dict[str, Any]:
    """Merge one namespace's home and project dicts.

    Most namespaces merge shallowly, one key at a time (project wins). The
    ``llm_backend`` namespace additionally deep-merges its ``log`` mapping so a
    home ``request`` and a project ``response`` both survive. Every other key
    still uses the shallow project-wins rule.
    """

    home_ns = home.get(namespace, {})
    project_ns = project.get(namespace, {})
    merged_ns = {**home_ns, **project_ns}

    if namespace == _DEEP_MERGE_NAMESPACE:
        home_log = home_ns.get(_DEEP_MERGE_KEY)
        project_log = project_ns.get(_DEEP_MERGE_KEY)
        if isinstance(home_log, dict) and isinstance(project_log, dict):
            merged_ns[_DEEP_MERGE_KEY] = {**home_log, **project_log}
    return merged_ns


def load_yaml_settings_raw(
    home_path: Path,
    project_path: Path,
) -> dict[str, dict[str, Any]]:
    """Load and merge YAML settings as raw dicts.

    ``project_path`` values override ``home_path`` values at the namespace key
    level. The ``llm_backend.log`` mapping is deep-merged key-by-key so that a
    home value for one log key and a project value for another both survive
    (project wins on conflicts). All other namespaces keep the shallow
    namespace-key merge. Raises before returning anything on invalid input, so
    callers may treat a returned dict as complete.
    """
    home = _load_yaml_file(home_path)
    project = _load_yaml_file(project_path)

    merged: dict[str, Any] = {}
    for namespace in {*home, *project}:
        merged[namespace] = _merge_namespace(namespace, home, project)
    return merged


def load_yaml_settings(
    home_path: Path,
    project_path: Path,
) -> dict[str, SettingsNamespace]:
    """Load and merge YAML settings as read-only namespaces."""
    return namespaces_from_raw(load_yaml_settings_raw(home_path, project_path))


def namespaces_from_raw(
    raw: dict[str, dict[str, Any]],
) -> dict[str, SettingsNamespace]:
    return {name: SettingsNamespace(data) for name, data in raw.items()}
