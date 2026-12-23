"""Tests for Code Mode metadata accessors and payload construction.

Covers the native and MCP schema accessors on ``BaseTool``/``MCPToolProxy``
and ``wichy.tools.codemode.metadata.build_description``. Every test supplied
here uses entries and definitions built in the test; no live lookup is
performed (that belongs to Stage 3).
"""

from __future__ import annotations

import copy
import json
from typing import Literal, Optional, Union

import pytest
from pydantic import Field

from wichy.constants import HIDE_FROM_LLM_PREFIX
from wichy.mcp_host.tool_proxy import MCPToolProxy
from wichy.tools.base import BaseTool, ParametersModel
from wichy.tools.codemode.access import CodeModeAccess
from wichy.tools.codemode.metadata import build_description
from wichy.tools.codemode.tool import script_entries

HIDDEN = HIDE_FROM_LLM_PREFIX


class CatParameters(ParametersModel):
    kind: Literal["cat"] = "cat"
    name: str = Field(..., description="Cat name")
    secret_cat: str = Field(..., description=HIDDEN + " cat registry record")


class DogParameters(ParametersModel):
    kind: Literal["dog"] = "dog"
    age: int = Field(..., description="Dog age")
    secret_dog: str = Field(..., description=HIDDEN + " dog registry record")


class InnerParameters(ParametersModel):
    visible: str = Field(..., description="Visible inner value")
    secret_inner: str = Field(..., description=HIDDEN + " inner tool-call id")


class NestedParameters(ParametersModel):
    branch: Union[CatParameters, DogParameters] = Field(
        ..., discriminator="kind", description="A oneOf branch"
    )
    maybe: Optional[InnerParameters] = Field(
        None, description="An anyOf branch with $ref"
    )
    hidden_top: str = Field(..., description=HIDDEN + " top-level agent id")


class NestedTool(BaseTool):
    name = "nested"
    description = "Nested schema tool"
    parameters_model = NestedParameters

    def execute(self, *args, **kwargs) -> str:
        return "nested"


class EmptyParameters(ParametersModel):
    pass


class EmptyTool(BaseTool):
    name = "empty"
    description = "No parameters"
    parameters_model = EmptyParameters

    def execute(self, *args, **kwargs) -> str:
        return "empty"


def _nested_schema() -> dict:
    return NestedTool().metadata_parameters_schema()


class TestNativeMetadataParametersSchema:
    def test_no_top_level_title(self):
        schema = _nested_schema()
        assert "title" not in schema

    def test_hidden_properties_removed_at_every_depth(self):
        schema = _nested_schema()

        # Top level property and its required entry.
        assert "hidden_top" not in schema["properties"]
        assert "hidden_top" not in schema["required"]

        # Hidden property nested directly below a property.
        inner = schema["$defs"]["InnerParameters"]
        assert "secret_inner" not in inner["properties"]
        assert "secret_inner" not in inner["required"]
        assert "visible" in inner["properties"]

        # Hidden properties on both anyOf/oneOf branch definitions.
        assert "secret_cat" not in schema["$defs"]["CatParameters"]["properties"]
        assert "secret_cat" not in schema["$defs"]["CatParameters"]["required"]
        assert "secret_dog" not in schema["$defs"]["DogParameters"]["properties"]
        assert "secret_dog" not in schema["$defs"]["DogParameters"]["required"]

    def test_anyof_and_oneof_preserved_without_flattening(self):
        schema = _nested_schema()

        branch = schema["properties"]["branch"]
        assert "oneOf" in branch
        assert branch["oneOf"] == [
            {"$ref": "#/$defs/CatParameters"},
            {"$ref": "#/$defs/DogParameters"},
        ]
        assert "anyOf" not in branch  # branch uses oneOf only

        maybe = schema["properties"]["maybe"]
        assert "anyOf" in maybe
        assert {"$ref": "#/$defs/InnerParameters"} in maybe["anyOf"]
        assert {"type": "null"} in maybe["anyOf"]
        # No flattening into a string "type" union.
        assert maybe.get("type") != "InnerParameters or null"

    def test_source_model_schema_not_mutated(self):
        tool = NestedTool()
        before = copy.deepcopy(tool.parameters_model.model_json_schema())

        first = tool.metadata_parameters_schema()
        first["properties"]["branch"]["oneOf"].clear()
        first["properties"]["unexpected"] = {"type": "string"}
        del first["$defs"]["CatParameters"]

        after = tool.parameters_model.model_json_schema()
        assert after == before
        assert "CatParameters" in after["$defs"]
        assert after["properties"]["branch"]["oneOf"]

    def test_two_results_are_independent_after_mutation(self):
        tool = NestedTool()
        first = tool.metadata_parameters_schema()
        second = tool.metadata_parameters_schema()

        first["properties"]["maybe"]["anyOf"].append({"type": "string"})
        first["$defs"]["InnerParameters"]["required"].append("injected")
        first["required"].append("injected")

        assert {"type": "string"} not in second["properties"]["maybe"]["anyOf"]
        assert "injected" not in second["$defs"]["InnerParameters"]["required"]
        assert "injected" not in second["required"]


class TestNativeMetadataInputSchema:
    def test_none_for_native_tool(self):
        assert NestedTool().metadata_input_schema() is None


# ---------------------------------------------------------------------------
# MCP fallback proxy
# ---------------------------------------------------------------------------


class ExplodingClient:
    """An MCP client whose every plausible request/call method fails loudly."""

    def __getattr__(self, name: str):
        raise AssertionError(f"MCP client attribute {name!r} accessed during metadata")


def _complex_input_schema() -> dict:
    return {
        "type": "object",
        "$defs": {
            "Payload": {
                "type": "object",
                "properties": {
                    "visible": {"type": "string", "description": "Kept"},
                    "secret_payload": {
                        "type": "string",
                        "description": HIDDEN + " result-query permission",
                    },
                },
                "required": ["visible", "secret_payload"],
            },
            "Branch": {
                "oneOf": [
                    {"type": "string"},
                    {"$ref": "#/$defs/Payload"},
                ],
            },
        },
        "properties": {
            "payload": {"$ref": "#/$defs/Payload"},
            "choice": {
                "oneOf": [{"type": "string"}, {"type": "integer"}],
                "description": "A oneOf property",
            },
            "union": {
                "anyOf": [
                    {"type": "string"},
                    {"$ref": "#/$defs/Payload"},
                    {"type": "null"},
                ],
            },
            "secret_top": {
                "type": "string",
                "description": HIDDEN + " injected model name",
            },
        },
        "required": ["payload", "secret_top"],
    }


@pytest.fixture
def complex_tool_def() -> dict:
    return {
        "name": "complex",
        "description": "Complex tool",
        "inputSchema": _complex_input_schema(),
    }


def _proxy(tool_def: dict) -> MCPToolProxy:
    return MCPToolProxy("srv", ExplodingClient(), tool_def)


class TestMCPFallbackMetadata:
    def test_callable_parameters_use_generic_arguments(self, complex_tool_def):
        proxy = _proxy(complex_tool_def)
        assert list(proxy.parameters_model.model_fields) == ["arguments"]
        # The callable schema describes the generic proxy contract.
        callable_schema = proxy.metadata_parameters_schema()
        assert "arguments" in callable_schema["properties"]

    def test_input_schema_preserves_structural_details(self, complex_tool_def):
        schema = _proxy(complex_tool_def).metadata_input_schema()

        assert "$defs" in schema
        assert schema["properties"]["payload"] == {"$ref": "#/$defs/Payload"}
        assert schema["properties"]["choice"]["oneOf"] == [
            {"type": "string"},
            {"type": "integer"},
        ]
        assert schema["$defs"]["Branch"]["oneOf"] == [
            {"type": "string"},
            {"$ref": "#/$defs/Payload"},
        ]
        assert len(schema["properties"]["union"]["anyOf"]) == 3

    def test_hidden_fields_filtered_recursively(self, complex_tool_def):
        schema = _proxy(complex_tool_def).metadata_input_schema()

        assert "secret_top" not in schema["properties"]
        assert "secret_top" not in schema["required"]
        assert "secret_payload" not in schema["$defs"]["Payload"]["properties"]
        assert schema["$defs"]["Payload"]["required"] == ["visible"]
        assert "visible" in schema["$defs"]["Payload"]["properties"]

    def test_source_snapshot_unchanged_and_copies_independent(self, complex_tool_def):
        proxy = _proxy(complex_tool_def)
        snapshot = copy.deepcopy(complex_tool_def["inputSchema"])

        first = proxy.metadata_input_schema()
        second = proxy.metadata_input_schema()

        # Source discovery input is unchanged by two accessor calls.
        assert complex_tool_def["inputSchema"] == snapshot
        assert proxy._input_schema == snapshot
        assert first == second

        # Mutating one returned copy must not affect the other or the source.
        first["properties"]["payload"]["injected"] = True
        first["$defs"]["Payload"]["required"].append("injected")
        del first["$defs"]["Payload"]["properties"]["visible"]

        assert "injected" not in second["properties"]["payload"]
        assert second["$defs"]["Payload"]["required"] == ["visible"]
        assert "visible" in second["$defs"]["Payload"]["properties"]
        assert complex_tool_def["inputSchema"] == snapshot
        assert proxy.metadata_input_schema() == second

    def test_no_network_access_for_metadata(self, complex_tool_def):
        proxy = _proxy(complex_tool_def)

        # None of these may touch the exploding client.
        assert proxy.metadata_parameters_schema()["properties"]
        assert proxy.metadata_input_schema() is not None
        payload = build_description(script_entries([proxy])[0])
        assert payload["original_name"] == "srv_complex"
        assert payload["input_schema"] == proxy.metadata_input_schema()


# ---------------------------------------------------------------------------
# build_description from supplied script entries
# ---------------------------------------------------------------------------


class AliasParameters(ParametersModel):
    value: str = Field(..., description="A value")


class AliasTool(BaseTool):
    name = "dash-name"
    description = "Short description"
    description_long = "  Long description with detail.  "
    parameters_model = AliasParameters
    codemode = CodeModeAccess.YES

    def execute(self, *args, **kwargs) -> str:
        return "alias"


class FallbackDescriptionTool(BaseTool):
    name = "fallback"
    description = "  Fallback description.  "
    parameters_model = EmptyParameters
    codemode = CodeModeAccess.YES

    def execute(self, *args, **kwargs) -> str:
        return "fallback"


class TestBuildDescription:
    def test_alias_and_original_name_from_entry(self):
        entry = script_entries([AliasTool()])[0]
        payload = build_description(entry)

        assert payload["name"] == "dash_name"
        # Exact alias, not the canonical tool name.
        assert payload["name"] != "dash-name"
        assert payload["original_name"] == "dash-name"

    def test_description_long_preferred_and_trimmed(self):
        payload = build_description(script_entries([AliasTool()])[0])
        assert payload["description"] == "Long description with detail."

    def test_description_fallback_trimmed_when_long_unset(self):
        payload = build_description(script_entries([FallbackDescriptionTool()])[0])
        assert payload["description"] == "Fallback description."

    def test_description_fallback_when_long_is_none(self):
        tool = AliasTool()
        tool.description_long = None
        payload = build_description(script_entries([tool])[0])
        assert payload["description"] == "Short description"

    def test_callable_parameters_and_non_mcp_input_schema_omitted(self):
        payload = build_description(script_entries([AliasTool()])[0])

        assert payload["parameters"] == AliasTool().metadata_parameters_schema()
        assert "arguments" not in payload["parameters"]["properties"]
        assert "input_schema" not in payload

    def test_mcp_payload_includes_optional_input_schema(self, complex_tool_def):
        proxy = _proxy(complex_tool_def)
        payload = build_description(script_entries([proxy])[0])

        assert payload["name"] == "srv_complex"
        assert payload["original_name"] == "srv_complex"
        assert list(payload["parameters"]["properties"]) == ["arguments"]
        assert payload["input_schema"] == proxy.metadata_input_schema()
        assert "$defs" in payload["input_schema"]

    def test_payload_is_json_safe(self):

        payload = build_description(script_entries([AliasTool()])[0])
        assert json.loads(json.dumps(payload)) == payload
