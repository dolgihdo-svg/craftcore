"""Secure Credentials Vault Foundation Phase 1 ADR §5.6: the metadata-only
Vault API under `/api/secrets`.

Like `credential_api.py`, every mutating handler parses the raw body itself
and raises only a sanitized `VaultApiError` from a closed set of
`error_code`s with fixed text -- never FastAPI's default 422 path, whose
`input` field would echo a rejected secret (ADR §9 item 5). Error text never
contains a submitted value, and does not even echo submitted field names or
path identifiers.

Read/list/write responses carry only metadata (`configured`,
`migration_ready`, `secret_version`, `updated_at`, `id`, `name`) -- never
plaintext, ciphertext, or master-key material (ADR §9 items 1-4). There is
deliberately no reveal, export, or DELETE route, and no MCP surface (ADR
§5.6, §6).
"""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request

from .credential_encryption import CredentialStorageUnavailable
from .mcp_settings_contract import MCP_SECRET_KEYS, McpSettingsError
from .mcp_settings_store import save_settings
from .models import (
    CustomSecretListResponse,
    CustomSecretMetadata,
    StandardSecretListResponse,
    StandardSecretStatus,
)
from .vault_secret_store import (
    STANDARD_SECRET_REGISTRY,
    CustomSecretRow,
    StandardSecretRow,
    VaultCustomNameConflictError,
    VaultSecretNotFoundError,
    VaultStorageUnavailableError,
    get_standard_secret_definition,
    vault_secret_store,
)

router = APIRouter(prefix="/api/secrets", tags=["secrets"])

# ADR §5.4: Custom name length after trim, inclusive.
_MIN_NAME_LENGTH = 1
_MAX_NAME_LENGTH = 200
# Generous upper bound on a submitted secret value; guards the request
# path only (not an ADR contract value).
_MAX_VALUE_LENGTH = 16 * 1024

_STORAGE_UNAVAILABLE = "Vault storage is not available on the server."


class VaultApiError(HTTPException):
    """A sanitized Vault-endpoint failure with a closed `error_code` and
    fixed human text. Never carries the rejected input or an underlying
    exception message."""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        self.error_code = error_code
        super().__init__(status_code=status_code, detail={"error_code": error_code, "message": message})


def _bad_shape(message: str = "The request body is not a valid secret payload.") -> VaultApiError:
    return VaultApiError(422, "invalid_request_shape", message)


def _invalid_field(field_name: str, rule: str) -> VaultApiError:
    return VaultApiError(422, "invalid_field", f"Field {field_name} is invalid: {rule}.")


def _storage_unavailable() -> VaultApiError:
    return VaultApiError(503, "vault_storage_unavailable", _STORAGE_UNAVAILABLE)


async def _read_json_object(request: Request, allowed_fields: set[str]) -> dict:
    raw = await request.body()
    try:
        parsed = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise _bad_shape("The request body is not valid JSON.") from None
    if not isinstance(parsed, dict):
        raise _bad_shape("The request body must be a JSON object.")
    if set(parsed.keys()) - allowed_fields:
        # Deliberately does not name the offending field: a mis-keyed
        # secret must never be echoed back, even as a key.
        raise VaultApiError(422, "unknown_field", "The request body contains an unknown field.")
    return parsed


def _validate_value(value: object) -> str:
    if not isinstance(value, str):
        raise _invalid_field("value", "must be a string")
    if not value.strip():
        raise _invalid_field("value", "must not be empty")
    if len(value) > _MAX_VALUE_LENGTH:
        raise _invalid_field("value", f"must be at most {_MAX_VALUE_LENGTH} characters")
    return value


def _validate_custom_name(value: object) -> str:
    """ADR §5.4: trim, then 1..200 characters; no other syntax rule."""
    if not isinstance(value, str):
        raise _invalid_field("name", "must be a string")
    trimmed = value.strip()
    if len(trimmed) < _MIN_NAME_LENGTH:
        raise _invalid_field("name", "must not be empty")
    if len(trimmed) > _MAX_NAME_LENGTH:
        raise _invalid_field("name", f"must be at most {_MAX_NAME_LENGTH} characters")
    return trimmed


def _standard_status(
    standard_key: str, label: str, migration_capable: bool, row: StandardSecretRow | None
) -> StandardSecretStatus:
    configured = row is not None
    return StandardSecretStatus(
        standard_key=standard_key,
        label=label,
        configured=configured,
        # ADR §7.2: configured AND every registered consumer is Vault-wired
        # in the deployed code (a static registry fact, not a DB probe).
        migration_ready=configured and migration_capable,
        secret_version=row.secret_version if row is not None else None,
        updated_at=row.updated_at.isoformat() if row is not None else None,
    )


def _custom_metadata(row: CustomSecretRow) -> CustomSecretMetadata:
    return CustomSecretMetadata(
        id=row.id,
        name=row.name,
        secret_version=row.secret_version,
        updated_at=row.updated_at.isoformat(),
    )


@router.get("/standard")
async def list_standard_secrets() -> StandardSecretListResponse:
    try:
        rows = await vault_secret_store.list_standard_rows()
    except VaultStorageUnavailableError:
        raise _storage_unavailable() from None
    # ADR §5.6: always every registry entry, whatever the database holds.
    return StandardSecretListResponse(
        secrets=[
            _standard_status(
                definition.standard_key,
                definition.label,
                definition.all_consumers_vault_wired,
                rows.get(definition.standard_key),
            )
            for definition in STANDARD_SECRET_REGISTRY
        ]
    )


@router.put("/standard/{standard_key}")
async def put_standard_secret(standard_key: str, request: Request) -> StandardSecretStatus:
    """One endpoint for both Add and Replace (ADR §5.6): the body is the new
    value only."""
    definition = get_standard_secret_definition(standard_key)
    if definition is None:
        raise VaultApiError(404, "standard_secret_not_found", "Unknown standard secret.")
    body = await _read_json_object(request, {"value", "expected_mcp_revision", "expected_mcp_versions"} if standard_key in MCP_SECRET_KEYS else {"value"})
    if "value" not in body:
        raise _bad_shape("value is required.")
    # Standard values are tokens/keys/ids: edge whitespace (e.g. a pasted
    # trailing newline) is never meaningful and the legacy env path trimmed
    # it too, so it is normalized once here.
    value = _validate_value(body.get("value")).strip()
    try:
        if standard_key in MCP_SECRET_KEYS:
            await save_settings(vault_secret_store,expected_revision=body.get("expected_mcp_revision"),
                expected_versions=body.get("expected_mcp_versions"),changes={standard_key:{"replace":value}})
            row=(await vault_secret_store.list_standard_rows())[standard_key]
        else:
            row = await vault_secret_store.set_standard_secret(definition.standard_key, value)
    except McpSettingsError as exc:
        raise VaultApiError(exc.status,exc.code,"MCP secret update failed; reload Settings and retry.") from None
    except (CredentialStorageUnavailable, VaultStorageUnavailableError):
        raise _storage_unavailable() from None
    return _standard_status(
        definition.standard_key, definition.label, definition.all_consumers_vault_wired, row
    )


@router.get("/custom")
async def list_custom_secrets() -> CustomSecretListResponse:
    try:
        rows = await vault_secret_store.list_custom_rows()
    except VaultStorageUnavailableError:
        raise _storage_unavailable() from None
    return CustomSecretListResponse(secrets=[_custom_metadata(row) for row in rows])


@router.post("/custom", status_code=201)
async def create_custom_secret(request: Request) -> CustomSecretMetadata:
    body = await _read_json_object(request, {"name", "value"})
    if "name" not in body or "value" not in body:
        raise _bad_shape("name and value are required.")
    name = _validate_custom_name(body.get("name"))
    value = _validate_value(body.get("value"))
    try:
        row = await vault_secret_store.create_custom_secret(name, value)
    except VaultCustomNameConflictError:
        raise VaultApiError(
            409, "custom_secret_conflict", "A custom secret with this name already exists."
        ) from None
    except (CredentialStorageUnavailable, VaultStorageUnavailableError):
        raise _storage_unavailable() from None
    return _custom_metadata(row)


@router.patch("/custom/{secret_id}")
async def replace_custom_secret(secret_id: str, request: Request) -> CustomSecretMetadata:
    """Replace the value of the existing Custom Secret; identity is `id`,
    there is no rename (ADR §5.4/§5.6)."""
    body = await _read_json_object(request, {"value"})
    if "value" not in body:
        raise _bad_shape("value is required.")
    value = _validate_value(body.get("value"))
    try:
        row = await vault_secret_store.replace_custom_secret(secret_id, value)
    except VaultSecretNotFoundError:
        raise VaultApiError(404, "custom_secret_not_found", "Custom secret not found.") from None
    except (CredentialStorageUnavailable, VaultStorageUnavailableError):
        raise _storage_unavailable() from None
    return _custom_metadata(row)
