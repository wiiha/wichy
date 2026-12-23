from __future__ import annotations

import random
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional, Type

from pydantic import BaseModel
from rich.console import Console
from rich.markdown import Markdown

from wichy.console import user_console
from wichy.constants import HIDE_FROM_LLM_PREFIX
from wichy.hooks.executor import HookExecutor
from wichy.tools import kill_registry
from wichy.tools.codemode.access import CodeModeAccess
from wichy.tools.schema import filter_schema
from wichy.tools.errors import format_error, format_tool_killed
from wichy.tools.registry import ToolMeta

console_tool_result = Console(quiet=True)


class ParametersModel(BaseModel):
    def info(self) -> str:
        """
        Generates a human readable string of the parameters
        that the model contains. Implementation is up to each
        tools parameters model.

        :return: Printable human readable string of the params.
        :rtype: str
        """
        return ""


class BaseTool(ABC, metaclass=ToolMeta):
    """Base class for all tools in the agent system."""

    name: str
    description: str
    description_long: Optional[str] = None
    """
    If a tool contains both a description and description_long. Then description_long
    will be passed to the LLM and description will be shown in the tool listing for
    the user.
    """
    #: True for the task tool: its kill record gets the longer async-raise
    #: grace, because the cascade kill is tried first.
    is_task_agent_tool: bool = False
    parameters_model: Type[ParametersModel]
    # -------------------------------------------------------------------------
    # Result offload control
    # -------------------------------------------------------------------------
    # Set to True to opt in to result offloading for this tool
    # Default is False (offloading disabled)
    enable_result_offload: bool = False

    # Tools exposed via the server API need an explicit caller verification
    # flag. A tool opts out by setting this to False when it is safe to run
    # unattended. Unknown / dynamically loaded tools inherit True.
    needs_verification_in_api: bool = True

    #: Whether a Code Mode script may call this tool. NO hides it from scripts;
    #: YES exposes it; ONLY exposes it to scripts and hides it from the model.
    #: The exposure of an ONLY tool is context-dependent: when no usable Code
    #: Mode provider exists, it falls back to being directly exposed.
    codemode: CodeModeAccess = CodeModeAccess.NO

    #: Whether this tool provides Code Mode itself. Used to decide the exposure
    #: of ONLY tools for a given final tool list.
    provides_codemode: bool = False

    #: Explicit opt-in for execute() consuming the trusted host model as a
    #: private ``model_str`` execution kwarg. ``None`` infers the existing
    #: hidden native ``model_str`` parameter convention; ``False`` forbids
    #: forwarding even when a schema happens to have such a field. MCP
    #: proxies are never inferred as model-aware because they carry a remote
    #: input schema, and arbitrary ``**kwargs`` acceptance is not a signal.
    model_aware: Optional[bool] = None

    @classmethod
    def is_available(cls) -> bool:
        """Whether this tool is created in the current configuration."""
        return True

    @abstractmethod
    def execute(self, **kwargs) -> str:
        """Execute the tool with given parameters."""
        pass

    def to_function_definition(
        self, description: Optional[str] = None
    ) -> Dict[str, Any]:
        """Convert tool to OpenAI/Anthropic function definition format.

        ``description`` is an optional composed-description override. Calls
        without it retain the instance's normal description selection.
        """
        schema = self.parameters_model.model_json_schema()

        # Clean up the schema (remove title, etc.)
        if "title" in schema:
            del schema["title"]

        if "properties" in schema:
            props_to_del = []
            for prop_name in schema["properties"]:
                # This is to be able to define params on tools
                # and hide these params from being presented to
                # the LLM model. Not pretty but it works.
                prop = schema["properties"][prop_name]
                if "description" in prop and prop["description"].startswith(
                    HIDE_FROM_LLM_PREFIX
                ):
                    props_to_del.append(prop_name)
            for pn in props_to_del:
                del schema["properties"][pn]

            for prop_name in schema["properties"]:
                prop = schema["properties"][prop_name]
                if "anyOf" in prop:
                    non_null = [
                        branch
                        for branch in prop["anyOf"]
                        if branch.get("type") != "null"
                    ]
                    # Only flatten simple type unions. Branches that use $ref
                    # or other schema constructs must keep their anyOf intact
                    # so the schema detail is not discarded.
                    if non_null and all(
                        isinstance(branch.get("type"), str) for branch in non_null
                    ):
                        x = " or ".join(branch["type"] for branch in non_null)
                        prop["type"] = x
                        del prop["anyOf"]
                        schema["properties"][prop_name] = prop

        # Ensure 'required' field is present
        # Pydantic generates 'required' automatically based on Field(...) vs Field(default)
        if "required" not in schema and "properties" in schema:
            # If Pydantic didn't add it, create empty list (all optional)
            schema["required"] = []

        if description is None:
            description = self.description
            if self.description_long:
                description = self.description_long

        description = description.strip()

        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": description,
                "parameters": schema,
            },
        }

    def to_scoped_function_definition(self, scope: Any) -> Dict[str, Any]:
        """Convert tool to a function definition for an execution scope.

        Generic tools ignore the scope and retain their normal definition.
        Tools whose definition depends on the effective scope can override.
        """
        del scope
        return self.to_function_definition()

    def _offload_input_args(self, final_args: Dict[str, Any]) -> Dict[str, Any]:
        """Choose the args saved with this tool's offloaded result.

        A large result is written to disk and replaced in the conversation by
        a short reference; the stored record keeps the call's args so the
        result can be traced later. Override to drop or mask any arg that must
        not be written to disk, such as a script body or a secret.
        """
        return final_args

    def metadata_parameters_schema(self) -> dict[str, Any]:
        """Return a filtered, JSON-safe copy of the model-derived schema.

        A fresh ``model_json_schema()`` call is deep-copied and filtered so
        callers may mutate the result freely. Only the top-level ``title`` is
        removed: ``anyOf``/``oneOf`` are preserved rather than flattened and no
        ``required`` list is synthesized. Hidden properties are removed from
        both ``properties`` and ``required`` at every depth.
        """
        schema = self.parameters_model.model_json_schema()
        filtered = filter_schema(schema)
        filtered.pop("title", None)
        return filtered

    def metadata_input_schema(self) -> Optional[dict[str, Any]]:
        """Return the original MCP input schema, or None for native tools."""
        return None

    def _accepts_private_model(self) -> bool:
        """Whether execute() may receive the trusted host model privately.

        An explicit ``model_aware`` setting wins. Otherwise only a native tool
        (no remote input schema) whose parameters model declares ``model_str``
        with the hidden-from-LLM marker is model-aware. A remote MCP proxy is
        excluded by its input schema, so host-only model data can never cross
        the remote boundary merely because the proxy accepts ``**kwargs``.
        """
        if self.model_aware is not None:
            return self.model_aware
        if self.metadata_input_schema() is not None:
            return False
        fields = getattr(self.parameters_model, "model_fields", {})
        field = fields.get("model_str")
        description = getattr(field, "description", None)
        return isinstance(description, str) and description.startswith(
            HIDE_FROM_LLM_PREFIX
        )

    def validate_and_execute(self, **kwargs) -> str:
        """Validate parameters and execute; never lets a kill exception escape.

        Kill-exception containment: the impl completes its kill
        bookkeeping in a guarded tail; this backstop converts any
        delivery popping outside those guards. Only converts when THIS
        thread's call was kill-marked; an unrelated re-delivery (e.g. an
        inner tool's straggler surfacing here) becomes a neutral retry
        hint so nesting never mis-attributes a kill.
        """
        try:
            # Clear any stale finalize handoff left on this thread.
            kill_registry.mark_last_call_killed(False, None)
            return self._validate_and_execute_impl(**kwargs)
        except kill_registry.ToolKilledError:
            if kill_registry.last_call_was_killed():
                return format_tool_killed(
                    self.name, kill_registry.last_call_kill_reason()
                )
            return format_error(
                f"{self.name}: result was lost to a force-stop re-delivery; "
                "retry the tool call if it is still needed"
            )

    def _validate_and_execute_impl(self, **kwargs) -> str:
        """Register the call, run execute(), finalize the kill state."""
        # This will raise ValidationError if params are invalid
        # and also catch errors that are not handled by the tool
        # itself.
        res = ""
        final_args: Dict[str, Any] = {}
        execution_error: Optional[Exception] = None
        killed = False
        # None-init: a straggler re-delivery may land in this prologue.
        record: Optional[kill_registry.KillRecord] = None
        tool_call_id: Optional[str] = None
        previous_record: Optional[kill_registry.KillRecord] = None

        # Consume host-private fields before kill-record registration, hooks,
        # and public validation. The trusted host model is execution-only.
        verification_granted = kwargs.pop("_verification_granted", False) is True
        host_model = kwargs.pop("_model_str", None)
        legacy_model = kwargs.get("model_str")
        retained_model = host_model if host_model is not None else legacy_model
        can_query_results = kwargs.pop("_can_query_results", True)

        # Call id and agent id arrive as hidden kwargs and must not reach
        # pydantic validation.
        tool_call_id = kwargs.pop("_tool_call_id", None) or (
            kill_registry.generate_tool_call_id()
        )
        agent_id = kwargs.pop("_agent_id", None) or (
            kill_registry.current_agent_id() or "root"
        )
        # A nested execution coordinator may supply an already-registered
        # record. Reuse it so the identity-checked finish finds the same call.
        hook_request_stop = kwargs.pop("_hook_request_stop", None)
        if not callable(hook_request_stop):
            hook_request_stop = None
        supplied_record: Optional[kill_registry.KillRecord] = kwargs.pop(
            "_registry_record", None
        )
        if supplied_record is not None:
            record = supplied_record
            tool_call_id = record.tool_call_id
            # A supplied record is a nested/reused call record: it never
            # inherits a direct-call verification grant.
            record.verification_granted = False
        else:
            # Register before validation starts, so a kill can arrive at any
            # point of this call's life (hooks / verification included).
            record = kill_registry.register(
                tool_call_id=tool_call_id,
                tool_name=self.name,
                arguments=kwargs,
                agent_id=agent_id,
                in_task_agent_frame=self.is_task_agent_tool,
            )
            # Only the approved direct call's own freshly registered record
            # carries the grant. Nested records never inherit it.
            record.verification_granted = verification_granted
        # Expose the record to execute() via a thread-local: tools like
        # task/bash attach their spawned agent/process to it so kills
        # can reach them. Saved/restored around execute() for nesting.
        previous_record = kill_registry.current_record()
        kill_registry.set_current_record(record)

        # try/finally: the record MUST leave the registry however this method
        # ends. The finally body stays tiny -- an async-kill straggler landing
        # there would escape both except handlers.
        try:
            try:
                validated_params = self.parameters_model(**kwargs)
                cmd_info = validated_params.info()
                if cmd_info != "":
                    cmd_info = " [pre]" + cmd_info + "[/pre]"
                user_console.print(
                    f"[dim][bold]→[/bold] Calling tool:[/dim] [bold]{self.name}[/bold][dim]{cmd_info}[/dim]"
                )

                # Run pre-tool hooks
                pre_result = HookExecutor.run_pre_hooks(
                    self,
                    self.name,
                    validated_params.model_dump(),
                    **(
                        {"hook_request_stop": hook_request_stop}
                        if hook_request_stop is not None
                        else {}
                    ),
                )

                # If pre-hook denied execution, return error immediately
                if not pre_result.approved:
                    res = format_error(
                        pre_result.error_message
                        or f"{self.name}: Hook denied execution"
                    )
                    user_console.print(
                        f"[red bold]✗[/red bold] tool {self.name} denied by hook"
                    )
                else:
                    # Use modified input if hooks changed it, otherwise use original
                    if pre_result.modified_input:
                        # Re-validate modified input
                        validated_params = self.parameters_model(
                            **pre_result.modified_input
                        )
                        final_args = validated_params.model_dump()
                    else:
                        final_args = validated_params.model_dump()

                    start_time = time.time()
                    # Pre-start kill: never run execute(). The check reads the
                    # record object, so a re-emitted tool_call_id cannot flip
                    # this fresh call.
                    if kill_registry.record_is_killed(record):
                        res = format_tool_killed(
                            self.name, kill_registry.record_kill_reason(record)
                        )
                        user_console.print(
                            f"[yellow bold]⨯[/yellow bold] tool {self.name} killed before start"
                        )
                        killed = True
                    else:
                        killed = False
                        try:
                            call_args = dict(final_args)
                            if (
                                retained_model is not None
                                and self._accepts_private_model()
                            ):
                                call_args.pop("model_str", None)
                                call_args["model_str"] = retained_model
                            res = self.execute(**call_args)
                        except Exception as e:
                            # A force-kill delivers ToolKilledError here; any
                            # other exception is a genuine failure. The kill mark
                            # decides the final result below.
                            execution_error = e
                            res = format_error(f"{self.name}: {type(e).__name__}: {e}")
                            user_console.print(
                                f"[red bold]✗[/red bold] tool {self.name} failed"
                            )

                    # Calculate execution time
                    end_time = time.time()
                    execution_time = end_time - start_time

                    # Killed mid-execute: swap in the kill string and drop the
                    # partial output (the user stopped the call, the tool did
                    # not fail). This precedes the offload block so the nudge is
                    # never offloaded out of context.
                    if not killed and kill_registry.record_is_killed(record):
                        execution_error = None
                        killed = True
                        res = format_tool_killed(
                            self.name, kill_registry.record_kill_reason(record)
                        )
                        user_console.print(
                            f"[yellow bold]⨯[/yellow bold] tool {self.name} killed by user"
                        )

                    # Calculate result size metrics
                    char_count = len(res)
                    token_estimate = (
                        char_count // 4
                    )  # rough estimate: 1 token ≈ 4 chars

                    # A kill landing after the swap above but before this print
                    # must not produce a green "completed" line.
                    late_kill = (
                        not execution_error
                        and not killed
                        and (kill_registry.record_is_killed(record))
                    )
                    if late_kill:
                        user_console.print(
                            f"[yellow bold]⨯[/yellow bold] tool {self.name} killed by user"
                        )
                    elif not execution_error and not killed:
                        msg = f"[green bold]✓[/green bold] tool {self.name} completed"
                        size_info = f" [dim]({char_count} chars, ~{token_estimate} tokens)[/dim]"
                        if execution_time > 3:
                            if execution_time > 60:
                                minutes = int(execution_time // 60)
                                seconds = int(execution_time % 60)
                                time_str = f"{minutes}m {seconds}s"
                            else:
                                time_str = f"{execution_time:.2f}s"
                            msg = f"{msg} in {time_str}"

                        msg = f"{msg}{size_info}"
                        user_console.print(msg)

                    # Run post-tool hooks (even on exception for logging/monitoring).
                    # killed=True lets hooks tell a user-stopped call apart
                    # from a normal success (the res is the kill notice).
                    post_result = HookExecutor.run_post_hooks(
                        self,
                        self.name,
                        final_args,
                        res,
                        error=execution_error,
                        killed=killed,
                        **(
                            {"hook_request_stop": hook_request_stop}
                            if hook_request_stop is not None
                            else {}
                        ),
                    )

                    # Use modified output if hooks changed it. A killed
                    # call's notice is never replaced: it must reach the
                    # LLM verbatim.
                    if post_result.modified_output and not killed:
                        res = post_result.modified_output

                    # ---------------------------------------------------------------------
                    # Result offload check
                    # ---------------------------------------------------------------------
                    # Never offload a killed call: its nudge must stay in context.
                    if not execution_error and not killed:
                        # Lazy import to avoid circular import with result_offload module
                        from wichy.result_offload import get_result_store, result_or_ref

                        # Clean up expired results periodically (1% chance per call)
                        if random.random() < 0.01:
                            store = get_result_store()
                            store.cleanup_expired()

                        # Apply offload logic
                        res = result_or_ref(
                            result=res,
                            tool_name=self.name,
                            input_args=self._offload_input_args(final_args),
                            model_str=retained_model,
                            enable_offload=self.enable_result_offload,
                            can_query_results=can_query_results,
                        )

            except Exception as e:
                res = format_error(f"{self.name}: {type(e).__name__}: {e}")
                user_console.print(f"[red bold]✗[/red bold] tool {self.name} failed")
        finally:
            # Straggler-safe tail: a re-delivered kill consumes itself on
            # landing, so retrying the ops is enough.
            killed_flag = False
            kill_reason = None
            for _attempt in range(3):
                try:
                    kill_registry.set_current_record(previous_record)
                    kill_registry.finish_call(tool_call_id, expected_record=record)
                    killed_flag = kill_registry.record_is_killed(record)
                    kill_reason = kill_registry.record_kill_reason(record)
                    kill_registry.mark_last_call_killed(killed_flag, kill_reason)
                    break
                except kill_registry.ToolKilledError:
                    killed_flag = False
                    kill_reason = None
            if killed_flag:
                try:
                    res = format_tool_killed(self.name, kill_reason)
                    execution_error = None
                except BaseException:
                    pass

        # Log detailed error for debugging
        console_tool_result.log(
            Markdown(f"\n\n---\n\n### tool {self.name}\n\n{res}\n\n---\n\n"),
        )

        return res
