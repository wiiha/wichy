"""Pytest fixtures for wichy tests."""

import pytest
from wichy.tools.registry import get_registry_copy, restore_registry


@pytest.fixture(autouse=True)
def isolated_tool_registry():
    """Keep the process-global tool registry isolated per test.

    A ``BaseTool`` subclass registers itself by name at class-definition
    time. A test that defines such a class inside itself would otherwise
    leave a stale entry that shadows a real tool for every later test.
    Snapshot before, restore after: only changes made DURING the test are
    reverted, so intentional in-test registrations still hold for that
    test's own assertions.
    """
    saved_state = get_registry_copy()
    yield
    restore_registry(saved_state)
