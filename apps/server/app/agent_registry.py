from dataclasses import dataclass


@dataclass(frozen=True)
class AgentProviderProfile:
    id: str
    name: str
    auth_required: bool
    configured: bool
    authenticated: bool
    # runtime_type is a descriptive label only (e.g. for display/notes). Chat
    # and terminal capability are independent and must be read from
    # execution_supported / terminal_supported directly, never derived from
    # this string: a provider can be chat-only, terminal-only, both, or
    # neither.
    runtime_type: str
    execution_supported: bool
    terminal_supported: bool
    # Managed Chat Agent Model + Reasoning Selection ADR
    # (docs/decisions/managed-chat-agent-model-and-reasoning-selection-adr.md
    # section 14, section 20, section 35, section 42 item 4): superseded,
    # for codex/claude_code/qwen_code/gemini_cli, as the selectable-model
    # source of truth by the new backend-owned Model Catalog
    # (model_catalog_store.py) -- selection/validation for those four
    # providers reads the catalog, never this field. Retained, not deleted:
    # it keeps serving its pre-existing, narrower informational role (the
    # read-only provider status panel) for every provider, in scope or not.
    # Whether it should eventually be removed once every consumer has
    # migrated is an explicit open question the ADR leaves for a future,
    # smaller decision (section 42 item 4) -- not resolved here.
    supported_models: tuple[str, ...] = ()
    endpoint: str | None = None
    notes: str = ""
    auth_method: str = "cli_login"
    install_instructions: tuple[str, ...] = ()
    auth_instructions: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentMetadata:
    id: str
    name: str
    status: str
    installed: bool
    authenticated: bool
    auth_type: str
    default_model: str
    is_default: bool
    last_check: str | None = None
    discovery_supported: bool = False
    executable: str | None = None
    version_args: tuple[str, ...] = ()
    providers: tuple[AgentProviderProfile, ...] = ()


AGENTS: tuple[AgentMetadata, ...] = (
    AgentMetadata(
        id="codex",
        name="Codex",
        status="ready",
        installed=True,
        authenticated=True,
        auth_type="cli",
        default_model="default",
        is_default=True,
        discovery_supported=True,
        executable="codex",
        version_args=("--version",),
        providers=(
            AgentProviderProfile(
                id="codex-cli",
                name="Codex CLI",
                auth_required=True,
                configured=True,
                authenticated=True,
                runtime_type="chat_executor",
                execution_supported=True,
                terminal_supported=True,
                supported_models=("Auto",),
                notes="Current default chat executor. Also exposes a real interactive Runtime session.",
                auth_method="cli_login",
                install_instructions=(
                    "Install the Codex CLI on the server/VPS account that runs AI Business Platform.",
                    "Verify the command is available on PATH with `codex --version`.",
                ),
                auth_instructions=(
                    "Sign in manually on the server/VPS using the Codex CLI login flow.",
                    "After login completes, return here and click Check.",
                ),
            ),
        ),
    ),
    AgentMetadata(
        id="mimo-code",
        name="Mimo Code",
        status="unavailable",
        installed=False,
        authenticated=False,
        auth_type="cli",
        default_model="Automatic / Managed by agent",
        is_default=False,
        discovery_supported=True,
        executable="mimo",
        version_args=("--version",),
        providers=(
            AgentProviderProfile(
                id="mimo-auto",
                name="MiMo Auto (free)",
                auth_required=False,
                configured=True,
                authenticated=False,
                runtime_type="chat_executor",
                execution_supported=True,
                terminal_supported=True,
                supported_models=("MiMo-V2.5",),
                notes="Activated chat executor provider. Authentication is not required for this free tier.",
                auth_method="none",
                install_instructions=(
                    "Install the Mimo CLI on the server/VPS account that runs AI Business Platform.",
                    "Verify the command is available on PATH with `mimo --version`.",
                ),
                auth_instructions=(
                    "No provider login is required for the activated Mimo Auto free tier.",
                    "After installation, return here and click Check.",
                ),
            ),
            AgentProviderProfile(
                id="mimo-browser-login",
                name="MiMo Browser Login",
                auth_required=True,
                configured=False,
                authenticated=False,
                runtime_type="interactive_terminal",
                execution_supported=False,
                terminal_supported=True,
                supported_models=("MiMo-V2.5",),
                notes="Premium provider profile. Requires manual browser login and is not connected yet.",
                auth_method="cli_login",
                install_instructions=(
                    "Install the Mimo CLI on the server/VPS account that runs AI Business Platform.",
                    "Verify the command is available on PATH with `mimo --version`.",
                ),
                auth_instructions=(
                    "Run `mimo auth login` manually on the server/VPS.",
                    "Complete the browser login flow outside this UI, then return here and click Check.",
                ),
            ),
        ),
    ),
    AgentMetadata(
        id="claude_code",
        name="Claude Code",
        status="ready",
        installed=True,
        authenticated=True,
        auth_type="cli",
        default_model="default",
        is_default=False,
        discovery_supported=True,
        executable="claude",
        version_args=("--version",),
        providers=(
            AgentProviderProfile(
                id="claude-cli",
                name="Claude CLI",
                auth_required=True,
                configured=True,
                authenticated=True,
                runtime_type="chat_executor",
                execution_supported=True,
                terminal_supported=True,
                supported_models=("Auto",),
                notes=(
                    "CLI/subscription chat executor. Also exposes a real interactive Runtime session. "
                    "Headless execution uses acceptEdits mode. File edits are supported. Actions "
                    "requiring interactive approval may require manual Stop or timeout."
                ),
                auth_method="cli_login",
                install_instructions=(
                    "Install Claude Code on the server/VPS account that runs AI Business Platform.",
                    "Verify the command is available on PATH with `claude --version`.",
                ),
                auth_instructions=(
                    "Sign in manually on the server/VPS using the Claude CLI login flow.",
                    "After login completes, return here and click Check.",
                ),
            ),
        ),
    ),
    AgentMetadata(
        id="aider",
        name="Aider",
        status="unavailable",
        installed=False,
        authenticated=True,
        auth_type="cli",
        default_model="deepseek/deepseek-chat",
        is_default=False,
        discovery_supported=True,
        executable="aider",
        version_args=("--version",),
        providers=(
            AgentProviderProfile(
                id="aider-cli",
                name="Aider CLI",
                auth_required=True,
                configured=True,
                authenticated=True,
                runtime_type="interactive_terminal",
                execution_supported=False,
                terminal_supported=True,
                supported_models=("deepseek/deepseek-chat",),
                notes="Runtime-only CLI provider. Aider Runtime always starts with --no-auto-commits; its default model is deepseek/deepseek-chat.",
                auth_method="env_var",
                install_instructions=(
                    "Install Aider on the server/VPS account that runs AI Business Platform.",
                    "Verify the command is available on PATH with `aider --version`.",
                ),
                auth_instructions=(
                    "Configure the required model provider credentials directly on the server/VPS environment.",
                    "For the configured DeepSeek model, provide the DeepSeek API key as an environment variable for the backend service user.",
                    "Restart the backend service if environment variables changed, then return here and click Check.",
                ),
            ),
        ),
    ),
    AgentMetadata(
        id="gemini_cli",
        name="Gemini CLI",
        status="ready",
        installed=True,
        authenticated=True,
        auth_type="cli",
        default_model="default",
        is_default=False,
        discovery_supported=True,
        executable="gemini",
        version_args=("--version",),
        providers=(
            AgentProviderProfile(
                id="gemini-cli",
                name="Gemini CLI",
                auth_required=True,
                configured=True,
                authenticated=True,
                runtime_type="chat_executor",
                execution_supported=True,
                terminal_supported=True,
                supported_models=("Auto",),
                notes=(
                    "CLI chat executor (authenticated via GEMINI_API_KEY in this environment). "
                    "Also exposes a real interactive Runtime session. Headless execution uses "
                    "auto_edit approval mode. File edits are supported. Actions requiring "
                    "interactive approval may require manual Stop or timeout."
                ),
                auth_method="env_var",
                install_instructions=(
                    "Install Gemini CLI on the server/VPS account that runs AI Business Platform.",
                    "Verify the command is available on PATH with `gemini --version`.",
                ),
                auth_instructions=(
                    "Configure `GEMINI_API_KEY` directly in the server/VPS environment for the backend service user.",
                    "Restart the backend service if environment variables changed, then return here and click Check.",
                ),
            ),
        ),
    ),
    AgentMetadata(
        id="qwen_code",
        name="Qwen Code CLI",
        status="unavailable",
        installed=False,
        authenticated=True,
        auth_type="cli",
        default_model="deepseek-v4-flash",
        is_default=False,
        discovery_supported=True,
        executable="qwen",
        version_args=("--version",),
        providers=(
            AgentProviderProfile(
                id="qwen-code-cli",
                name="Qwen Code CLI",
                auth_required=True,
                configured=True,
                authenticated=True,
                runtime_type="chat_executor",
                execution_supported=True,
                terminal_supported=False,
                supported_models=("deepseek-v4-flash",),
                notes="Activated BYOK chat executor via DeepSeek (OpenAI-compatible). Chat-only -- no interactive Runtime session.",
                auth_method="env_var",
                install_instructions=(
                    "Install Qwen Code CLI (`@qwen-code/qwen-code`) on the server/VPS account that runs AI Business Platform.",
                    "Verify the command is available on PATH with `qwen --version`.",
                ),
                auth_instructions=(
                    "Configure `DEEPSEEK_API_KEY` directly in the server/VPS environment for the backend service user.",
                    "Restart the backend service if environment variables changed, then return here and click Check.",
                ),
            ),
        ),
    ),
    AgentMetadata(
        id="custom_cli",
        name="Custom CLI",
        status="unavailable",
        installed=False,
        authenticated=False,
        auth_type="custom",
        default_model="default",
        is_default=False,
    ),
)


def list_agents() -> tuple[AgentMetadata, ...]:
    return AGENTS


def get_default_agent_id() -> str:
    default_agent = next((agent for agent in AGENTS if agent.is_default), AGENTS[0])
    return default_agent.id


def is_known_agent(agent_id: str) -> bool:
    return any(agent.id == agent_id for agent in AGENTS)


def get_agent(agent_id: str) -> AgentMetadata | None:
    return next((agent for agent in AGENTS if agent.id == agent_id), None)
