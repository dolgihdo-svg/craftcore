"""Backend-owned Model Catalog / Provider Capability layer.

Implements the Accepted ADR `docs/decisions/managed-chat-agent-model-and-
reasoning-selection-adr.md` sections 14-20: a canonical, backend-owned
catalog of (provider_id, model_id) capability entries, refreshed only via
the explicit Refresh Models action (never automatically), with truthful
`availability_status`/`discovery_source`, per-provider failure isolation,
and last-known-good serving on a failed refresh.

`provider_id` here is always one of the four in-scope agent identifiers
already used as `chats.selected_agent` (`codex`, `claude_code`,
`qwen_code`, `gemini_cli` -- see `chat_execution.py`'s
`*_AGENT_ID` constants), not `agent_registry.py`'s narrower
`AgentProviderProfile.id` sub-identifiers (`codex-cli`, `claude-cli`,
...). This keeps the catalog keyed by exactly the value Chat/Run
selection already uses.

Discovery adapters use only tiers this ADR allows (section 17, section
19): the installed/authenticated CLI or runtime itself, or an
authenticated provider account API call made with the same credentials
the runner already uses -- never a CraftCore source-code-maintained
model list.
"""

import asyncio
import json
import logging
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .chat_execution import CLAUDE_AGENT_ID, CODEX_AGENT_ID, GEMINI_AGENT_ID, QWEN_AGENT_ID
from .vault_secret_store import (
    DEEPSEEK_API_KEY,
    GEMINI_API_KEY,
    VaultSecretUnavailableError,
    resolve_standard_secret,
)
from .store_composition import DatabaseConfig, database_url_from_config


logger = logging.getLogger("ai_platform.model_catalog_store")

# ADR section 19 tiers.
DISCOVERY_SOURCE_RUNTIME_NATIVE = "runtime_native"
DISCOVERY_SOURCE_AUTHENTICATED_ACCOUNT = "authenticated_provider_account"
DISCOVERY_SOURCE_PROVIDER_MANAGED_METADATA = "provider_managed_refreshable_metadata"
DISCOVERY_SOURCE_UNKNOWN = "unknown"

AVAILABILITY_AVAILABLE = "available"
AVAILABILITY_UNAVAILABLE = "unavailable"
AVAILABILITY_DEPRECATED = "deprecated"
AVAILABILITY_UNKNOWN = "unknown"

_DISCOVERY_TIMEOUT_SECONDS = 30
_HTTP_TIMEOUT_SECONDS = 15
_HTTP_RESPONSE_LIMIT = 1_000_000


@dataclass(frozen=True)
class DiscoveredModel:
    model_id: str
    display_name: str
    selectable: bool
    supported_reasoning_effort_values: tuple[str, ...]
    default_reasoning_effort: str | None
    availability_status: str
    discovery_source: str


@dataclass(frozen=True)
class DiscoveryResult:
    """`error` is set only when discovery produced NO usable models at
    all -- a genuine total failure (ADR section 16 items 7-9). A partial
    issue that still yields at least one real model is logged, never
    surfaced as a provider-wide refresh failure.
    """

    models: tuple[DiscoveredModel, ...]
    error: str | None = None


@dataclass(frozen=True)
class ModelCatalogEntry:
    provider_id: str
    model_id: str
    display_name: str
    selectable: bool
    supported_reasoning_effort_values: tuple[str, ...]
    default_reasoning_effort: str | None
    availability_status: str
    discovery_source: str
    last_known_good: bool
    first_seen_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True)
class ProviderModelCatalog:
    provider_id: str
    models: tuple[ModelCatalogEntry, ...]
    refreshed_at: datetime | None
    last_refresh_attempted_at: datetime | None
    last_refresh_succeeded_at: datetime | None
    last_refresh_error: str | None


@dataclass(frozen=True)
class SelectionValidation:
    ok: bool
    reason: str | None = None


class ModelCatalogStore:
    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS model_catalog_entries (
                    provider_id text NOT NULL,
                    model_id text NOT NULL,
                    display_name text NOT NULL,
                    selectable boolean NOT NULL DEFAULT true,
                    supported_reasoning_effort_values jsonb NOT NULL DEFAULT '[]'::jsonb,
                    default_reasoning_effort text NULL,
                    availability_status text NOT NULL DEFAULT 'unknown',
                    discovery_source text NOT NULL DEFAULT 'unknown',
                    first_seen_at timestamptz NOT NULL DEFAULT now(),
                    last_seen_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (provider_id, model_id)
                )
                """
            )
            await connection.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint WHERE conname = 'model_catalog_entries_availability_check'
                    ) THEN
                        ALTER TABLE model_catalog_entries
                        ADD CONSTRAINT model_catalog_entries_availability_check
                        CHECK (availability_status IN ('available', 'unavailable', 'deprecated', 'unknown'));
                    END IF;
                END
                $$;
                """
            )
            await connection.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint WHERE conname = 'model_catalog_entries_discovery_source_check'
                    ) THEN
                        ALTER TABLE model_catalog_entries
                        ADD CONSTRAINT model_catalog_entries_discovery_source_check
                        CHECK (discovery_source IN (
                            'runtime_native',
                            'authenticated_provider_account',
                            'provider_managed_refreshable_metadata',
                            'unknown'
                        ));
                    END IF;
                END
                $$;
                """
            )
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS model_catalog_refresh_state (
                    provider_id text PRIMARY KEY,
                    refreshed_at timestamptz NULL,
                    last_refresh_attempted_at timestamptz NULL,
                    last_refresh_succeeded_at timestamptz NULL,
                    last_refresh_error text NULL
                )
                """
            )

    async def get_provider_catalog(self, provider_id: str) -> ProviderModelCatalog:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT model_id, display_name, selectable, supported_reasoning_effort_values,
                           default_reasoning_effort, availability_status, discovery_source,
                           first_seen_at, last_seen_at
                    FROM model_catalog_entries
                    WHERE provider_id = %s
                    ORDER BY model_id
                    """,
                    (provider_id,),
                )
                entry_rows = await cursor.fetchall()
                await cursor.execute(
                    """
                    SELECT refreshed_at, last_refresh_attempted_at, last_refresh_succeeded_at, last_refresh_error
                    FROM model_catalog_refresh_state
                    WHERE provider_id = %s
                    """,
                    (provider_id,),
                )
                state_row = await cursor.fetchone()

        last_refresh_error = state_row["last_refresh_error"] if state_row else None
        # ADR section 14/19: last_known_good is true only while being served
        # from a prior successful refresh because the most recent refresh
        # attempt failed -- a non-null last_refresh_error with the catalog
        # rows otherwise untouched is exactly that state.
        last_known_good = bool(last_refresh_error)
        entries = tuple(
            ModelCatalogEntry(
                provider_id=provider_id,
                model_id=row["model_id"],
                display_name=row["display_name"],
                selectable=row["selectable"],
                supported_reasoning_effort_values=tuple(row["supported_reasoning_effort_values"] or []),
                default_reasoning_effort=row["default_reasoning_effort"],
                availability_status=row["availability_status"],
                discovery_source=row["discovery_source"],
                last_known_good=last_known_good,
                first_seen_at=row["first_seen_at"],
                last_seen_at=row["last_seen_at"],
            )
            for row in entry_rows
        )
        return ProviderModelCatalog(
            provider_id=provider_id,
            models=entries,
            refreshed_at=state_row["refreshed_at"] if state_row else None,
            last_refresh_attempted_at=state_row["last_refresh_attempted_at"] if state_row else None,
            last_refresh_succeeded_at=state_row["last_refresh_succeeded_at"] if state_row else None,
            last_refresh_error=last_refresh_error,
        )

    async def refresh_provider(self, provider_id: str) -> ProviderModelCatalog:
        adapter = _DISCOVERY_ADAPTERS.get(provider_id)
        if adapter is None:
            raise ValueError(f"No discovery adapter registered for provider_id={provider_id!r}.")

        attempted_at = datetime.now(UTC)
        try:
            result = await adapter()
        except Exception as exc:  # noqa: BLE001 - a discovery adapter must never crash the request
            logger.exception("Model catalog discovery failed provider_id=%s", provider_id)
            result = DiscoveryResult(models=(), error=f"Discovery failed unexpectedly: {exc}")

        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                if not result.models:
                    # ADR section 16 item 8: total failure -- existing rows,
                    # if any, are left completely untouched.
                    await cursor.execute(
                        """
                        INSERT INTO model_catalog_refresh_state (provider_id, last_refresh_attempted_at, last_refresh_error)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (provider_id) DO UPDATE SET
                            last_refresh_attempted_at = EXCLUDED.last_refresh_attempted_at,
                            last_refresh_error = EXCLUDED.last_refresh_error
                        """,
                        (provider_id, attempted_at, result.error or "No models were returned by discovery."),
                    )
                else:
                    seen_ids = [model.model_id for model in result.models]
                    for model in result.models:
                        await cursor.execute(
                            """
                            INSERT INTO model_catalog_entries (
                                provider_id, model_id, display_name, selectable,
                                supported_reasoning_effort_values, default_reasoning_effort,
                                availability_status, discovery_source, first_seen_at, last_seen_at
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now(), now())
                            ON CONFLICT (provider_id, model_id) DO UPDATE SET
                                display_name = EXCLUDED.display_name,
                                selectable = EXCLUDED.selectable,
                                supported_reasoning_effort_values = EXCLUDED.supported_reasoning_effort_values,
                                default_reasoning_effort = EXCLUDED.default_reasoning_effort,
                                availability_status = EXCLUDED.availability_status,
                                discovery_source = EXCLUDED.discovery_source,
                                last_seen_at = now()
                            """,
                            (
                                provider_id,
                                model.model_id,
                                model.display_name,
                                model.selectable,
                                Jsonb(list(model.supported_reasoning_effort_values)),
                                model.default_reasoning_effort,
                                model.availability_status,
                                model.discovery_source,
                            ),
                        )
                    # ADR section 16 item 10: a model absent from a
                    # successful refresh is marked unavailable (soft),
                    # never physically deleted.
                    await cursor.execute(
                        """
                        UPDATE model_catalog_entries
                        SET availability_status = 'unavailable'
                        WHERE provider_id = %s
                          AND NOT (model_id = ANY(%s))
                          AND availability_status <> 'unavailable'
                        """,
                        (provider_id, seen_ids),
                    )
                    await cursor.execute(
                        """
                        INSERT INTO model_catalog_refresh_state (
                            provider_id, refreshed_at, last_refresh_attempted_at, last_refresh_succeeded_at, last_refresh_error
                        ) VALUES (%s, %s, %s, %s, NULL)
                        ON CONFLICT (provider_id) DO UPDATE SET
                            refreshed_at = EXCLUDED.refreshed_at,
                            last_refresh_attempted_at = EXCLUDED.last_refresh_attempted_at,
                            last_refresh_succeeded_at = EXCLUDED.last_refresh_succeeded_at,
                            last_refresh_error = NULL
                        """,
                        (provider_id, attempted_at, attempted_at, attempted_at),
                    )

        return await self.get_provider_catalog(provider_id)

    async def _get_entry(self, provider_id: str, model_id: str) -> ModelCatalogEntry | None:
        catalog = await self.get_provider_catalog(provider_id)
        for entry in catalog.models:
            if entry.model_id == model_id:
                return entry
        return None

    async def validate_model_and_effort(
        self, *, provider_id: str, model_id: str, reasoning_effort: str | None
    ) -> SelectionValidation:
        """ADR section 20 availability precedence (selectable, then
        unavailable/deprecated/unknown/available), plus the effort-support
        check. State-shape validation (Provider Default + explicit effort)
        is the caller's responsibility (chat_store.py), not this method's
        -- this method only ever runs for an explicit, non-`None` model_id.
        """
        entry = await self._get_entry(provider_id, model_id)
        if entry is None:
            return SelectionValidation(ok=False, reason=f"Model {model_id!r} is not in the {provider_id} catalog.")
        if not entry.selectable:
            return SelectionValidation(ok=False, reason=f"Model {model_id!r} cannot be invoked for this provider.")
        if entry.availability_status == AVAILABILITY_UNAVAILABLE:
            return SelectionValidation(ok=False, reason=f"Model {model_id!r} is currently unavailable.")
        # ADR section 20 item 4: "unknown" is allowed here only because
        # `selectable == true` already held (checked above) -- deprecated
        # and available both fall through unconditionally (items 3, 5).
        if reasoning_effort is not None and reasoning_effort not in entry.supported_reasoning_effort_values:
            return SelectionValidation(
                ok=False,
                reason=f"Reasoning effort {reasoning_effort!r} is not supported by model {model_id!r}.",
            )
        return SelectionValidation(ok=True)

    async def model_supports_effort(self, *, provider_id: str, model_id: str, reasoning_effort: str) -> bool:
        entry = await self._get_entry(provider_id, model_id)
        return entry is not None and reasoning_effort in entry.supported_reasoning_effort_values


# --------------------------------------------------------------------------
# Discovery adapters (ADR section 17, section 19)
# --------------------------------------------------------------------------


def _http_get_json(url: str, *, headers: dict[str, str]) -> dict:
    request = Request(url, headers=headers, method="GET")
    with urlopen(request, timeout=_HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310 - fixed https provider hosts only
        body = response.read(_HTTP_RESPONSE_LIMIT)
    return json.loads(body.decode("utf-8", errors="replace"))


# -- Codex: tier 1, runtime_native. Implementation Correction, 2026-09-19:
# a dedicated read-only Discovery pass established that `codex debug
# models` -- while it happened to return per-model data matching the real
# catalog -- is self-labelled by the CLI's own `--help` as a "Debugging
# tool" ("Render the raw model catalog as JSON"), is not the mechanism
# Codex's own product surfaces use to build the `/model` picker, exposes
# no per-account "currently selected/default model" signal, and leaks
# internal-only fields (e.g. per-model system-prompt templates) that have
# no place in a model-selection catalog. The actual product-facing
# contract is the officially schema-exported Codex app-server JSON-RPC
# protocol (`codex app-server generate-json-schema`): official OpenAI
# documentation for `model/list` states it exists to "discover available
# models and their capabilities before rendering model or personality
# selectors" -- i.e. it is documented as the mechanism behind `/model`,
# not a reverse-engineered guess. Live Discovery (2026-09-19) confirmed
# `codex app-server` answers a bare stdio JSON-RPC `initialize` followed
# by `model/list` with the exact account-resolved, currently-selectable
# model set (matching the operator-observed `/model` screen), including a
# genuine per-model `isDefault` flag and structured `upgrade`/
# `upgradeInfo` deprecation metadata that `codex debug models` does not
# expose at all. Neither request starts a thread/turn, so no inference is
# performed and no billed API call occurs. -------------------------------

_CODEX_APP_SERVER_CLIENT_INFO = {"name": "craftcore-model-catalog", "version": "1.0"}


async def _codex_app_server_request(
    process: asyncio.subprocess.Process, request_id: int, method: str, params: dict, *, deadline: float
) -> dict:
    """Send one JSON-RPC request over `codex app-server`'s stdio transport
    and return the response object matching `request_id`, ignoring any
    server-initiated notifications (e.g. `remoteControl/status/changed`)
    that may arrive interleaved on the same stream.
    """
    assert process.stdin is not None and process.stdout is not None
    line = json.dumps({"id": request_id, "method": method, "params": params})
    process.stdin.write((line + "\n").encode())
    await process.stdin.drain()
    loop = asyncio.get_running_loop()
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError(f"codex app-server did not answer {method!r} in time.")
        raw = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
        if not raw:
            raise OSError(f"codex app-server closed its output before answering {method!r}.")
        try:
            message = json.loads(raw.decode(errors="replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict) and message.get("id") == request_id:
            return message


async def discover_codex_models() -> DiscoveryResult:
    executable_path = shutil.which("codex")
    if executable_path is None:
        return DiscoveryResult(models=(), error="Codex command not found.")

    process = await asyncio.create_subprocess_exec(
        executable_path,
        "app-server",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    model_list_response: dict | None = None
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DISCOVERY_TIMEOUT_SECONDS
        await _codex_app_server_request(
            process, 1, "initialize", {"clientInfo": _CODEX_APP_SERVER_CLIENT_INFO}, deadline=deadline
        )
        model_list_response = await _codex_app_server_request(
            process, 2, "model/list", {"includeHidden": False}, deadline=deadline
        )
    except (TimeoutError, OSError, asyncio.TimeoutError) as exc:
        return DiscoveryResult(models=(), error=f"codex app-server model/list failed: {exc}")
    finally:
        if process.stdin is not None and not process.stdin.is_closing():
            process.stdin.close()
        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()

    rpc_error = model_list_response.get("error") if isinstance(model_list_response, dict) else "no response"
    if rpc_error:
        detail = rpc_error.get("message") if isinstance(rpc_error, dict) else str(rpc_error)
        return DiscoveryResult(models=(), error=f"codex app-server model/list returned an error: {detail}")

    result = model_list_response.get("result")
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return DiscoveryResult(models=(), error="codex app-server model/list returned an unexpected response shape.")

    models: list[DiscoveredModel] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        if entry.get("hidden") is True:
            # Defensive only: `includeHidden=False` already asks the
            # server itself to omit internal-only entries (e.g.
            # `gpt-reserve`, `codex-auto-review`), matching what the
            # operator's own `/model` screen shows -- never trust a
            # missing server-side filter silently.
            continue
        efforts = tuple(
            option.get("reasoningEffort")
            for option in entry.get("supportedReasoningEfforts", []) or []
            if isinstance(option, dict) and isinstance(option.get("reasoningEffort"), str)
        )
        display_name = entry.get("displayName") or model_id
        upgrade = entry.get("upgrade")
        availability_status = AVAILABILITY_AVAILABLE
        if isinstance(upgrade, str) and upgrade:
            # ADR section 16 item 11: a provider-marked-deprecated model
            # remains selectable/runnable with an explicit, observable
            # warning. The existing catalog schema (section 14) has no
            # separate deprecation-message field, so `model/list`'s own
            # `upgradeInfo.migrationMarkdown` (the exact operator-facing
            # retirement/migration text Codex itself provides) is folded
            # truthfully into `display_name` rather than inventing a new
            # column for it.
            availability_status = AVAILABILITY_DEPRECATED
            upgrade_info = entry.get("upgradeInfo") if isinstance(entry.get("upgradeInfo"), dict) else None
            migration_text = upgrade_info.get("migrationMarkdown") if upgrade_info else None
            if isinstance(migration_text, str) and migration_text:
                display_name = f"{display_name} (deprecated: {migration_text})"
            else:
                display_name = f"{display_name} (deprecated, upgrade to {upgrade})"
        default_reasoning_effort = entry.get("defaultReasoningEffort")
        models.append(
            DiscoveredModel(
                model_id=model_id,
                display_name=display_name,
                selectable=True,
                supported_reasoning_effort_values=efforts,
                default_reasoning_effort=default_reasoning_effort if isinstance(default_reasoning_effort, str) else None,
                availability_status=availability_status,
                discovery_source=DISCOVERY_SOURCE_RUNTIME_NATIVE,
            )
        )
    if not models:
        return DiscoveryResult(models=(), error="codex app-server model/list returned an empty model catalog.")
    return DiscoveryResult(models=tuple(models))


# -- Claude Code: tier 1, runtime_native. Implementation Correction,
# 2026-09-19: a dedicated read-only Discovery pass traced the actual
# `/model` implementation instead of guessing from `--help` text or
# `~/.claude.json` (both previously, correctly, rejected -- see git
# history for the prior module comment). The installed, authenticated
# Claude Code CLI exposes a documented-in-practice, structured control
# protocol (`--input-format=stream-json --output-format=stream-json`)
# whose `list_models` control request is the exact mechanism the
# interactive `/model` picker uses: a live probe with NO user prompt ever
# sent (so no inference/billed call occurs) returned the identical five
# entries, in the identical order, with the identical "Requires usage
# credits" annotation, that the operator's own `/model` screen showed.
# The response is genuinely per-model: `supportedEffortLevels` is present
# on four of five entries and absent entirely on Haiku -- a structural,
# per-model fact from the runtime itself, not an inferred global
# vocabulary. --------------------------------------------------------

_CLAUDE_LIST_MODELS_REQUEST_ID = "craftcore-model-catalog-refresh"

# Claude's own "default" pseudo-entry means Claude Code's own Provider
# Default resolution -- it is not a concrete, `--model`-invocable identity
# distinct from CraftCore's existing Provider Default state
# (selected_model=None, ADR section 7/23). Persisting it as a second,
# explicit catalog entry would duplicate that same state under a
# different name, so it is excluded from the returned catalog.
_CLAUDE_PROVIDER_DEFAULT_PSEUDO_VALUE = "default"

# Browser Verification blocker 2, 2026-09-20: a live Refresh Models call
# exposed a `value` field the reviewer suspected of terminal ANSI
# escape/control-sequence contamination around an otherwise-legitimate
# identifier. This strips ONLY genuine terminal escape/control formatting
# -- never touches ordinary identifier characters (letters, digits, `-`,
# `_`, `.`, `[`, `]`) -- then validates what remains actually looks like a
# `--model`-invocable identifier before it is ever published as
# selectable. It never infers an identity from `displayName`/
# `resolvedModel`; a value that does not survive as a clean, non-empty
# identifier is discarded, not guessed at.
#
# Follow-up Implementation Correction, 2026-09-20 (the specific
# `claude-fable-5-1[1m]` case): live re-investigation via the same safe
# `list_models` control_request, inspected with `repr()`/codepoints,
# established the raw runtime `value` is the 20-character literal ASCII
# string `claude-fable-5-1[1m]` (codepoints 0x63,0x6c,...,0x5b,0x31,0x6d,
# 0x5d for `[`, `1`, `m`, `]`) -- there is NO ESC byte (0x1b) and no other
# control character anywhere in it. It is not contamination; `[1m]` is a
# literal, documented Claude Code context-window-variant suffix (mirrors
# the officially documented `sonnet[1m]`/`opus[1m]` aliases). This was
# independently confirmed live and safely (no inference prompt, no
# account/model/settings mutation) by sending a `set_model` control_request
# for this exact string: the CLI did NOT reply "Model ... not found" (the
# proven shape of a genuine unrecognized identifier, contrast-tested with
# a deliberately invalid string in the same session) -- it replied with a
# structured provider-level HTTP 429 `credits_required`/`org_level_disabled`
# error naming `"model":"claude-fable-5-1"` (i.e. it fully parsed and
# resolved the alias), meaning Claude Code genuinely recognizes and
# accepts `claude-fable-5-1[1m]` as this model's real, current,
# `--model`-invocable selector -- it is simply not usable by this specific
# account without purchasing usage credits, an availability fact, not an
# identity defect. The sanitizer below therefore correctly leaves this
# exact value unchanged (already verified: it contains no bytes matching
# `_ANSI_ESCAPE_RE`/`_CONTROL_CHARS_RE`, and it matches
# `_CLAUDE_MODEL_VALUE_RE`). No regex change was made for this
# investigation; inventing one to strip `[1m]` here would have damaged a
# real, legitimate model identifier for no genuine defect.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CLAUDE_MODEL_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-\[\]]*$")


def _sanitize_claude_model_value(raw_value: str) -> str | None:
    without_escapes = _ANSI_ESCAPE_RE.sub("", raw_value)
    cleaned = _CONTROL_CHARS_RE.sub("", without_escapes).strip()
    if not cleaned or not _CLAUDE_MODEL_VALUE_RE.match(cleaned):
        return None
    return cleaned


async def discover_claude_code_models() -> DiscoveryResult:
    executable_path = shutil.which("claude")
    if executable_path is None:
        return DiscoveryResult(models=(), error="Claude command not found.")

    process = await asyncio.create_subprocess_exec(
        executable_path,
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--permission-prompts",
        "none",
        "--strict-mcp-config",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    response: dict | None = None
    try:
        assert process.stdin is not None and process.stdout is not None
        request_line = json.dumps(
            {
                "type": "control_request",
                "request_id": _CLAUDE_LIST_MODELS_REQUEST_ID,
                "request": {"subtype": "list_models"},
            }
        )
        process.stdin.write((request_line + "\n").encode())
        await process.stdin.drain()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DISCOVERY_TIMEOUT_SECONDS
        while response is None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("claude list_models did not answer in time.")
            raw = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
            if not raw:
                raise OSError("claude closed its output before answering list_models.")
            try:
                message = json.loads(raw.decode(errors="replace"))
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict) or message.get("type") != "control_response":
                continue
            candidate = message.get("response")
            if isinstance(candidate, dict) and candidate.get("request_id") == _CLAUDE_LIST_MODELS_REQUEST_ID:
                response = candidate
    except (TimeoutError, OSError, asyncio.TimeoutError) as exc:
        return DiscoveryResult(models=(), error=f"Claude list_models failed: {exc}")
    finally:
        if process.stdin is not None and not process.stdin.is_closing():
            process.stdin.close()
        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()

    if response.get("subtype") != "success":
        detail = response.get("error") or response
        return DiscoveryResult(models=(), error=f"Claude list_models returned an error: {detail}")

    payload = response.get("response")
    raw_models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(raw_models, list):
        return DiscoveryResult(models=(), error="Claude list_models returned an unexpected response shape.")

    models: list[DiscoveredModel] = []
    for entry in raw_models:
        if not isinstance(entry, dict):
            continue
        raw_value = entry.get("value")
        if not isinstance(raw_value, str) or not raw_value:
            continue
        value = _sanitize_claude_model_value(raw_value)
        if value is None:
            logger.warning(
                "Discarding a Claude list_models entry whose value did not survive "
                "ANSI/control-sequence sanitization: %r",
                raw_value,
            )
            continue
        if value == _CLAUDE_PROVIDER_DEFAULT_PSEUDO_VALUE:
            continue
        supports_effort = entry.get("supportsEffort") is True
        levels = (
            tuple(level for level in (entry.get("supportedEffortLevels") or []) if isinstance(level, str))
            if supports_effort
            else ()
        )
        # `value` is the exact identity Claude Code's own `--model` flag
        # accepts (Discovery, 2026-09-18/19) -- the catalog's `model_id`
        # must be this (sanitized), not `resolvedModel` (a diagnostic-only
        # concrete identity the alias currently resolves to, which the
        # provider may repoint over time). The distinction is preserved by
        # folding `resolvedModel` into `display_name` when it differs from
        # the sanitized `value`, rather than by adding a second identity
        # field to the existing catalog schema.
        display_name = entry.get("displayName") or value
        resolved_model = entry.get("resolvedModel")
        if isinstance(resolved_model, str) and resolved_model and resolved_model != value:
            display_name = f"{display_name} ({resolved_model})"
        models.append(
            DiscoveredModel(
                model_id=value,
                display_name=display_name,
                selectable=True,
                supported_reasoning_effort_values=levels,
                default_reasoning_effort=None,
                availability_status=AVAILABILITY_AVAILABLE,
                discovery_source=DISCOVERY_SOURCE_RUNTIME_NATIVE,
            )
        )
    if not models:
        return DiscoveryResult(models=(), error="Claude list_models returned an empty model catalog.")
    return DiscoveryResult(models=tuple(models))


# -- Qwen Code: tier 2, authenticated_provider_account (DeepSeek's own
# OpenAI-compatible GET /v1/models, called with the exact DEEPSEEK_API_KEY
# qwen_code_runner.py already uses). Discovery, 2026-09-17: the live
# response for this deployment's account is {"deepseek-flash",
# "deepseek-v4-pro"} -- notably NOT including qwen_code_runner.py's own
# hardcoded QWEN_CHAT_MODEL default ("deepseek-v4-flash"), which is exactly
# the provider-model-drift risk this ADR exists to fix. ------------------

_DEEPSEEK_MODELS_URL = "https://api.deepseek.com/v1/models"


def _fetch_deepseek_models(api_key: str) -> dict:
    return _http_get_json(_DEEPSEEK_MODELS_URL, headers={"Authorization": f"Bearer {api_key}"})


async def discover_qwen_code_models() -> DiscoveryResult:
    # Secure Credentials Vault Foundation Phase 1 ADR §5.8.1: Vault first,
    # transitional env fallback only when no Vault record exists; a stored
    # but unresolvable record fails closed (§5.8.3).
    try:
        api_key = await resolve_standard_secret(DEEPSEEK_API_KEY, env_var="DEEPSEEK_API_KEY") or ""
    except VaultSecretUnavailableError:
        return DiscoveryResult(models=(), error="The stored DeepSeek API Key could not be resolved.")
    if not api_key:
        return DiscoveryResult(models=(), error="DEEPSEEK_API_KEY is not configured.")
    try:
        payload = await asyncio.wait_for(asyncio.to_thread(_fetch_deepseek_models, api_key), timeout=_HTTP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return DiscoveryResult(models=(), error="DeepSeek model listing timed out.")
    except (HTTPError, URLError, OSError, ValueError) as exc:
        return DiscoveryResult(models=(), error=f"DeepSeek model listing failed: {exc}")

    models = tuple(
        DiscoveredModel(
            model_id=item["id"],
            display_name=item["id"],
            selectable=True,
            # Discovery, 2026-09-17: the OpenAI-compatible /v1/models
            # endpoint carries no reasoning/effort capability metadata,
            # and the qwen CLI itself exposes no separate reasoning/effort
            # flag (`qwen --help` lists none) -- an honest empty set, not
            # an assumed universal vocabulary (ADR section 13).
            supported_reasoning_effort_values=(),
            default_reasoning_effort=None,
            availability_status=AVAILABILITY_AVAILABLE,
            discovery_source=DISCOVERY_SOURCE_AUTHENTICATED_ACCOUNT,
        )
        for item in payload.get("data", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item.get("id")
    )
    if not models:
        return DiscoveryResult(models=(), error="DeepSeek returned an empty model list.")
    return DiscoveryResult(models=models)


# -- Gemini CLI: tier 2, authenticated_provider_account (Google's
# Generative Language API GET /v1beta/models, called with the exact
# GEMINI_API_KEY gemini_runner.py already uses). Discovery, 2026-09-17:
# live against this deployment's configured account/API key, the call
# failed with HTTP 400 FAILED_PRECONDITION ("User location is not
# supported for the API use.") -- a genuine external account/region
# constraint, not a CraftCore fabrication (ADR section 32: Gemini's
# discovery/catalog architecture is not relaxed by the non-blocking
# live-verification boundary, only the live Chat Run verification is).
# The adapter is implemented exactly like Qwen's; when this constraint
# does not apply, it discovers Gemini's real generateContent-capable
# models the same way. --------------------------------------------------

_GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"


def _fetch_gemini_models(api_key: str) -> dict:
    return _http_get_json(f"{_GEMINI_MODELS_URL}?key={api_key}&pageSize=200", headers={})


async def discover_gemini_cli_models() -> DiscoveryResult:
    # Secure Credentials Vault Foundation Phase 1 ADR §5.8.1/§5.8.3: see
    # discover_qwen_code_models above.
    try:
        api_key = await resolve_standard_secret(GEMINI_API_KEY, env_var="GEMINI_API_KEY") or ""
    except VaultSecretUnavailableError:
        return DiscoveryResult(models=(), error="The stored Gemini API Key could not be resolved.")
    if not api_key:
        return DiscoveryResult(models=(), error="GEMINI_API_KEY is not configured.")
    try:
        payload = await asyncio.wait_for(asyncio.to_thread(_fetch_gemini_models, api_key), timeout=_HTTP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return DiscoveryResult(models=(), error="Gemini model listing timed out.")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        return DiscoveryResult(models=(), error=f"Gemini model listing failed: HTTP {exc.code} {detail}".strip())
    except (URLError, OSError, ValueError) as exc:
        return DiscoveryResult(models=(), error=f"Gemini model listing failed: {exc}")

    models: list[DiscoveredModel] = []
    for item in payload.get("models", []) if isinstance(payload, dict) else []:
        if not isinstance(item, dict):
            continue
        methods = item.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        name = item.get("name") or ""
        model_id = name.rsplit("/", 1)[-1] if name else ""
        if not model_id:
            continue
        models.append(
            DiscoveredModel(
                model_id=model_id,
                display_name=item.get("displayName") or model_id,
                selectable=True,
                supported_reasoning_effort_values=(),
                default_reasoning_effort=None,
                availability_status=AVAILABILITY_AVAILABLE,
                discovery_source=DISCOVERY_SOURCE_AUTHENTICATED_ACCOUNT,
            )
        )
    if not models:
        return DiscoveryResult(models=(), error="Gemini returned no generateContent-capable models.")
    return DiscoveryResult(models=tuple(models))


_DISCOVERY_ADAPTERS: dict[str, Callable[[], Awaitable[DiscoveryResult]]] = {
    CODEX_AGENT_ID: discover_codex_models,
    CLAUDE_AGENT_ID: discover_claude_code_models,
    QWEN_AGENT_ID: discover_qwen_code_models,
    GEMINI_AGENT_ID: discover_gemini_cli_models,
}
