"""Shared isolation for task tests that touch MCP singletons."""

import pytest

from wichy.mcp_host.async_bridge import mcp_async_bridge
from wichy.mcp_host.manager import _reset_manager


@pytest.fixture(autouse=True)
def _reset_mcp_singletons():
    """Reset the manager before the bridge so no live client outlives it."""
    _reset_manager()
    mcp_async_bridge._reset_singleton()
    yield
    _reset_manager()
    mcp_async_bridge._reset_singleton()
