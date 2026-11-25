"""Tests for MCP manager."""

from unittest.mock import MagicMock

import pytest

from wichy.mcp_host.manager import MCPManager, get_mcp_manager, _reset_manager
from wichy.mcp_host.config import MCPConfig, MCPServerConfigStdio


@pytest.fixture(autouse=True)
def reset_global_manager():
    """Reset the global manager singleton between tests."""
    _reset_manager()
    yield
    _reset_manager()


class MockClient:
    """A mock MCP client for testing."""

    def __init__(self, tools=None, connect_raises=None, list_tools_raises=None):
        self._tools = tools or []
        self._connect_raises = connect_raises
        self._list_tools_raises = list_tools_raises
        self.connected = False
        self.disconnect_calls = 0

    def connect(self):
        if self._connect_raises:
            raise self._connect_raises
        self.connected = True

    def disconnect(self):
        self.disconnect_calls += 1
        self.connected = False

    def list_tools(self):
        if self._list_tools_raises:
            raise self._list_tools_raises
        return self._tools


class TestMCPManagerInit:
    """Test MCPManager initialization."""

    def test_default_init(self):
        """Manager initializes with empty state."""
        manager = MCPManager()
        assert manager._config is None
        assert manager._clients == {}

    def test_init_with_config(self):
        """Manager can be initialized with a pre-built config."""
        config = MCPConfig(
            mcpServers={
                "test": MCPServerConfigStdio(transport="stdio", command="python"),
            }
        )
        manager = MCPManager(config=config)
        assert manager._config is config


class TestMCPManagerHasServersConfigured:
    """Test has_servers_configured method."""

    def test_no_servers_configured(self):
        """Returns False when no servers are in config."""
        manager = MCPManager(config=MCPConfig())
        assert manager.has_servers_configured() is False

    def test_servers_configured(self):
        """Returns True when servers exist in config."""
        config = MCPConfig(
            mcpServers={
                "test": MCPServerConfigStdio(transport="stdio", command="python"),
            }
        )
        manager = MCPManager(config=config)
        assert manager.has_servers_configured() is True

    def test_all_servers_disabled_still_configured(self):
        """Returns True even if all servers are disabled (checks configuration, not enabled state)."""
        config = MCPConfig(
            mcpServers={
                "test": MCPServerConfigStdio(
                    transport="stdio", command="python", disabled=True
                ),
            }
        )
        manager = MCPManager(config=config)
        assert manager.has_servers_configured() is True

    def test_lazy_config_loading(self):
        """When config is None, should load config lazily on first call."""
        manager = MCPManager()
        # Should not raise — should call load_mcp_config() which returns empty config
        result = manager.has_servers_configured()
        assert isinstance(result, bool)

    def test_no_reload_when_config_set(self):
        """When config is already set, should not re-load it."""
        config = MCPConfig(
            mcpServers={
                "test": MCPServerConfigStdio(transport="stdio", command="python"),
            }
        )
        manager = MCPManager(config=config)
        # Call twice — config should be the same object
        manager.has_servers_configured()
        assert manager._config is config


class TestMCPManagerConnectAll:
    """Test connect_all method."""

    def test_skip_disabled_servers(self):
        """Disabled servers should be skipped."""
        config = MCPConfig(
            mcpServers={
                "disabled_srv": MCPServerConfigStdio(
                    transport="stdio", command="python", disabled=True
                ),
            }
        )
        manager = MCPManager(config=config)
        manager.connect_all()
        assert "disabled_srv" not in manager._clients

    def test_graceful_degradation_on_connect_failure(self):
        """Connect failures should be logged but not crash."""
        config = MCPConfig(
            mcpServers={
                "bad_server": MCPServerConfigStdio(
                    transport="stdio", command="nonexistent_command"
                ),
            }
        )
        manager = MCPManager(config=config)
        manager.connect_all()
        assert "bad_server" not in manager._clients


class TestMCPManagerDiscoverAllTools:
    """Test discover_all_tools method."""

    def test_discover_tools_with_collision(self):
        """Tools colliding with native tools should be skipped."""
        config = MCPConfig()
        manager = MCPManager(config=config)

        mock_client = MockClient(
            tools=[
                {
                    "name": "echo",
                    "description": "Echo tool",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"msg": {"type": "string"}},
                    },
                },
                {
                    "name": "unique_tool",
                    "description": "Unique tool",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"arg": {"type": "string"}},
                    },
                },
            ]
        )
        manager._clients = {"test": mock_client}

        native_names = {"read_file", "test_echo", "write_file"}
        tools = manager.discover_all_tools(native_names)

        tool_names = [t.name for t in tools]
        assert "test_echo" not in tool_names
        assert "test_unique_tool" in tool_names

    def test_discover_tools_from_multiple_servers(self):
        """Should collect tools from all connected servers."""
        config = MCPConfig()
        manager = MCPManager(config=config)

        client1 = MockClient(
            tools=[
                {"name": "search", "description": "Search", "inputSchema": {}},
            ]
        )
        client2 = MockClient(
            tools=[
                {"name": "weather", "description": "Weather", "inputSchema": {}},
            ]
        )
        manager._clients = {"srv1": client1, "srv2": client2}

        tools = manager.discover_all_tools(set())
        tool_names = [t.name for t in tools]
        assert "srv1_search" in tool_names
        assert "srv2_weather" in tool_names

    def test_discover_tools_continues_on_list_tools_error(self):
        """If one server's list_tools fails, other servers should still be discovered."""
        config = MCPConfig()
        manager = MCPManager(config=config)

        failing_client = MockClient(list_tools_raises=RuntimeError("server down"))
        working_client = MockClient(
            tools=[
                {"name": "ok_tool", "description": "OK tool", "inputSchema": {}},
            ]
        )
        manager._clients = {"bad": failing_client, "good": working_client}

        tools = manager.discover_all_tools(set())
        tool_names = [t.name for t in tools]
        assert "bad" not in str(tool_names)  # bad server contributed nothing
        assert "good_ok_tool" in tool_names  # good server still discovered


class TestMCPManagerConnectAndDiscover:
    """Test the connect_and_discover convenience method."""

    def test_connect_and_discover_calls_both(self):
        """connect_and_discover should call connect_all then discover_all_tools."""
        config = MCPConfig(
            mcpServers={
                "test": MCPServerConfigStdio(
                    transport="stdio", command="python", disabled=True
                ),
            }
        )
        manager = MCPManager(config=config)
        # Disabled server → connect_all adds no clients → discover returns []
        tools = manager.connect_and_discover(set())
        assert tools == []


class TestMCPManagerDisconnectAll:
    """Test disconnect_all method."""

    def test_disconnect_all_calls_disconnect_on_each_client(self):
        """disconnect_all should call disconnect() on each client before clearing."""
        config = MCPConfig()
        manager = MCPManager(config=config)
        mock_client = MagicMock()
        manager._clients = {"test": mock_client}
        manager.disconnect_all()
        mock_client.disconnect.assert_called_once()
        assert len(manager._clients) == 0

    def test_disconnect_all_best_effort(self):
        """disconnect_all should not raise even if disconnect fails."""
        config = MCPConfig()
        manager = MCPManager(config=config)
        failing_client = MagicMock()
        failing_client.disconnect.side_effect = RuntimeError("disconnection failed")
        manager._clients = {"bad": failing_client}
        manager.disconnect_all()
        assert len(manager._clients) == 0


class TestMCPManagerSingleton:
    """Test the global singleton pattern."""

    def test_get_mcp_manager_returns_same_instance(self):
        """get_mcp_manager should return the same instance on repeated calls."""
        m1 = get_mcp_manager()
        m2 = get_mcp_manager()
        assert m1 is m2

    def test_reset_manager_creates_new_instance(self):
        """_reset_manager should allow a fresh instance."""
        m1 = get_mcp_manager()
        _reset_manager()
        m2 = get_mcp_manager()
        assert m1 is not m2


class TestMCPManagerRetention:
    """Test retained discovered tools across discovery and lifecycle."""

    @staticmethod
    def _tool(name):
        return {"name": name, "description": name, "inputSchema": {}}

    def test_discovered_tools_returns_same_instances_in_a_copy(self):
        """discovered_tools returns the same proxies in a fresh list."""
        manager = MCPManager(config=MCPConfig())
        manager._clients = {"srv": MockClient(tools=[self._tool("alpha")])}

        result = manager.discover_all_tools(set())
        retained = manager.discovered_tools()

        assert len(retained) == len(result)
        assert all(a is b for a, b in zip(retained, result))
        assert retained is not manager._discovered_tools

        retained.append(MockClient())
        assert len(manager._discovered_tools) == len(result)

    def test_discover_replaces_retained_list(self):
        """A second discovery replaces, never extends, the retained list."""
        manager = MCPManager(config=MCPConfig())

        manager._clients = {"srv1": MockClient(tools=[self._tool("first")])}
        manager.discover_all_tools(set())

        manager._clients = {"srv2": MockClient(tools=[self._tool("second")])}
        second = manager.discover_all_tools(set())

        retained = manager.discovered_tools()
        assert retained == second
        assert [t.name for t in retained] == ["srv2_second"]

    def test_disconnect_all_clears_retained_tools(self):
        """disconnect_all empties the retained discovery list."""
        manager = MCPManager(config=MCPConfig())
        manager._clients = {"srv": MockClient(tools=[self._tool("alpha")])}
        manager.discover_all_tools(set())
        assert manager.discovered_tools()

        manager.disconnect_all()
        assert manager.discovered_tools() == []

    def test_reset_manager_clears_retained_tools(self):
        """_reset_manager clears the retained list via disconnect_all."""
        manager = get_mcp_manager()
        manager._clients = {"srv": MockClient(tools=[self._tool("alpha")])}
        manager.discover_all_tools(set())
        assert manager.discovered_tools()

        _reset_manager()
        assert manager.discovered_tools() == []

    def test_connect_all_disconnects_existing_client(self, monkeypatch):
        """Repeated discovery disconnects the replaced client first."""
        config = MCPConfig(
            mcpServers={
                "srv": MCPServerConfigStdio(transport="stdio", command="python"),
            }
        )
        manager = MCPManager(config=config)
        first = MockClient()
        manager._clients = {"srv": first}

        monkeypatch.setattr(
            "wichy.mcp_host.manager.MCPClient",
            lambda name, server_config: MockClient(),
        )

        manager.connect_all()

        assert first.disconnect_calls == 1
        assert manager._clients["srv"] is not first

    def test_partial_pass_replaces_retained_tools(self):
        """A partial discovery replaces the retained list with successes only."""
        manager = MCPManager(config=MCPConfig())
        manager._clients = {"srv": MockClient(tools=[self._tool("old")])}
        manager.discover_all_tools(set())

        manager._clients = {
            "bad": MockClient(list_tools_raises=RuntimeError("down")),
            "good": MockClient(tools=[self._tool("fresh")]),
        }
        manager.discover_all_tools(set())

        assert [t.name for t in manager.discovered_tools()] == ["good_fresh"]

    def test_fresh_manager_accessor_has_no_side_effects(self, monkeypatch):
        """A fresh manager reports no tools and loads no config on access."""
        manager = MCPManager()

        assert manager.discovered_tools() == []
        assert manager._config is None

        def fail_load():
            raise AssertionError("load_mcp_config must not be called")

        monkeypatch.setattr("wichy.mcp_host.manager.load_mcp_config", fail_load)

        assert manager.discovered_tools() == []
        assert manager._config is None

    def test_init_initializes_empty_discovered_tools(self):
        """__init__ starts with an empty retained tool list."""
        manager = MCPManager()

        assert manager._discovered_tools == []

    def test_connect_all_twice_disconnects_first_and_retains_second(self, monkeypatch):
        """Repeated connect_all disconnects the first client and retains the second."""
        config = MCPConfig(
            mcpServers={
                "srv": MCPServerConfigStdio(transport="stdio", command="python"),
            }
        )
        manager = MCPManager(config=config)
        first = MockClient(tools=[self._tool("first")])
        manager._clients = {"srv": first}
        manager.discover_all_tools(set())

        second = MockClient(tools=[self._tool("second")])
        monkeypatch.setattr(
            "wichy.mcp_host.manager.MCPClient",
            lambda name, server_config: second,
        )

        manager.connect_all()
        manager.connect_all()

        assert first.disconnect_calls == 1
        assert manager._clients["srv"] is second

        manager.discover_all_tools(set())
        assert [t.name for t in manager.discovered_tools()] == ["srv_second"]

    def test_connect_all_failure_drops_stale_client(self, monkeypatch):
        """A failed reconnect leaves no client and disconnects the stale one once."""
        config = MCPConfig(
            mcpServers={
                "srv": MCPServerConfigStdio(transport="stdio", command="python"),
            }
        )
        manager = MCPManager(config=config)
        stale = MockClient()
        manager._clients = {"srv": stale}

        monkeypatch.setattr(
            "wichy.mcp_host.manager.MCPClient",
            lambda name, server_config: MockClient(
                connect_raises=RuntimeError("connect failed")
            ),
        )

        manager.connect_all()

        assert "srv" not in manager._clients
        assert stale.disconnect_calls == 1
