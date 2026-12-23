from dataclasses import dataclass
from typing import Literal


ToolRisk = Literal["read", "write"]
ToolStatus = Literal["available", "not_configured", "not_implemented"]
# Agent Tool Invocation Foundation SS5.5: classifies an action by whether it
# produces an effect observable to a party outside CraftCore (delivering
# content, publishing, or mutating state anyone outside CraftCore can see or
# is affected by) -- not by whether the action happens to make any outbound
# network call at all. Metadata only, exactly like `risk` above -- no
# command/endpoint/handler field is added.
ToolBoundary = Literal["internal", "external"]

# Managed-Machine Governance and Device Connections
# (docs/decisions/managed-machine-governance-and-device-connections-adr.md)
# Increment 5 (ADR SS13 item 5): the single, canonical id for the
# `device_ops` Tool. Referenced by the SS5.21a fail-closed authority
# backstop (managed_machine_tool_execution.py) and by the
# `within_approved_plan` register-time gate (managed_machine_tool_definitions.py;
# that pure-data leaf cannot import this module, so it repeats the literal and
# test_public_core_tool_separation asserts both are equal) -- identifiers only.
DEVICE_OPS_TOOL_ID = "device_ops"

# Governed Server Target Execution Foundation
# (docs/decisions/governed-server-target-execution-foundation-adr.md §6.1):
# the single, canonical id for the `server_ops` sibling Tool -- plan-gated
# agent-authored SSH/SFTP execution for an operator_owned Server Target.
# Referenced by the §6.2 fail-closed authority backstop
# (managed_machine_tool_execution.py) and by the `within_approved_plan`
# register-time gate (managed_machine_tool_definitions.py) -- identifiers only.
# Like `browser_media`, `server_ops` has no TOOLS row here: it is registered
# only in managed_machine_tools.py with explicit literal per-action boundaries.
SERVER_OPS_TOOL_ID = "server_ops"


@dataclass(frozen=True)
class ToolMetadata:
    id: str
    name: str
    category: str
    description: str
    capabilities: tuple[str, ...]
    risk: ToolRisk
    status: ToolStatus
    boundary: ToolBoundary
    auth_method: str
    install_instructions: tuple[str, ...] = ()
    auth_instructions: tuple[str, ...] = ()
    notes: str = ""


_SHARED_TOOLS: tuple[ToolMetadata, ...] = (
    ToolMetadata(
        id="git",
        name="Git",
        category="Version Control",
        description="Project repository context (status, log) plus forward-only add/commit inside the Workspace's own repository.",
        capabilities=("Status summary", "Recent commit log", "Working tree overview", "Stage explicit files", "Commit explicit files"),
        risk="write",
        status="available",
        boundary="internal",
        auth_method="local_repository",
        install_instructions=("Ensure Git is installed on the server/VPS that runs AI Business Platform.",),
        auth_instructions=("Repository access remains managed by the server/VPS user and Git configuration outside this UI.",),
        notes="status/log are read-only; add/commit are forward-only, explicit-path, Workspace-repository-only (no push/pull/remotes/history rewriting).",
    ),
    ToolMetadata(
        id="wordpress",
        name="WordPress",
        category="Publishing",
        description="Read-only metadata from one operator-configured WordPress site.",
        capabilities=("Site information", "List posts"),
        risk="read",
        status="available",
        boundary="internal",
        auth_method="user_managed_external",
        install_instructions=(
            "Configure WORDPRESS_BASE_URL, WORDPRESS_USERNAME, and WORDPRESS_APPLICATION_PASSWORD on the AI Platform server.",
            "The configured local or remote WordPress site must expose its REST API over valid HTTPS.",
        ),
        auth_instructions=(
            "Create a WordPress Application Password for the configured read-only identity; credentials are never entered in this UI.",
        ),
        notes=(
            "Phase 1 is read-only and limited to one configured site, an explicit readiness check, Site information, and List posts; "
            "generic HTTP execution and write operations are not supported."
        ),
    ),
    ToolMetadata(
        id="telegram_bot",
        name="Telegram Bot",
        category="Messaging",
        description="Metadata for one operator-configured Telegram bot, plus bounded, approval-gated outbound delivery to one fixed destination.",
        capabilities=("Bot information", "Webhook information", "Send text message", "Send artifact"),
        # Telegram Outbound Delivery Phase 1 ADR SS5.12: a Tool-level
        # boundary/risk value is the maximum, not the mode, over that
        # Tool's registered actions. bot_info/webhook_info individually
        # remain internal/read-only -- see
        # tool_invocation_registry.py's _register_defaults(), which is the
        # authoritative, mechanically-enforced per-action boundary.
        risk="write",
        status="available",
        boundary="external",
        auth_method="user_managed_external",
        install_instructions=(
            "Create a bot through BotFather and configure TELEGRAM_BOT_TOKEN on the AI Platform server/VPS.",
            "Telegram Bot Tool does not require api_id or api_hash; inability to access my.telegram.org does not block this Tool.",
            "Configure TELEGRAM_TARGET_CHAT_ID (a numeric chat id or @channelusername) as the fixed destination for send_text/send_artifact.",
        ),
        auth_instructions=("Bot Token credentials remain operator-managed and are never collected in this UI.",),
        notes=(
            "Phase 1 is limited to one configured bot and one fixed destination: an explicit readiness check, Bot information, and Webhook "
            "information remain read-only; send_text/send_artifact are approval-gated (Pending External Operation Approve/Reject) outbound "
            "delivery to TELEGRAM_TARGET_CHAT_ID only -- no agent-supplied chat_id, no arbitrary Telegram method, no inbound Telegram, "
            "Telegram MTProto, or message/update access."
        ),
    ),
    ToolMetadata(
        id="telegram_mtproto",
        name="Telegram (Personal Account)",
        category="Messaging",
        description="Server-managed interactive authentication and bounded identity/readiness for one personal Telegram account via MTProto, separate from Telegram Bot.",
        capabilities=(
            "Account configuration status",
            "Interactive authentication",
            "Account identity and readiness",
            # Telegram MTProto Outbound Delivery Phase 1 ADR SS5.2: three
            # new capabilities, the same precedent-following extension
            # Telegram Outbound Delivery Phase 1 already applied to
            # telegram_bot's own capabilities when it added send_artifact/
            # send_text.
            "Recipient lookup",
            "Text delivery to a resolved private contact",
            "Artifact delivery to a resolved private contact",
        ),
        # Telegram MTProto Tool Execution Phase 1 ADR SS5.2 (Revision 1,
        # closes Finding 1): the interactive authentication itself is a
        # real, externally observable effect -- Telegram delivers the
        # login code to the account's already-active sessions, and a
        # successful login registers a new Telegram Active Sessions entry
        # -- even though Phase 1 registers no ToolInvocationActionSpec at
        # all (SS4/SS5.1). This is Tool-level metadata only, read solely by
        # GET /api/tools; it does not participate in any PEO/approval path
        # (SS5.2's own explicit boundary). Telegram MTProto Outbound
        # Delivery Phase 1 (docs/decisions/
        # telegram-mtproto-outbound-delivery-phase1-adr.md SS5.2) reuses
        # this same boundary/risk value unchanged -- outbound delivery is
        # not more sensitive than the interactive authentication already
        # classified here.
        risk="write",
        status="available",
        boundary="external",
        # ADR SS5.2: the first repository Tool with a real multi-step,
        # backend-mediated interactive credential exchange, distinct from
        # every existing "user_managed_external" static-secret Tool.
        auth_method="interactive_mtproto_login",
        install_instructions=(
            "Obtain api_id/api_hash from my.telegram.org and configure TELEGRAM_MTPROTO_API_ID/TELEGRAM_MTPROTO_API_HASH on the AI Platform server/VPS.",
            "This is a separate Tool from Telegram Bot -- it does not replace or extend it, and Telegram Bot's own configuration is unaffected.",
        ),
        auth_instructions=(
            "Authentication is interactive, performed from this Tools UI (phone number, then login code, then an optional cloud password) -- never a static secret entered in advance.",
            "The connected account is the same personal Telegram account already used on your ordinary Telegram clients; the CraftCore session does not replace or sign them out.",
        ),
        notes=(
            "Tool Execution Phase 1 covers configuration, interactive authentication, persistent session reuse, and bounded identity/readiness. "
            "Outbound Delivery Phase 1 adds bounded recipient lookup (lookup_recipient) plus approval-gated send_text/send_artifact to one resolved "
            "private contact per Pending External Operation, live-revalidated against current Telegram contacts both at declaration and immediately "
            "before each real send -- no groups/channels, no trusted/auto-approved contacts, no bulk/broadcast, no address book synchronization or "
            "persistence, no inbound Telegram access."
        ),
    ),
    ToolMetadata(
        id="docker",
        name="Docker",
        category="Runtime",
        description="Read-only AI Business Platform Compose context for platform containers and images.",
        capabilities=("Compose container table", "Compose image table"),
        risk="read",
        status="available",
        boundary="internal",
        auth_method="host_managed",
        install_instructions=("Ensure Docker and the Docker Compose plugin are installed for the server/VPS user that runs AI Business Platform.",),
        notes=(
            "Phase 1 is limited to docker compose ps/images from the AI Business Platform repository root; "
            "host-wide Docker inventory and write operations are not supported."
        ),
    ),
    ToolMetadata(
        id="postgres",
        name="PostgreSQL",
        category="Database",
        description="Read-only metadata for AI Business Platform's own backend PostgreSQL database.",
        capabilities=("Database overview metadata", "User table names and approximate row counts"),
        risk="read",
        status="available",
        boundary="internal",
        auth_method="platform_managed_database",
        auth_instructions=("Uses the backend DATABASE_URL already configured for AI Business Platform; no user database credentials are collected.",),
        notes=(
            "Phase 1 is limited to fixed read-only metadata queries against the platform database; "
            "arbitrary SQL, row contents, external databases, and write operations are not supported."
        ),
    ),
    ToolMetadata(
        id="http",
        name="HTTP",
        category="Network",
        description="Future connector metadata for bounded HTTP operations.",
        capabilities=("Endpoint reference", "Future request workflow support"),
        risk="write",
        status="not_implemented",
        boundary="external",
        auth_method="user_managed_external",
        auth_instructions=("Configure any API credentials outside AI Business Platform when a future connector exists.",),
        notes="HTTP execution is intentionally not the first real tool because it is broad and easy to overgeneralize.",
    ),
    ToolMetadata(
        id="image_generation",
        name="Image Generation",
        category="Media",
        description="Future connector metadata for image generation outputs.",
        capabilities=("Image output reference", "Future generated asset workflow support"),
        risk="write",
        status="not_implemented",
        boundary="internal",
        auth_method="user_managed_external",
        auth_instructions=("Configure any provider credentials outside AI Business Platform when a future connector exists.",),
        notes="No image generation connector execution exists in Phase 1.",
    ),
)


# Public Distribution ADR §5.7.1 seam S-3: the `environment_ops` and `device_ops` rows are
# private-edition metadata (`managed_machine_tool_definitions`, a pure-data leaf module that
# never imports this one). They sit, in their original order, between `postgres` and `http`.
# The module is loaded by an explicit, name-checked `except ModuleNotFoundError`: where it is
# absent the rows simply do not exist. A missing dependency of any OTHER module is re-raised.
try:
    from .managed_machine_tool_definitions import managed_machine_tool_metadata
except ModuleNotFoundError as _managed_machine_definitions_error:
    if _managed_machine_definitions_error.name != f"{__package__}.managed_machine_tool_definitions":
        raise
    _MANAGED_MACHINE_TOOLS: tuple[ToolMetadata, ...] = ()
else:
    _MANAGED_MACHINE_TOOLS = managed_machine_tool_metadata(ToolMetadata)

_http_index = next(i for i, tool in enumerate(_SHARED_TOOLS) if tool.id == "http")
TOOLS: tuple[ToolMetadata, ...] = (
    *_SHARED_TOOLS[:_http_index],
    *_MANAGED_MACHINE_TOOLS,
    *_SHARED_TOOLS[_http_index:],
)


def list_tools() -> tuple[ToolMetadata, ...]:
    return TOOLS


def get_tool(tool_id: str) -> ToolMetadata | None:
    return next((tool for tool in TOOLS if tool.id == tool_id), None)
