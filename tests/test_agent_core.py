"""
Unit tests for AgentCore base class.

Tests the shared functionality between RootAgent and TaskAgent.
"""

import pytest
from unittest.mock import ANY, Mock, patch, MagicMock
from wichy.agent.core import AgentCore
from wichy.constants import ROLE_TOOL
from wichy.llm_backend import called_tool, function
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import (
    CodeModeAccess,
    CodeModePolicy,
    build_scope,
    scope_context,
)
from wichy.tools.execution import child_scope, current_scope, require_same_tools
from wichy.root_agent.root_agent import RootAgent
from wichy.tools.task.base import TaskAgent, TaskAgentDefinitionBase
from wichy.tools.codemode.tool import CodeModeTool


class ConcreteAgent(AgentCore):
    """Concrete implementation of AgentCore for testing."""

    def __init__(self):
        super().__init__()
        self._name = "TestAgent"
        self.model_str = "test-model"
        self.context = Mock()
        self.context.custom_suffix = ""
        self.context.append = Mock()
        self.tools = []

    @property
    def name(self) -> str:
        return self._name

    def _log(self, message: str) -> None:
        pass

    def _log_dict(self, data) -> None:
        pass


class _PolicyAgent(ConcreteAgent):
    """Concrete agent whose scope uses a captured Code Mode policy."""

    def _execution_scope(self, tools):

        scope = child_scope(
            current_scope(),
            tools,
            policy=getattr(self, "_tool_policy", None),
            model=self.model_str,
        )
        return require_same_tools(scope, self.tools)


class TestAgentCoreName:
    """Tests for the name property."""

    def test_name_property_returns_name(self):
        """Test that name property returns the agent name."""
        agent = ConcreteAgent()
        assert agent.name == "TestAgent"


class TestAgentCoreLogging:
    """Tests for logging methods."""

    def test_log_defaults_are_safe_no_ops(self):
        """The base logger must be callable and side-effect free, so subclasses
        that never override it still work."""
        agent = ConcreteAgent()
        assert AgentCore._log(agent, "test message") is None
        assert AgentCore._log_dict(agent, {"test": "data"}) is None


class TestAgentCoreToolCall:
    """Tests for _tool_call method."""

    def test_tool_call_returns_error_for_unknown_tool(self):
        """Test _tool_call returns error when tool not found."""
        agent = ConcreteAgent()
        mock_tool_call = Mock()
        mock_tool_call.function.name = "unknown_tool"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.id = "call-123"

        result, multimodal = agent._tool_call([], mock_tool_call)

        assert "error" not in result["content"]
        assert "no tool called" in result["content"].lower()
        assert multimodal is None

    def test_tool_call_case_insensitive_match_executes_tool(self):
        """Test _tool_call dispatches a case-insensitive name match."""
        agent = ConcreteAgent()

        mock_tool = Mock()
        mock_tool.name = "read_file"
        mock_tool.validate_and_execute = Mock(return_value="file contents")
        agent.tools = [mock_tool]

        mock_tool_call = Mock()
        mock_tool_call.function.name = "READ_FILE"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.id = "call-123"

        result, multimodal = agent._tool_call([mock_tool], mock_tool_call)

        mock_tool.validate_and_execute.assert_called_once()
        assert result["content"] == "file contents"
        assert multimodal is None

    def test_tool_call_exact_match_wins_over_case_variant(self):
        """Test _tool_call prefers the exactly named tool over a case variant."""
        agent = ConcreteAgent()

        exact_tool = Mock()
        exact_tool.name = "Read_File"
        exact_tool.validate_and_execute = Mock(return_value="EXACT")

        lower_tool = Mock()
        lower_tool.name = "read_file"
        lower_tool.validate_and_execute = Mock(return_value="LOWER")

        mock_tool_call = Mock()
        mock_tool_call.function.name = "Read_File"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.id = "call-123"

        result, multimodal = agent._tool_call([lower_tool, exact_tool], mock_tool_call)

        exact_tool.validate_and_execute.assert_called_once()
        lower_tool.validate_and_execute.assert_not_called()
        assert result["content"] == "EXACT"
        assert multimodal is None

    def test_tool_call_ambiguous_case_match_executes_nothing(self):
        """Test _tool_call refuses to dispatch when case variants conflict."""
        agent = ConcreteAgent()

        upper_tool = Mock()
        upper_tool.name = "Task"
        upper_tool.validate_and_execute = Mock(return_value="UPPER")

        lower_tool = Mock()
        lower_tool.name = "task"
        lower_tool.validate_and_execute = Mock(return_value="lower")

        mock_tool_call = Mock()
        mock_tool_call.function.name = "TASK"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.id = "call-123"

        result, multimodal = agent._tool_call([upper_tool, lower_tool], mock_tool_call)

        upper_tool.validate_and_execute.assert_not_called()
        lower_tool.validate_and_execute.assert_not_called()
        content = result["content"]
        assert "no tool called" in content.lower()
        assert '"TASK"' in content
        assert '"Task"' in content
        assert '"task"' in content
        assert multimodal is None

    def test_tool_call_unknown_tool_error_lists_available_tools(self):
        """Test _tool_call names the called tool and the available tools."""
        agent = ConcreteAgent()

        alpha = Mock()
        alpha.name = "alpha"
        beta = Mock()
        beta.name = "beta"

        mock_tool_call = Mock()
        mock_tool_call.function.name = "gamma"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.id = "call-123"

        result, multimodal = agent._tool_call([alpha, beta], mock_tool_call)

        assert result["content"] == (
            'There is no tool called "gamma". Available tools: alpha, beta.'
        )
        assert "error" not in result["content"]
        alpha.validate_and_execute.assert_not_called()
        beta.validate_and_execute.assert_not_called()
        assert multimodal is None

    def test_tool_call_unknown_tool_with_empty_tool_list(self):
        """Test _tool_call reports an empty tool list when nothing is available."""
        agent = ConcreteAgent()

        mock_tool_call = Mock()
        mock_tool_call.function.name = "anything"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.id = "call-123"

        result, multimodal = agent._tool_call([], mock_tool_call)

        assert "no tool called" in result["content"].lower()
        assert "(none)" in result["content"]
        assert multimodal is None

    def test_tool_calls_validate_and_execute(self):
        """Test _tool_call calls validate_and_execute on matching tool."""
        agent = ConcreteAgent()

        mock_tool = Mock()
        mock_tool.name = "test_tool"
        mock_tool.validate_and_execute = Mock(return_value="tool result")
        agent.tools = [mock_tool]

        mock_tool_call = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = '{"arg1": "value1"}'
        mock_tool_call.id = "call-123"

        result, multimodal = agent._tool_call([mock_tool], mock_tool_call)

        mock_tool.validate_and_execute.assert_called_once_with(
            arg1="value1",
            _can_query_results=False,
            _tool_call_id="call-123",
            _agent_id="root",
        )
        assert result["role"] == ROLE_TOOL
        assert result["tool_call_id"] == "call-123"

    def test_tool_call_injects_model_str_when_requested(self):
        """Test _tool_call injects model_str when inject_model_str=True and tool has model_str param."""
        agent = ConcreteAgent()

        mock_tool = Mock()
        mock_tool.name = "test_tool"
        mock_tool.validate_and_execute = Mock(return_value="result")
        # Mock the parameters_model to return a schema with model_str property
        mock_tool.parameters_model.model_json_schema = Mock(
            return_value={"properties": {"arg1": {}, "model_str": {}}}
        )
        agent.tools = [mock_tool]

        mock_tool_call = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = '{"arg1": "value1"}'
        mock_tool_call.id = "call-123"

        agent._tool_call([mock_tool], mock_tool_call, inject_model_str=True)

        mock_tool.validate_and_execute.assert_called_once_with(
            arg1="value1",
            model_str="test-model",
            _can_query_results=False,
            _tool_call_id="call-123",
            _agent_id="root",
        )

    def test_tool_call_does_not_inject_model_str_by_default(self):
        """Test _tool_call does not inject model_str by default."""
        agent = ConcreteAgent()

        mock_tool = Mock()
        mock_tool.name = "test_tool"
        mock_tool.validate_and_execute = Mock(return_value="result")
        agent.tools = [mock_tool]

        mock_tool_call = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = '{"arg1": "value1"}'
        mock_tool_call.id = "call-123"

        agent._tool_call([mock_tool], mock_tool_call)

        # Should not include model_str (but will include _can_query_results)
        mock_tool.validate_and_execute.assert_called_once_with(
            arg1="value1",
            _can_query_results=False,
            _tool_call_id="call-123",
            _agent_id="root",
        )


class TestAgentCoreFixMultimodalContext:
    """Tests for _fix_multimodal_context method."""

    @patch("wichy.agent.core.fix_multimodal_context")
    def test_fix_multimodal_context_returns_true_when_found(self, mock_fix):
        """Test _fix_multimodal_context returns True when content found."""
        mock_fix.return_value = True

        agent = ConcreteAgent()
        logged_messages = []
        agent._log = lambda msg: logged_messages.append(msg)

        result = agent._fix_multimodal_context()

        assert result is True
        assert "Fixed multimodal content" in logged_messages[0]
        mock_fix.assert_called_once_with(agent.context)

    @patch("wichy.agent.core.fix_multimodal_context")
    def test_fix_multimodal_context_returns_false_when_not_found(self, mock_fix):
        """Test _fix_multimodal_context returns False when no content found."""
        mock_fix.return_value = False

        agent = ConcreteAgent()
        logged_messages = []
        agent._log = lambda msg: logged_messages.append(msg)

        result = agent._fix_multimodal_context()

        assert result is False
        # No log message when not found
        assert len(logged_messages) == 0


class TestAgentCoreHandleToolsBase:
    """Tests for _handle_tools_base method."""

    def test_handle_tools_base_returns_false_when_no_tool_calls(self):
        """Test _handle_tools_base returns False when no tool calls."""
        agent = ConcreteAgent()

        mock_response = Mock()
        mock_response.finish_reason = "stop"
        mock_response.content = "response text"

        modified, multimodal = agent._handle_tools_base([], mock_response)

        assert modified is False
        assert multimodal == []

    def test_handle_tools_base_processes_tool_calls(self):
        """Test _handle_tools_base processes tool calls correctly."""
        agent = ConcreteAgent()

        # Mock tool
        mock_tool = Mock()
        mock_tool.name = "test_tool"
        mock_tool.validate_and_execute = Mock(return_value="result")
        agent.tools = [mock_tool]

        # Use a real list that tracks append calls
        context_list = []

        class MockContext:
            def append(self, msg):
                context_list.append(msg)

            def __len__(self):
                return len(context_list)

        agent.context = MockContext()

        # Mock tool call
        mock_tool_call = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.id = "call-123"
        mock_tool_call.model_dump = Mock(return_value={"id": "call-123"})

        # Mock response
        mock_response = Mock()
        mock_response.finish_reason = "tool_calls"
        mock_response.content = "thinking..."
        mock_response.tool_calls = [mock_tool_call]

        modified, multimodal = agent._handle_tools_base([mock_tool], mock_response)

        # Check that context was modified (2 messages appended)
        assert len(context_list) == 2
        assert modified is True


class TestAgentCoreGetToolDefinitions:
    """Tests for _get_tool_definitions method."""

    def test_get_tool_definitions_calls_with_tools(self):
        """Test _get_tool_definitions calls get_tool_definitions with tools."""
        agent = ConcreteAgent()
        result = agent._get_tool_definitions()
        # Result depends on tools list - empty list returns empty definitions
        assert result == []

    def test_root_agents_get_codemode_indexes_for_their_own_final_tools(
        self, tmp_path, monkeypatch
    ):
        """Two root agents expose only their own YES/ONLY script index entries."""

        monkeypatch.chdir(tmp_path)

        class ScopedTool(BaseTool):
            description = "scoped test tool"
            parameters_model = ParametersModel

            def __init__(self, name: str, access: CodeModeAccess) -> None:
                self.name = name
                self.codemode = access

            def execute(self, **kwargs) -> str:
                return "ok"

        alpha_yes = ScopedTool("alpha_yes", CodeModeAccess.YES)
        alpha_only = ScopedTool("alpha_only", CodeModeAccess.ONLY)
        beta_yes = ScopedTool("beta_yes", CodeModeAccess.YES)
        beta_only = ScopedTool("beta_only", CodeModeAccess.ONLY)

        alpha = RootAgent(
            model_str="test-model",
            tools=[_CoreProvider(), alpha_yes, alpha_only],
            print_info_lines=False,
        )
        beta = RootAgent(
            model_str="test-model",
            tools=[_CoreProvider(), beta_yes, beta_only],
            print_info_lines=False,
        )

        alpha_defs = {
            item["function"]["name"]: item for item in alpha._get_tool_definitions()
        }
        beta_defs = {
            item["function"]["name"]: item for item in beta._get_tool_definitions()
        }

        assert set(alpha_defs) == {"core_provider", "alpha_yes"}
        assert set(beta_defs) == {"core_provider", "beta_yes"}

        alpha_desc = alpha_defs["core_provider"]["function"]["description"]
        beta_desc = beta_defs["core_provider"]["function"]["description"]

        assert alpha_desc != beta_desc
        assert "- alpha_yes [YES]" in alpha_desc
        assert "- alpha_only [ONLY]" in alpha_desc
        assert "beta_yes" not in alpha_desc
        assert "beta_only" not in alpha_desc
        assert "- beta_yes [YES]" in beta_desc
        assert "- beta_only [ONLY]" in beta_desc
        assert "alpha_yes" not in beta_desc
        assert "alpha_only" not in beta_desc


# =============================================================================
# MRO-AWARE TESTS - signature compatibility between _handle_tools_base and _tool_call
# =============================================================================


class TestMROSignatureCompatibility:
    """Guards that ``_handle_tools_base`` and ``_tool_call`` stay signature-compatible.

    RootAgent and TaskAgent both route through the base.
    """

    def test_handle_tools_base_calls_tool_call_with_correct_signature(self):
        """
        Test that _handle_tools_base can call _tool_call with all parameters.

        This test verifies the actual MRO path - when _handle_tools_base
        calls self._tool_call(...), it must use a compatible signature.
        """
        agent = ConcreteAgent()
        agent.model_str = "gpt-4-turbo"

        # Track what arguments were passed to validate_and_execute
        captured_calls = []

        mock_tool = Mock()
        mock_tool.name = "test_tool"
        mock_tool.validate_and_execute = Mock(
            side_effect=lambda **kwargs: captured_calls.append(kwargs) or "result"
        )
        # Mock the parameters_model to return a schema with model_str property
        mock_tool.parameters_model.model_json_schema = Mock(
            return_value={"properties": {"arg1": {}, "model_str": {}}}
        )

        # Create a context that tracks appends
        context_messages = []

        class TrackingContext:
            def append(self, msg):
                context_messages.append(msg)

            def __len__(self):
                return len(context_messages)

        agent.context = TrackingContext()

        # Create a tool call
        mock_tool_call = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = '{"arg1": "value1"}'
        mock_tool_call.id = "call-123"
        mock_tool_call.model_dump = Mock(
            return_value={"id": "call-123", "type": "function"}
        )

        mock_response = Mock()
        mock_response.finish_reason = "tool_calls"
        mock_response.content = ""
        mock_response.tool_calls = [mock_tool_call]

        # This call goes through the actual MRO: _handle_tools_base -> self._tool_call
        # If there's a signature mismatch, this will raise TypeError
        modified, _ = agent._handle_tools_base(
            [mock_tool], mock_response, inject_model_str=True
        )

        # Verify the call succeeded without TypeError
        assert modified is True
        assert len(captured_calls) == 1
        # Verify model_str was injected (along with _can_query_results)
        assert captured_calls[0] == {
            "arg1": "value1",
            "model_str": "gpt-4-turbo",
            "_can_query_results": False,
            "_tool_call_id": "call-123",
            "_agent_id": "root",
        }

    def test_handle_tools_base_without_inject_model_str(self):
        """
        Test _handle_tools_base works correctly when inject_model_str=False.

        This tests the TaskAgent code path which passes inject_model_str=False.
        """
        agent = ConcreteAgent()
        agent.model_str = "claude-3-opus"

        captured_calls = []

        mock_tool = Mock()
        mock_tool.name = "test_tool"
        mock_tool.validate_and_execute = Mock(
            side_effect=lambda **kwargs: captured_calls.append(kwargs) or "result"
        )

        context_messages = []

        class TrackingContext:
            def append(self, msg):
                context_messages.append(msg)

            def __len__(self):
                return len(context_messages)

        agent.context = TrackingContext()

        mock_tool_call = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = '{"arg1": "value1"}'
        mock_tool_call.id = "call-456"
        mock_tool_call.model_dump = Mock(
            return_value={"id": "call-456", "type": "function"}
        )

        mock_response = Mock()
        mock_response.finish_reason = "tool_calls"
        mock_response.content = ""
        mock_response.tool_calls = [mock_tool_call]

        # Call with inject_model_str=False (TaskAgent behavior)
        modified, _ = agent._handle_tools_base(
            [mock_tool], mock_response, inject_model_str=False
        )

        assert modified is True
        assert len(captured_calls) == 1
        # Verify model_str was NOT injected (but _can_query_results is present)
        assert captured_calls[0] == {
            "arg1": "value1",
            "_can_query_results": False,
            "_tool_call_id": "call-456",
            "_agent_id": "root",
        }

    def test_handle_tools_base_multiple_tool_calls(self):
        """
        Test _handle_tools_base handles multiple tool calls through the MRO path.

        This verifies that multiple tool calls all go through correctly.
        """
        agent = ConcreteAgent()
        agent.model_str = "test-model"

        call_count = []

        mock_tool1 = Mock()
        mock_tool1.name = "tool1"
        mock_tool1.validate_and_execute = Mock(
            side_effect=lambda **kwargs: (
                call_count.append(("tool1", kwargs)) or "result1"
            )
        )
        # Mock the parameters_model to return a schema with model_str property
        mock_tool1.parameters_model.model_json_schema = Mock(
            return_value={"properties": {"x": {}, "model_str": {}}}
        )

        mock_tool2 = Mock()
        mock_tool2.name = "tool2"
        mock_tool2.validate_and_execute = Mock(
            side_effect=lambda **kwargs: (
                call_count.append(("tool2", kwargs)) or "result2"
            )
        )
        # Mock the parameters_model to return a schema with model_str property
        mock_tool2.parameters_model.model_json_schema = Mock(
            return_value={"properties": {"y": {}, "model_str": {}}}
        )

        context_messages = []

        class TrackingContext:
            def append(self, msg):
                context_messages.append(msg)

            def __len__(self):
                return len(context_messages)

        agent.context = TrackingContext()

        # Create two tool calls
        mock_tool_call1 = Mock()
        mock_tool_call1.function.name = "tool1"
        mock_tool_call1.function.arguments = '{"x": 1}'
        mock_tool_call1.id = "call-1"
        mock_tool_call1.model_dump = Mock(return_value={"id": "call-1"})

        mock_tool_call2 = Mock()
        mock_tool_call2.function.name = "tool2"
        mock_tool_call2.function.arguments = '{"y": 2}'
        mock_tool_call2.id = "call-2"
        mock_tool_call2.model_dump = Mock(return_value={"id": "call-2"})

        mock_response = Mock()
        mock_response.finish_reason = "tool_calls"
        mock_response.content = ""
        mock_response.tool_calls = [mock_tool_call1, mock_tool_call2]

        modified, _ = agent._handle_tools_base(
            [mock_tool1, mock_tool2], mock_response, inject_model_str=True
        )

        assert modified is True
        assert len(call_count) == 2
        # Both tools should receive model_str and _can_query_results
        assert call_count[0] == (
            "tool1",
            {
                "x": 1,
                "model_str": "test-model",
                "_can_query_results": False,
                "_tool_call_id": "call-1",
                "_agent_id": "root",
            },
        )
        assert call_count[1] == (
            "tool2",
            {
                "y": 2,
                "model_str": "test-model",
                "_can_query_results": False,
                "_tool_call_id": "call-2",
                "_agent_id": "root",
            },
        )


class TestSubclassIntegration:
    """RootAgent and TaskAgent can call ``_handle_tools_base`` without a signature error."""

    def test_handle_tools_base_signature_compatible_with_tool_call(self):
        """``_handle_tools_base`` calls ``_tool_call`` with the arguments its signature expects."""
        agent = ConcreteAgent()
        agent.model_str = "test-model"

        # Create a mock tool that will receive the call
        mock_tool = Mock()
        mock_tool.name = "my_tool"
        mock_tool.validate_and_execute = Mock(return_value="tool output")
        # Mock the parameters_model to return a schema with model_str property
        mock_tool.parameters_model.model_json_schema = Mock(
            return_value={"properties": {"input": {}, "model_str": {}}}
        )

        # Setup context
        context_messages = []

        class TrackingContext:
            def append(self, msg):
                context_messages.append(msg)

            def __len__(self):
                return len(context_messages)

        agent.context = TrackingContext()

        # Create a real called_tool object to simulate LLM response
        tool_call_obj = called_tool(
            id="call-test-1",
            type="function",
            function=function(name="my_tool", arguments='{"input": "test"}'),
        )

        # Create a response message
        mock_response = Mock()
        mock_response.finish_reason = "tool_calls"
        mock_response.content = ""
        mock_response.tool_calls = [tool_call_obj]

        # Raises TypeError if the signatures disagree.
        try:
            modified, _ = agent._handle_tools_base(
                [mock_tool], mock_response, inject_model_str=True
            )
            # Success means signature is compatible
            assert modified is True
        except TypeError as e:
            pytest.fail(f"TypeError raised - signature mismatch: {e}")

    def test_tool_call_accepts_inject_model_str_keyword_arg(self):
        """``_tool_call`` accepts ``inject_model_str`` as a keyword argument."""
        agent = ConcreteAgent()
        agent.model_str = "test-model"

        mock_tool = Mock()
        mock_tool.name = "test_tool"
        mock_tool.validate_and_execute = Mock(return_value="result")
        # Mock the parameters_model to return a schema with model_str property
        mock_tool.parameters_model.model_json_schema = Mock(
            return_value={"properties": {"model_str": {}}}
        )

        mock_tool_call = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.id = "call-123"

        # Call with inject_model_str as keyword argument
        # This must work for _handle_tools_base to work correctly
        result, _ = agent._tool_call([mock_tool], mock_tool_call, inject_model_str=True)

        assert result["role"] == ROLE_TOOL
        mock_tool.validate_and_execute.assert_called_once_with(
            model_str="test-model",
            _can_query_results=False,
            _tool_call_id="call-123",
            _agent_id="root",
        )


class TestRootAgentInheritance:
    """Tests for RootAgent's use of AgentCore._handle_tools_base."""

    def test_root_agent_handle_tools_delegates_to_base(self):
        """
        Test that RootAgent.handle_tools can call _handle_tools_base with
        inject_model_str=True without TypeError.
        """

        # Create a minimal RootAgent with mocked dependencies
        mock_context = MagicMock()
        mock_context.append = Mock()
        mock_context.__len__ = Mock(return_value=1)

        mock_tool = Mock()
        mock_tool.name = "test_tool"

        with patch("wichy.root_agent.root_agent.new_context") as mock_new_context:
            mock_new_context.return_value = mock_context

            agent = RootAgent(
                model_str="gpt-4",
                tools=[mock_tool],
                name="TestRoot",
                print_info_lines=False,
            )

        # Create a mock response with tool calls
        mock_tool_call = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = '{"test": "value"}'
        mock_tool_call.id = "call-1"
        mock_tool_call.model_dump = Mock(return_value={"id": "call-1"})

        mock_response = Mock()
        mock_response.finish_reason = "tool_calls"
        mock_response.content = ""
        mock_response.tool_calls = [mock_tool_call]

        # Mock the tool's validate_and_execute
        mock_tool_instance = Mock()
        mock_tool_instance.name = "test_tool"
        mock_tool_instance.validate_and_execute = Mock(return_value="result")
        # Mock the parameters_model to return a schema with model_str property
        mock_tool_instance.parameters_model.model_json_schema = Mock(
            return_value={"properties": {"test": {}, "model_str": {}}}
        )
        agent.tools = [mock_tool_instance]

        # This should not raise TypeError
        # Tests that RootAgent can call _handle_tools_base -> _tool_call
        agent.handle_tools([mock_tool_instance], mock_response)

        # Verify tool was executed with model_str injected
        mock_tool_instance.validate_and_execute.assert_called_once()


class TestTaskAgentInheritance:
    """Tests for TaskAgent's use of AgentCore._handle_tools_base."""

    def test_task_agent_handle_tools_delegates_to_base(self):
        """
        Test that TaskAgent._handle_tools can call _handle_tools_base with
        inject_model_str=True without TypeError.
        """

        # Create a minimal task agent definition
        definition = TaskAgentDefinitionBase(
            name="TestTask",
            description="A test task agent",
            system_prompt="You are a test agent.",
            include_env_info=False,
        )

        # Mock the context handler
        mock_context = MagicMock()
        mock_context.append = Mock()
        mock_context.__len__ = Mock(return_value=2)
        mock_context.__call__ = Mock(
            return_value=[
                {"role": "system", "content": "You are a test agent."},
                {"role": "user", "content": "Do something"},
            ]
        )
        mock_context.add = Mock()

        mock_tool = Mock()
        mock_tool.name = "test_tool"

        with patch("wichy.tools.task.base.ContextHandler") as MockContextHandler:
            MockContextHandler.return_value = mock_context

            agent = TaskAgent(
                agent_definition=definition,
                prompt="Test prompt",
                model="test-model",
                all_tools_not_instantiated=[mock_tool.__class__],
            )

        # Create a mock response with tool calls
        mock_tool_call = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = '{"input": "test"}'
        mock_tool_call.id = "call-2"
        mock_tool_call.model_dump = Mock(return_value={"id": "call-2"})

        mock_response = Mock()
        mock_response.finish_reason = "tool_calls"
        mock_response.content = ""
        mock_response.tool_calls = [mock_tool_call]

        # Get the instantiated tool
        mock_tool_instance = agent.tools[0] if agent.tools else Mock()
        mock_tool_instance.name = "test_tool"
        mock_tool_instance.validate_and_execute = Mock(return_value="result")

        # This should not raise TypeError
        # Tests that TaskAgent can call _handle_tools_base -> _tool_call
        agent._handle_tools([mock_tool_instance], mock_response)

        # Verify tool was executed WITH the agent's resolved model_str (TaskAgent behavior)
        mock_tool_instance.validate_and_execute.assert_called_once_with(
            input="test",
            model_str=agent.model_str,
            _can_query_results=False,
            _tool_call_id="call-2",
            _agent_id=ANY,
        )


class TestHandleToolsBaseReasoning:
    """Tests that _handle_tools_base preserves reasoning in context."""

    def test_reasoning_appended_with_tool_calls(self):
        """When response has tool_calls and reasoning, both are persisted."""
        agent = ConcreteAgent()
        agent.context.append = Mock()
        agent.context.__len__ = Mock(return_value=0)

        # Build a mock Message with tool calls and reasoning
        mock_tool_call = Mock()
        mock_tool_call.id = "call-1"
        mock_tool_call.type = "function"
        mock_tool_call.function = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.model_dump = Mock(
            return_value={
                "id": "call-1",
                "type": "function",
                "function": {"name": "test_tool", "arguments": "{}"},
            }
        )

        mock_response = Mock()
        mock_response.finish_reason = "tool_calls"
        mock_response.content = ""
        mock_response.reasoning = "I need to use test_tool."
        mock_response.tool_calls = [mock_tool_call]

        agent._handle_tools_base([], mock_response)

        # First append is the assistant entry (before tool execution)
        call_args = agent.context.append.call_args_list[0][0][0]
        assert call_args["role"] == "assistant"
        assert call_args["tool_calls"][0]["id"] == "call-1"
        assert call_args["reasoning"] == "I need to use test_tool."

    def test_no_reasoning_key_when_absent(self):
        """When response has tool calls but no reasoning, 'reasoning' key is absent."""
        agent = ConcreteAgent()
        agent.context.append = Mock()
        agent.context.__len__ = Mock(return_value=0)

        mock_tool_call = Mock()
        mock_tool_call.id = "call-1"
        mock_tool_call.type = "function"
        mock_tool_call.function = Mock()
        mock_tool_call.function.name = "test_tool"
        mock_tool_call.function.arguments = "{}"
        mock_tool_call.model_dump = Mock(
            return_value={
                "id": "call-1",
                "type": "function",
                "function": {"name": "test_tool", "arguments": "{}"},
            }
        )

        mock_response = Mock()
        mock_response.finish_reason = "tool_calls"
        mock_response.content = ""
        mock_response.reasoning = None
        mock_response.tool_calls = [mock_tool_call]

        agent._handle_tools_base([], mock_response)

        # First append is the assistant entry (before tool execution)
        call_args = agent.context.append.call_args_list[0][0][0]
        assert "reasoning" not in call_args


class _CoreParams(ParametersModel):
    pass


class _CoreProvider(CodeModeTool):
    name = "core_provider"
    description = "marked Code Mode provider"
    parameters_model = _CoreParams
    provides_codemode = True

    @classmethod
    def is_available(cls) -> bool:
        return True

    def __init__(self, available: bool = True) -> None:
        self.is_available = lambda: available

    def execute(self, **kwargs) -> str:
        return "provider"


class _CoreOnly(BaseTool):
    name = "core_only"
    description = "script-preferred tool"
    parameters_model = _CoreParams
    codemode = CodeModeAccess.ONLY

    def __init__(self) -> None:
        self.called = False

    def execute(self, **kwargs) -> str:
        self.called = True
        return "ran"


def _core_call(name: str, call_id: str = "core-call-1"):
    return called_tool(
        id=call_id,
        type="function",
        function=function(name=name, arguments="{}"),
    )


def test_tool_call_direct_only_executes_without_provider():
    tool = _CoreOnly()
    result, multimodal = ConcreteAgent()._tool_call([tool], _core_call(tool.name))
    assert tool.called is True
    assert result["content"] == "ran"
    assert multimodal is None


def test_tool_call_direct_only_rejected_with_usable_provider():

    tool = _CoreOnly()
    provider = _CoreProvider()
    agent = _PolicyAgent()
    agent.tools = [tool, provider]
    agent._tool_policy = CodeModePolicy(True)
    result, multimodal = agent._tool_call([tool, provider], _core_call(tool.name))
    assert tool.called is False
    assert 'There is no tool called "core_only"' in result["content"]
    assert multimodal is None


def test_tool_call_recovers_from_mismatched_ambient_scope_with_captured_policy():

    tool = _CoreOnly()
    provider = _CoreProvider()
    agent = _PolicyAgent()
    agent.tools = [tool, provider]
    agent._tool_policy = CodeModePolicy(True)
    stale_scope = build_scope([_CoreOnly()], provider_present=False)
    with scope_context(stale_scope):
        result, multimodal = agent._tool_call([tool, provider], _core_call(tool.name))
    assert tool.called is False
    assert 'There is no tool called "core_only"' in result["content"]
    assert multimodal is None


def test_tool_call_direct_only_executes_with_unavailable_provider():

    tool = _CoreOnly()
    provider = _CoreProvider(available=False)
    agent = _PolicyAgent()
    agent.tools = [tool, provider]
    agent._tool_policy = CodeModePolicy(False)
    result, multimodal = agent._tool_call([tool, provider], _core_call(tool.name))
    assert tool.called is True
    assert result["content"] == "ran"
    assert multimodal is None


def test_parallel_tool_calls_keep_explicit_scope_snapshot():

    seen = []

    class ScopeTool(BaseTool):
        name = "scope_probe"
        description = "probe"
        parameters_model = ParametersModel
        codemode = CodeModeAccess.YES

        def __init__(self, label: str) -> None:
            self.label = label
            self.name = label

        def execute(self, **kwargs) -> str:
            scope = current_scope()
            seen.append(
                (
                    self.label,
                    scope.policy.provider_present if scope else None,
                    scope.model if scope else None,
                )
            )
            return "ok"

    agent = _PolicyAgent()
    agent.context = []
    agent.model_str = "model-current"
    t1, t2 = ScopeTool("one"), ScopeTool("two")
    agent.tools = [t1, t2]
    agent._tool_policy = CodeModePolicy(True)
    calls = [
        called_tool(
            id="p1", type="function", function=function(name="one", arguments="{}")
        ),
        called_tool(
            id="p2", type="function", function=function(name="two", arguments="{}")
        ),
    ]
    response = Mock()
    response.finish_reason = "tool_calls"
    response.content = ""
    response.reasoning = None
    response.tool_calls = calls

    agent._handle_tools_base([t1, t2], response)
    assert sorted(seen) == [
        ("one", True, "model-current"),
        ("two", True, "model-current"),
    ]


def test_root_scope_model_is_current_while_provider_snapshot_is_immutable(
    tmp_path, monkeypatch
):

    monkeypatch.chdir(tmp_path)

    class Provider(BaseTool):
        name = "prov"
        description = "provider"
        parameters_model = ParametersModel
        provides_codemode = True

        @classmethod
        def is_available(cls) -> bool:
            return True

        def execute(self, **kwargs) -> str:
            return "ok"

    root = RootAgent(model_str="first", tools=[Provider()], print_info_lines=False)
    assert root.provider_present is True
    first = root._execution_scope(root.tools)
    assert first.model == "first"
    root.model_str = "second"
    second = root._execution_scope(root.tools)
    assert second.model == "second"
    assert second.policy.provider_present is True
    assert second.policy is first.policy


def test_root_scope_reuses_captured_snapshot_without_rechecking_availability(
    tmp_path, monkeypatch
):

    monkeypatch.chdir(tmp_path)

    class Provider(BaseTool):
        name = "prov"
        description = "provider"
        parameters_model = ParametersModel
        provides_codemode = True

        def __init__(self) -> None:
            self.available = True

        def is_available(self) -> bool:
            return self.available

        def execute(self, **kwargs) -> str:
            return "ok"

    provider = Provider()
    root = RootAgent(model_str="m", tools=[provider], print_info_lines=False)
    first = root._execution_scope(root.tools)
    provider.available = False
    second = root._execution_scope(root.tools)
    assert first.policy.provider_present is True
    assert second.policy.provider_present is True
    assert second.policy is first.policy
