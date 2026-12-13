"""REPL - interactive read-eval-print loop for wichy."""

import sys

from prompt_toolkit import PromptSession
from rich.markdown import Markdown

from wichy.config import settings
from wichy.console import user_console
from wichy.helpers.interaction_provider import set_interaction_provider
from wichy.helpers.needs_user_attention import needs_user_attention
from wichy.helpers.string import strip_thinking_content
from wichy.llm_backend import (
    LLMBackendContextLimitReached,
    LLMBackendRateLimitExceeded,
    LLMBackendServerOverloaded,
    LLMBackendUnhandledException,
)
from wichy.repl_interaction_provider import REPLInteractionProvider
from wichy.root_agent.root_agent import RootAgent
from wichy.tools import kill_registry
from wichy.slash_commands import (
    ContextDropException,
    ContextResetException,
    SlashCommandChecker,
)


class Repl:
    """Interactive REPL for wichy."""

    def __init__(
        self,
        root_agent: RootAgent,
        prompt_session: PromptSession,
        cmd_checker: SlashCommandChecker,
    ):
        """
        Initialize the REPL.

        Args:
            root_agent: The RootAgent instance to process user input.
            prompt_session: PromptSession for user input with history and completion.
            cmd_checker: SlashCommandChecker for handling slash commands.
        """
        self.root_agent = root_agent
        self.prompt_session = prompt_session
        self.cmd_checker = cmd_checker
        set_interaction_provider(REPLInteractionProvider())

    def run(self) -> None:
        """Run the interactive REPL loop."""
        if self.root_agent.agent_has_first_initiative:
            try:
                # Execute the "wake up" message for the agent to go first
                self._print_separator()
                with kill_registry.repl_interrupt_guard(
                    on_kill=self._print_killed_notice
                ):
                    result = self.root_agent.process(settings.wake_up_message)
                if not self._root_turn_was_stopped():
                    result = strip_thinking_content(result)
                    self._print_assistant_response(result)
            except Exception as e:
                user_console.print(
                    "[red bold]Error:[/red bold] during first agent run: "
                    + str(e)
                    + "\n[blue bold]Info:[/blue bold] Will continue to main agent loop."
                )

        while True:
            try:
                self._print_user_prompt()
                needs_user_attention()
                user_console.flush()
                with user_console.paused():
                    line = self.prompt_session.prompt("> ")
                possible_cmd = self.cmd_checker.check_command(line)
                if possible_cmd is not None:
                    user_console.print(possible_cmd)
                    continue
                # Skip empty or whitespace-only input
                if not line.strip():
                    continue
                self._print_separator()
                with kill_registry.repl_interrupt_guard(
                    on_kill=self._print_killed_notice
                ):
                    result = self.root_agent.process(line)
                if self._root_turn_was_stopped():
                    continue
                result = strip_thinking_content(result)
                self._print_assistant_response(result)
            except ContextResetException as e:
                with kill_registry.repl_interrupt_guard(
                    on_kill=self._print_killed_notice
                ):
                    self.root_agent.reset_context(strategy=e.strategy)
                continue
            except ContextDropException:
                self.root_agent.drop_last_context_entry()
                continue
            except LLMBackendContextLimitReached as e:
                user_console.print(
                    "[red bold]Error:[/red bold] "
                    + str(e)
                    + "\n[green bold]Tip:[/green bold] Try dropping some messages or summarizing using slash commands."
                )
                continue
            except LLMBackendRateLimitExceeded as e:
                user_console.print(
                    "[red bold]Error:[/red bold] "
                    + str(e)
                    + "\n[green bold]Tip:[/green bold] Rate limit reached. Please wait a moment before sending more requests."
                )
                continue
            except LLMBackendUnhandledException as e:
                user_console.print("[red bold]Error:[/red bold] " + str(e))
                continue
            except LLMBackendServerOverloaded as e:
                user_console.print(
                    "[red bold]Error:[/red bold] "
                    + str(e)
                    + "\n[green bold]Tip:[/green bold] The server is overloaded. Please wait a moment before sending more requests."
                )
                continue
            except KeyboardInterrupt:
                continue
            except EOFError:
                user_console.print("\nexiting...")
                user_console.flush()
                sys.exit(0)

    def _root_turn_was_stopped(self) -> bool:
        """Return True only when the root agent reports a stopped turn."""
        accessor = getattr(self.root_agent, "_last_turn_was_stopped", None)
        if not callable(accessor):
            return False
        return accessor() is True

    def _print_killed_notice(self, killed: list) -> None:
        """Print the Ctrl+C kill notice (one line, tool names included)."""
        names = ", ".join(f"{entry.get('tool_name', 'tool')}(...)" for entry in killed)
        user_console.print(
            f"[yellow]Killed {len(killed)} running tool call(s):[/yellow] {names}"
        )

    def _print_user_prompt(self) -> None:
        """Print the user prompt header."""
        user_console.print(Markdown("\n\n---\n\n### User"))

    def _print_separator(self) -> None:
        """Print separator after user input."""
        user_console.print(Markdown("---"))

    def _print_assistant_response(self, content: str) -> None:
        """Print the assistant's response as markdown."""
        user_console.print(Markdown(f"\n---\n\n### {self.root_agent.display_name}\n"))
        markdown = Markdown(content)
        user_console.print(markdown)
