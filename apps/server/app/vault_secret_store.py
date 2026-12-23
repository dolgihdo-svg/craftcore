"""Secure Credentials Vault Foundation Phase 1 ADR (Accepted Revision 2,
docs/decisions/secure-credentials-vault-foundation-phase1-adr.md): the
installation-global, encrypted, generic store for operator-entered static
secrets (`VaultSecret`, a Credential / Secret entity distinct from the
Workspace-scoped SSH `Credential` in `credential_store.py`).

Two identity forms share one table (ADR §5.1/§5.2):

- Standard -- identity is the code-controlled `STANDARD_SECRET_REGISTRY`
  below (ADR §5.3), never typed by the operator or guessed by an agent;
- Custom -- identity is a stable row `id`; the operator-supplied `name` is
  display-only and unique case-insensitively (ADR §5.4).

Encryption reuses `credential_encryption` unchanged (same Fernet, same
master-key contract, ADR §5.5). Every write encrypts BEFORE touching the
database. Unrelated secrets retain their single-statement replacement;
the four MCP keys use one profile/Vault transaction (§5.15), so a
failed replacement leaves the previous row intact. Metadata reads never
select `secret_ciphertext`. Plaintext leaves this module only through
`get_standard_secret_plaintext()` / `resolve_standard_secret()`, one named
Standard Secret per call (ADR §5.8, §9 items 8-13); there is no reveal,
export, or delete path.

Runtime resolution has exactly three states per Standard Secret (ADR
§5.8.3 / §7.1):

  A         no Vault row            -> transitional env-var fallback
  B         row resolves            -> Vault is authoritative, env is never read
  B-broken  row exists, unresolvable -> `VaultSecretUnavailableError`, no
                                        env fallback (fail closed)

Resolved values are never assigned to the backend's global `os.environ`
(ADR §5.8.3, §9 item 14).
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg.rows import dict_row

from .credential_encryption import (
    CredentialDecryptionError,
    CredentialStorageUnavailable,
    credential_encryption,
)
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config
from .mcp_settings_contract import MCP_SECRET_KEYS


# -- Standard Secret registry (ADR §5.3) -------------------------------------

DEEPSEEK_API_KEY = "deepseek_api_key"
GEMINI_API_KEY = "gemini_api_key"
TELEGRAM_BOT_TOKEN = "telegram_bot_token"
TELEGRAM_MTPROTO_API_ID = "telegram_mtproto_api_id"
TELEGRAM_MTPROTO_API_HASH = "telegram_mtproto_api_hash"
WORDPRESS_APPLICATION_PASSWORD = "wordpress_application_password"


@dataclass(frozen=True)
class StandardSecretConsumer:
    """One current legitimate consumer of a Standard Secret (ADR §5.3).
    `vault_wired` is a fact about the deployed code, tracked statically
    here -- not probed at request time (ADR §7.2).
    """

    location: str
    vault_wired: bool


@dataclass(frozen=True)
class StandardSecretDefinition:
    standard_key: str
    label: str
    consumers: tuple[StandardSecretConsumer, ...]

    @property
    def all_consumers_vault_wired(self) -> bool:
        return all(consumer.vault_wired for consumer in self.consumers)


STANDARD_SECRET_REGISTRY: tuple[StandardSecretDefinition, ...] = (
    StandardSecretDefinition(
        DEEPSEEK_API_KEY,
        "DeepSeek API Key",
        (
            StandardSecretConsumer("model_catalog_store.discover_qwen_code_models", True),
            StandardSecretConsumer("qwen_code_runner.QwenCodeRunner", True),
            StandardSecretConsumer("aider_runner.AiderRunner", True),
            # ADR Revision 3 §5.14.3/§5.14.8: interactive Runtime terminal.
            # Wired by `terminal_sessions.resolve_runtime_launch_base_env`
            # (mapping `RUNTIME_PROVIDER_STANDARD_SECRETS`); a test pins these
            # locations to that mapping.
            StandardSecretConsumer("terminal_sessions.runtime_launch:aider", True),
        ),
    ),
    StandardSecretDefinition(
        GEMINI_API_KEY,
        "Gemini API Key",
        (
            StandardSecretConsumer("model_catalog_store.discover_gemini_cli_models", True),
            StandardSecretConsumer("gemini_runner.GeminiRunner", True),
            StandardSecretConsumer("aider_runner.AiderRunner", True),
            # ADR Revision 3 §5.14.3/§5.14.8: interactive Runtime terminals.
            StandardSecretConsumer("terminal_sessions.runtime_launch:gemini", True),
            StandardSecretConsumer("terminal_sessions.runtime_launch:aider", True),
        ),
    ),
    StandardSecretDefinition(
        TELEGRAM_BOT_TOKEN,
        "Telegram Bot Token",
        (StandardSecretConsumer("telegram_bot_tool_execution.load_telegram_bot_token", True),),
    ),
    StandardSecretDefinition(
        TELEGRAM_MTPROTO_API_ID,
        "Telegram MTProto API ID",
        (StandardSecretConsumer("telegram_mtproto_connection.load_api_credentials", True),),
    ),
    StandardSecretDefinition(
        TELEGRAM_MTPROTO_API_HASH,
        "Telegram MTProto API Hash",
        (StandardSecretConsumer("telegram_mtproto_connection.load_api_credentials", True),),
    ),
    StandardSecretDefinition(
        WORDPRESS_APPLICATION_PASSWORD,
        "WordPress Application Password",
        (StandardSecretConsumer("wordpress_tool_execution.load_wordpress_configuration", True),),
    ),
)

STANDARD_SECRET_REGISTRY += tuple(
    StandardSecretDefinition(key, label, (
        StandardSecretConsumer("mcp_settings_store.read_settings:snapshot", True),
        StandardSecretConsumer(consumer, True),
    )) for key, label, consumer in (
        (MCP_SECRET_KEYS[0], "MCP ChatGPT client secret", "remote_oauth:chatgpt"),
        (MCP_SECRET_KEYS[1], "MCP Claude client secret", "remote_oauth:claude"),
        (MCP_SECRET_KEYS[2], "MCP authorization passphrase", "remote_oauth:consent"),
        (MCP_SECRET_KEYS[3], "MCP legacy bearer token", "remote_auth:static_bearer"),
    )
)

_REGISTRY_BY_KEY: dict[str, StandardSecretDefinition] = {
    definition.standard_key: definition for definition in STANDARD_SECRET_REGISTRY
}


def get_standard_secret_definition(standard_key: str) -> StandardSecretDefinition | None:
    """Exact registry lookup only -- no aliasing, no fuzzy matching (ADR §9
    items 9-11)."""
    return _REGISTRY_BY_KEY.get(standard_key)


# -- Errors ------------------------------------------------------------------


class VaultSecretUnavailableError(Exception):
    """A Vault row for the requested Standard Secret EXISTS (or its
    existence cannot be established) but it cannot be resolved -- master
    key unavailable, storage unreachable, or ciphertext undecryptable. The
    caller MUST fail that one credential-dependent operation closed and
    MUST NOT substitute the legacy environment value (ADR §5.8.3, §9 item
    22). Fixed, secret-free text.
    """

    def __init__(self) -> None:
        super().__init__("A stored secret exists but could not be resolved.")


class VaultStorageUnavailableError(Exception):
    """A Vault write/list could not reach the database. API -> 503
    `vault_storage_unavailable` (ADR §7.3). Fixed, secret-free text."""

    def __init__(self) -> None:
        super().__init__("Vault storage is not available.")


class VaultSecretNotFoundError(Exception):
    """No Custom Secret with this `id` (ADR §5.6.1 PATCH -> 404)."""


class VaultCustomNameConflictError(Exception):
    """A Custom `name` collides case-insensitively with an existing one
    (ADR §5.4/§5.6.1 POST -> 409)."""


class UnknownStandardSecretError(ValueError):
    """`standard_key` is not in `STANDARD_SECRET_REGISTRY` (ADR §5.6
    PUT -> 404; a programming error for an in-process consumer)."""


# -- Row projections ---------------------------------------------------------


@dataclass(frozen=True)
class StandardSecretRow:
    standard_key: str
    secret_version: int
    updated_at: datetime


@dataclass(frozen=True)
class CustomSecretRow:
    id: str
    name: str
    secret_version: int
    updated_at: datetime


# -- Store -------------------------------------------------------------------


class VaultSecretStore:
    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS vault_secrets (
                    id text PRIMARY KEY,
                    kind text NOT NULL CHECK (kind IN ('standard', 'custom')),
                    standard_key text NULL,
                    custom_name text NULL,
                    secret_ciphertext bytea NOT NULL,
                    secret_version integer NOT NULL DEFAULT 1 CHECK (secret_version >= 1),
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    CONSTRAINT vault_secrets_kind_shape CHECK (
                        (kind = 'standard' AND standard_key IS NOT NULL AND custom_name IS NULL)
                        OR
                        (kind = 'custom' AND custom_name IS NOT NULL AND standard_key IS NULL)
                    )
                )
                """
            )
            await connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS vault_secrets_standard_key_uidx
                ON vault_secrets (standard_key) WHERE standard_key IS NOT NULL
                """
            )
            await connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS vault_secrets_custom_name_uidx
                ON vault_secrets (lower(custom_name)) WHERE custom_name IS NOT NULL
                """
            )

            from .mcp_settings_store import initialize_mcp_profile
            await initialize_mcp_profile(connection)

    # -- metadata reads (never select ciphertext) ---------------------------

    async def list_standard_rows(self) -> dict[str, StandardSecretRow]:
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        SELECT standard_key, secret_version, updated_at
                        FROM vault_secrets
                        WHERE kind = 'standard'
                        """
                    )
                    rows = await cursor.fetchall()
        except (psycopg.Error, OSError):
            raise VaultStorageUnavailableError() from None
        return {
            row["standard_key"]: StandardSecretRow(
                standard_key=row["standard_key"],
                secret_version=row["secret_version"],
                updated_at=row["updated_at"],
            )
            for row in rows
        }

    async def list_custom_rows(self) -> list[CustomSecretRow]:
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        SELECT id, custom_name, secret_version, updated_at
                        FROM vault_secrets
                        WHERE kind = 'custom'
                        ORDER BY created_at ASC, id ASC
                        """
                    )
                    rows = await cursor.fetchall()
        except (psycopg.Error, OSError):
            raise VaultStorageUnavailableError() from None
        return [_custom_row(row) for row in rows]

    # -- writes (ADR §5.6.1: encrypt first, then exactly one statement) ------

    async def set_standard_secret(self, standard_key: str, value: str, *, expected_mcp_revision=None, expected_mcp_versions=None) -> StandardSecretRow:
        """Add (no row yet) or Replace (row exists) -- one identical upsert.
        Raises `UnknownStandardSecretError` for a key outside the registry
        and `CredentialStorageUnavailable` if encryption is impossible
        (in which case the database is never touched)."""
        if get_standard_secret_definition(standard_key) is None:
            raise UnknownStandardSecretError(standard_key)
        if standard_key in MCP_SECRET_KEYS:
            from .mcp_settings_store import save_settings
            await save_settings(self, expected_revision=expected_mcp_revision,
                expected_versions=expected_mcp_versions, changes={standard_key:{"replace":value}})
            return (await self.list_standard_rows())[standard_key]
        ciphertext = credential_encryption.encrypt_bundle({"value": value})
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        INSERT INTO vault_secrets (
                            id, kind, standard_key, secret_ciphertext,
                            secret_version, created_at, updated_at
                        )
                        VALUES (%s, 'standard', %s, %s, 1, now(), now())
                        ON CONFLICT (standard_key) WHERE standard_key IS NOT NULL
                        DO UPDATE SET
                            secret_ciphertext = EXCLUDED.secret_ciphertext,
                            secret_version = vault_secrets.secret_version + 1,
                            updated_at = now()
                        RETURNING standard_key, secret_version, updated_at
                        """,
                        (str(uuid.uuid4()), standard_key, ciphertext),
                    )
                    row = await cursor.fetchone()
        except (psycopg.Error, OSError):
            raise VaultStorageUnavailableError() from None
        assert row is not None
        return StandardSecretRow(
            standard_key=row["standard_key"],
            secret_version=row["secret_version"],
            updated_at=row["updated_at"],
        )

    async def create_custom_secret(self, name: str, value: str) -> CustomSecretRow:
        """`name` must already be trimmed/validated (ADR §5.4). Raises
        `VaultCustomNameConflictError` on a case-insensitive collision, in
        which case nothing is created or altered."""
        ciphertext = credential_encryption.encrypt_bundle({"value": value})
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        INSERT INTO vault_secrets (
                            id, kind, custom_name, secret_ciphertext,
                            secret_version, created_at, updated_at
                        )
                        VALUES (%s, 'custom', %s, %s, 1, now(), now())
                        ON CONFLICT (lower(custom_name)) WHERE custom_name IS NOT NULL
                        DO NOTHING
                        RETURNING id, custom_name, secret_version, updated_at
                        """,
                        (str(uuid.uuid4()), name, ciphertext),
                    )
                    row = await cursor.fetchone()
        except (psycopg.Error, OSError):
            raise VaultStorageUnavailableError() from None
        if row is None:
            raise VaultCustomNameConflictError()
        return _custom_row(row)

    async def replace_custom_secret(self, secret_id: str, value: str) -> CustomSecretRow:
        """Replace the value of the existing Custom row `secret_id`
        (identity by `id`, never by name -- ADR §5.4). Raises
        `VaultSecretNotFoundError` when no such Custom row exists, leaving
        everything untouched."""
        ciphertext = credential_encryption.encrypt_bundle({"value": value})
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        UPDATE vault_secrets
                        SET secret_ciphertext = %s,
                            secret_version = secret_version + 1,
                            updated_at = now()
                        WHERE id = %s AND kind = 'custom'
                        RETURNING id, custom_name, secret_version, updated_at
                        """,
                        (ciphertext, secret_id),
                    )
                    row = await cursor.fetchone()
        except (psycopg.Error, OSError):
            raise VaultStorageUnavailableError() from None
        if row is None:
            raise VaultSecretNotFoundError(secret_id)
        return _custom_row(row)

    # -- runtime resolution (ADR §5.8.3) ---------------------------------------

    async def get_standard_secret_plaintext(self, standard_key: str) -> str | None:
        """Return the decrypted value when the Standard row exists and
        resolves. Return None ONLY when no row exists for `standard_key`
        (the sole condition permitting env fallback). Raise
        `VaultSecretUnavailableError` when a row exists -- or its
        existence cannot be established -- but it cannot be resolved; never
        None in that case.

        The query is exactly `standard_key = %s AND kind = 'standard'`; the
        `custom_name` column never participates (ADR §5.4, §9 item 12).
        """
        if get_standard_secret_definition(standard_key) is None:
            raise UnknownStandardSecretError(standard_key)
        if standard_key in MCP_SECRET_KEYS:
            raise VaultSecretUnavailableError()
        try:
            async with await self._connect() as connection:
                async with connection.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        """
                        SELECT secret_ciphertext
                        FROM vault_secrets
                        WHERE standard_key = %s AND kind = 'standard'
                        """,
                        (standard_key,),
                    )
                    row = await cursor.fetchone()
        except (psycopg.Error, OSError):
            # Cannot establish whether a row exists: not state A.
            raise VaultSecretUnavailableError() from None
        if row is None:
            return None
        try:
            bundle = credential_encryption.decrypt_bundle(bytes(row["secret_ciphertext"]))
        except (CredentialStorageUnavailable, CredentialDecryptionError):
            raise VaultSecretUnavailableError() from None
        value = bundle.get("value")
        if not isinstance(value, str) or not value:
            raise VaultSecretUnavailableError()
        return value

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


def _custom_row(row: dict) -> CustomSecretRow:
    return CustomSecretRow(
        id=row["id"],
        name=row["custom_name"],
        secret_version=row["secret_version"],
        updated_at=row["updated_at"],
    )


vault_secret_store = StoreHandle(VaultSecretStore)


async def resolve_standard_secret(standard_key: str, *, env_var: str) -> str | None:
    """The single intended wiring path for an existing consumer (ADR
    §5.8.3): exactly one named Standard Secret per call, never the whole
    Vault.

      A         no Vault row            -> transitional `env_var` fallback
      B         row resolves            -> the Vault value; env is NOT read
      B-broken  row unresolvable        -> `VaultSecretUnavailableError`
                                           propagates; env is NOT read

    `env_var` is the consumer's current legacy variable name. The result is
    a Python value handed to the caller; it is never written to the
    backend's `os.environ`.
    """
    value = await vault_secret_store.get_standard_secret_plaintext(standard_key)
    # VaultSecretUnavailableError is deliberately not caught here.
    if value is not None:
        return value
    return os.getenv(env_var, "").strip() or None
