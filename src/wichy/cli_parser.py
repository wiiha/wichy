"""CLI parser - extracts argument parsing from __main__.py."""

import argparse
from dataclasses import dataclass
from typing import Optional


def _positive_int(value: str) -> int:
    """Argparse type: must be a positive integer (>= 1)."""
    ival = int(value)
    if ival < 1:
        raise argparse.ArgumentTypeError(
            f"'{value}' is not a positive integer; "
            f"--max-backend-connections must be >= 1 (or omitted for no limit)"
        )
    return ival


def _positive_int_for(flag_name: str):
    """Argparse type: must be an integer >= 1, naming the flag in errors."""

    def parse(value: str) -> int:
        try:
            ival = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"'{value}' is not an integer; {flag_name} must be >= 1"
            ) from None
        if ival < 1:
            raise argparse.ArgumentTypeError(
                f"'{value}' is not a positive integer; {flag_name} must be >= 1"
            )
        return ival

    return parse


@dataclass
class CliConfig:
    """Typed configuration from CLI arguments."""

    # Global flags
    show_log: bool = False
    list_tools: bool = False
    log_tools: bool = False
    log_agents: bool = False
    model_str: str = ""
    display_name: str = ""
    tools: str = ""
    not_tools: str = ""
    root_agent_description: str = "root-agent-code-advanced"
    load_ctx: Optional[str] = None
    last_ctx: bool = False
    no_server: bool = False
    no_mcp: bool = False
    user_first: bool = False
    seq_exec: bool = False
    max_backend_connections: Optional[int] = None
    prompt: Optional[str] = None
    auto_compact_threshold: Optional[int] = None
    compaction_strategy: Optional[str] = None
    compaction_keep_tail_items: Optional[int] = None
    server_port: Optional[int] = None
    # Subcommands
    command: Optional[str] = None

    # Subcommand: ls
    ls_command: Optional[str] = None

    # Subcommand: new (skill)
    new_command: Optional[str] = None
    new_skill_name: Optional[str] = None
    new_skill_with_script: bool = False

    # Subcommand: new (backend)
    new_backend_name: Optional[str] = None
    new_backend_base_url: Optional[str] = None
    new_backend_model: Optional[str] = None
    new_backend_api_key: Optional[str] = None
    new_backend_extra_body: Optional[str] = None
    new_backend_scope: str = "home"
    new_backend_force: bool = False

    # Subcommand: ra
    ra_template: bool = False

    # Subcommand: install
    install_command: Optional[str] = None
    install_force: bool = False

    # Subcommand: server
    server_mode: bool = False
    no_chat: bool = False


class CliParser:
    """Standalone CLI argument parser."""

    def __init__(self):
        self.parser = argparse.ArgumentParser(
            description="Agentic LLM - An interactive command-line interface for an agentic LLM that can perform tasks using available tools."
        )
        self._add_global_arguments()
        self._add_subcommands()

    def _add_global_arguments(self):
        """Add global CLI arguments."""
        self.parser.add_argument(
            "--show-log", action="store_true", help="Show logs during execution"
        )
        self.parser.add_argument(
            "--list-tools",
            action="store_true",
            help="Prints a list of all available tools.",
        )
        self.parser.add_argument(
            "--log-tools",
            action="store_true",
            help="Show tool results during execution, requires --show-log",
        )
        self.parser.add_argument(
            "--log-agents",
            action="store_true",
            help="Show agent results during execution, requires --show-log",
        )
        self.parser.add_argument(
            "-m",
            "--model-str",
            default="",
            help="Specify the model string. Format: <backend>/<model> for ollama/llama_cpp/open_router, or generic/<host>[:<port>]##<model> for OpenAI-compatible backends.",
        )
        self.parser.add_argument(
            "--name",
            dest="display_name",
            default="",
            help="Set a display name for the root agent (shown in terminal headers instead of 'Assistant')",
        )
        self.parser.add_argument(
            "--tools",
            default="",
            help=(
                "Specify which tools the root agent should have available. Comma separated list of tool names "
                + "or glob patterns (e.g. read_file,bash or browser* or *search*). "
                + "See --list-tools for all tools. Omitting this flag will give the agent access to all tools. Unless --not-tools is specified."
            ),
        )
        self.parser.add_argument(
            "--not-tools",
            default="",
            help=(
                "Specify which tools the root agent should not have available. Comma separated list of tool names "
                + "or glob patterns (e.g. browser* or *search*)."
                + " This filtering happens after --tools, i.e. --tools read_file,bash --not-tools bash -> tools = [read_file]. "
                + "See --list-tools for all tools. Omitting this flag will give the agent access to all tools. Unless --tools is specified."
            ),
        )
        self.parser.add_argument(
            "-r",
            "--root-agent-description",
            default="root-agent-basic",
            help="Specify which root agent description to use.",
        )
        self.parser.add_argument(
            "--load-ctx",
            type=str,
            help="Path to a context JSON file to resume a previous conversation.",
        )
        self.parser.add_argument(
            "--last-ctx",
            action="store_true",
            help="Load the most recently saved conversation context.",
        )
        self.parser.add_argument(
            "--no-server",
            action="store_true",
            help="Do not start the web server (graph editor, etc.)",
        )
        self.parser.add_argument(
            "--no-mcp",
            action="store_true",
            help="Do not discover or connect to MCP servers",
        )
        self.parser.add_argument(
            "--first",
            action="store_true",
            help='Let the user have the first turn. Default is that agent receives a "wake up" message, thereby getting first initiative.',
        )
        self.parser.add_argument(
            "--prompt",
            type=str,
            dest="prompt",
            help="Run in pipeline mode with the given prompt. Bypasses REPL, executes the prompt, handles tool calls and exits. Last root agent response will be sent on stdout.",
        )
        self.parser.add_argument(
            "--auto-compact",
            type=int,
            dest="auto_compact_threshold",
            help="Auto-compact context when it exceeds this number of tokens",
        )
        self.parser.add_argument(
            "--compaction-strategy",
            choices=["summary_only", "keep_tail"],
            default=None,
            help="Context compaction strategy: summary_only (default) or keep_tail (preserve recent messages, summarize the prefix)",
        )
        self.parser.add_argument(
            "--compaction-keep-tail-items",
            type=_positive_int_for("--compaction-keep-tail-items"),
            default=None,
            help="Number of recent context entries kept under the keep_tail compaction strategy (>= 1)",
        )
        self.parser.add_argument(
            "--seq-exec",
            action="store_true",
            help="Disable parallel tool execution; run one tool at a time.",
        )
        self.parser.add_argument(
            "--max-backend-connections",
            "-mbc",
            type=_positive_int,
            dest="max_backend_connections",
            default=None,
            metavar="N",
            help="Limit concurrent llm_backend.call() invocations to N. "
            "Requests beyond N block until a slot is free. "
            "Default: unlimited. Sensible value to match existing parallelism: 8.",
        )

    def _add_subcommands(self):
        """Add subcommands."""
        subparsers = self.parser.add_subparsers(
            dest="command", help="Available sub commands"
        )

        # root agent command
        ra_parser = subparsers.add_parser("ra", help="Root Agent related commands")
        ra_parser.add_argument(
            "-t",
            "--template",
            action="store_true",
            help="Print the root agent description template to stdout. Can be piped to file. Your own root agents live in (~/).wichy/root_agent_defs",
        )

        # new command
        new_parser = subparsers.add_parser("new", help="Create new resources")
        new_subparsers = new_parser.add_subparsers(
            dest="new_command", help="new subcommands"
        )
        new_skill_parser = new_subparsers.add_parser(
            "skill", help="Create a new skill in ~/.wichy/skills/"
        )
        new_skill_parser.add_argument(
            "-n",
            "--name",
            type=str,
            required=True,
            help="Name of the skill (will be used as directory name)",
        )
        new_skill_parser.add_argument(
            "--with-script",
            action="store_true",
            help="Also create a placeholder script in the skill's scripts/ directory",
        )

        # new backend command
        new_backend_parser = new_subparsers.add_parser(
            "backend",
            help="Add a new config backend entry to settings.yaml",
        )
        new_backend_parser.add_argument(
            "-n",
            "--name",
            type=str,
            required=True,
            help="Backend alias name (kebab-case). Use with: wichy -m config/<name>",
        )
        new_backend_parser.add_argument(
            "--base-url",
            type=str,
            required=True,
            help="OpenAI-compatible endpoint URL (e.g. http://localhost:8080/v1)",
        )
        new_backend_parser.add_argument(
            "--model",
            type=str,
            required=True,
            help="Model name the API expects (e.g. llama-3-70b)",
        )
        new_backend_parser.add_argument(
            "--api-key",
            type=str,
            default=None,
            help="API key string. Supports ${ENV_VAR} interpolation. "
            "If omitted, falls back to openai_api_key at runtime.",
        )
        new_backend_parser.add_argument(
            "--extra-body",
            type=str,
            default=None,
            help="Optional JSON string forwarded as extra_body to the API. "
            'E.g. \'{"provider": {"allow_fallbacks": true}}\'',
        )
        new_backend_parser.add_argument(
            "--scope",
            type=str,
            default="home",
            choices=["home", "project"],
            help="Where to save: 'home' (~/.wichy/settings.yaml) or "
            "'project' (./.wichy/settings.yaml). Default: home.",
        )
        new_backend_parser.add_argument(
            "--force",
            action="store_true",
            help="Overwrite if the alias already exists in the target file.",
        )

        # ls command
        ls_parser = subparsers.add_parser("ls", help="List things related to Wichy")
        ls_subparsers = ls_parser.add_subparsers(
            dest="ls_command", help="ls subcommands"
        )
        ls_subparsers.add_parser("ra", help="List available root agent descriptions")
        ls_subparsers.add_parser("tools", help="List available tools")
        ls_subparsers.add_parser(
            "ctx", help="List previous contexts in closest .wichy folder"
        )
        ls_subparsers.add_parser(
            "skills", help="List available skills in ~/.wichy/skills/"
        )
        ls_subparsers.add_parser("sa", help="List available sub agents")
        # install command
        install_parser = subparsers.add_parser(
            "install", help="Install Wichy components"
        )
        install_subparsers = install_parser.add_subparsers(
            dest="install_command", help="install subcommands"
        )
        hooks_parser = install_subparsers.add_parser(
            "hooks", help="Install default hooks file"
        )
        hooks_parser.add_argument(
            "--force",
            action="store_true",
            help="Overwrite existing hooks file if it exists",
        )
        skills_parser = install_subparsers.add_parser(
            "skills", help="Install default skills"
        )
        skills_parser.add_argument(
            "--force",
            "-f",
            action="store_true",
            help="Force reinstall (overwrite existing default skills)",
        )

        mcp_parser = install_subparsers.add_parser(
            "mcp", help="Install example MCP server configuration"
        )
        mcp_parser.add_argument(
            "--force",
            action="store_true",
            help="Overwrite existing MCP config if it exists",
        )

        sub_agents_parser = install_subparsers.add_parser(
            "sub-agents", help="Install default sub agent template"
        )
        sub_agents_parser.add_argument(
            "--force",
            action="store_true",
            help="Overwrite existing sub agent template if it exists",
        )

        # server mode command
        server_parser = subparsers.add_parser(
            "server",
            help="Run Wichy in server mode, no repl, exposing a REST API instead.",
        )
        server_parser.add_argument(
            "--no-chat",
            action="store_true",
            help="Skip initializing the chat GUI and its poller",
        )
        server_parser.add_argument(
            "--port",
            type=int,
            default=None,
            help="Port to run the server on (default: WICHY_SERVER_PORT or 7891)",
        )

    def parse(self, args=None) -> CliConfig:
        """
        Parse command line arguments.

        Args:
            args: Optional list of arguments (for testing). Defaults to sys.argv.

        Returns:
            CliConfig object with parsed configuration.
        """
        parsed = self.parser.parse_args(args)

        config = CliConfig(
            show_log=parsed.show_log,
            list_tools=parsed.list_tools,
            log_tools=parsed.log_tools,
            log_agents=parsed.log_agents,
            model_str=parsed.model_str,
            display_name=parsed.display_name,
            tools=parsed.tools,
            not_tools=parsed.not_tools,
            root_agent_description=parsed.root_agent_description,
            load_ctx=parsed.load_ctx,
            last_ctx=parsed.last_ctx,
            no_server=parsed.no_server,
            no_mcp=parsed.no_mcp,
            command=parsed.command,
            ls_command=getattr(parsed, "ls_command", None),
            new_command=getattr(parsed, "new_command", None),
            ra_template=getattr(parsed, "template", False),
            user_first=parsed.first,
            prompt=getattr(parsed, "prompt", None),
            auto_compact_threshold=getattr(parsed, "auto_compact_threshold", None),
            compaction_strategy=getattr(parsed, "compaction_strategy", None),
            compaction_keep_tail_items=getattr(
                parsed, "compaction_keep_tail_items", None
            ),
            seq_exec=parsed.seq_exec,
            max_backend_connections=getattr(parsed, "max_backend_connections", None),
            install_command=getattr(parsed, "install_command", None),
            install_force=getattr(parsed, "force", False),
        )

        # Extract new skill details if applicable
        if parsed.command == "new" and parsed.new_command == "skill":
            config.new_skill_name = parsed.name
            config.new_skill_with_script = parsed.with_script

        # Extract new backend details if applicable
        if parsed.command == "new" and parsed.new_command == "backend":
            config.new_backend_name = parsed.name
            config.new_backend_base_url = parsed.base_url
            config.new_backend_model = parsed.model
            config.new_backend_api_key = getattr(parsed, "api_key", None)
            config.new_backend_extra_body = getattr(parsed, "extra_body", None)
            config.new_backend_scope = getattr(parsed, "scope", "home")
            config.new_backend_force = getattr(parsed, "force", False)

        if parsed.command == "server":
            config.server_mode = True
            config.no_chat = getattr(parsed, "no_chat", False)
            config.server_port = getattr(parsed, "port", None)

        return config

    def print_usage(self):
        """Print usage information."""
        self.parser.print_usage()
