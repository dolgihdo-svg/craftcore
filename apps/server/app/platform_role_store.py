"""Platform Roles Library -- Role-Aware Prompt Builder Product Capability
Foundation Phase 2 (docs/decisions/
role-aware-prompt-builder-product-capability-foundation-phase2-adr.md):
a platform-scoped (never Workspace-scoped) Supporting Entity storing role
contracts as PostgreSQL rows (SS5.1/SS5.2/SS5.3) -- the same product-owned,
upsert-capable Postgres pattern `workspace_prompt_store.py`/`target_store.py`
already use, not a new storage technology. This replaces Phase 1's live,
per-Workspace `<workspace_path>/roles/*.md` resolution
(`workspace_role_contracts.py`, removed by this Phase, SS9.2).

Seeded once, idempotently, from this repository's own `<repo_root>/roles/*.md`
at `initialize()` time (SS5.4) as `is_builtin=true` rows -- never re-synced
afterward. This repository's own `roles/*.md` remains solely a dev-governance
artifact for `AGENTS.md`'s Role-Based Execution; after the initial seed it is
never read again by this store (SS5.4's explicit "no live synchronization"
decision).
"""

from __future__ import annotations

import uuid
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from .models import PlatformRole, PlatformRoleDetail
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config


_ROLES_DIRNAME = "roles"
_ROLE_FILE_SUFFIX = ".md"

# managed-machine-governance-and-device-connections-adr.md SS5.19:
# `roles/governed-execution.md` exists under `roles/` only as a reviewable,
# hashable artifact for the automatic managed-machine governance policy. It
# is deliberately NOT a user-selectable role -- not in the Canonical
# Execution Role inventory, not in the composer, and, by this exclusion,
# not seeded into `platform_roles` as a selectable Prompt Builder role
# either. Keyed on the file stem, matched the same normalized way the seed
# keys its rows.
_SEED_EXCLUDED_ROLE_STEMS = frozenset({"governed-execution"})

# managed-machine-governance-and-device-connections-adr.md SS5.31: the two
# managed-machine operational role contracts were generalized and their
# files renamed (roles/vps-storage-audit.md -> roles/storage-audit.md,
# roles/vps-safe-cleanup.md -> roles/safe-cleanup.md). A database seeded by
# the pre-rename code holds `is_builtin=true` rows under the legacy stems;
# the `ON CONFLICT DO NOTHING` seed below would then add a SECOND row under
# the new stem, leaving a stale duplicate built-in role selectable in the
# Prompt Builder. `_migrate_renamed_builtin_roles()` performs the smallest
# targeted reconciliation, once, before the seed, inside the same
# transaction. (legacy stem, current stem):
_RENAMED_BUILTIN_ROLES: tuple[tuple[str, str], ...] = (
    ("vps-storage-audit", "storage-audit"),
    ("vps-safe-cleanup", "safe-cleanup"),
)

# ADR SS5.6: the same bound Phase 1's `resolve_role_contract()` already
# applied to a file read from disk, applied identically here to a value
# read from `platform_roles` -- the constant and its rationale (bounded
# injection into one composed generation prompt) are unchanged, only the
# source of the text changed.
MAX_ROLE_CONTRACT_LENGTH = 8_000

# ADR SS5.8: an implementation-detail bound on an imported `.md` file's raw
# byte size -- deliberately not fixed by the ADR itself, the same
# discipline `MAX_ROLE_CONTRACT_LENGTH` and `MAX_MEMORY_DOCUMENT_BYTES`
# (`workspace_memory_store.py`) already follow.
MAX_IMPORTED_ROLE_BYTES = 200 * 1024


class PlatformRoleError(Exception):
    """Domain-level import/validation failure (ADR SS5.8) -- the caller
    turns this into a 400 response, never a partial write.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class PlatformRoleConflictError(PlatformRoleError):
    """The imported role's normalized name already matches an existing
    role (ADR SS5.8: "no silent overwrite") -- the caller turns this into
    a 409 response. The existing role is left completely untouched.
    """


class PlatformRoleBuiltinProtectedError(PlatformRoleError):
    """A delete was attempted against an `is_builtin=true` row (Phase 3
    ADR SS5.4: built-in roles are never deletable, under any condition)
    -- the caller turns this into a 409 response. The existing row is
    left completely untouched.
    """


class PlatformRoleMigrationConflictError(PlatformRoleError):
    """A renamed built-in role (managed-machine-governance-and-device-
    connections-adr.md SS5.31) cannot be reconciled because its current
    normalized name is already held by a non-built-in (custom) role, or
    because the current contract file is missing. `initialize()` fails
    closed rather than overwriting, merging, or deleting the user's custom
    role; the operator must resolve the collision explicitly (rename or
    remove the custom role) before the backend can start.
    """


def _normalize_role_name(name: str) -> str:
    # Same normalized, case-insensitive, trimmed matching AGENTS.md's own
    # Role-Based Execution already defines, and that
    # `workspace_role_contracts.resolve_role_contract()` already applied
    # (`.strip().casefold()`) -- not a second, independently invented rule
    # (ADR SS5.3).
    return name.strip().casefold()


def _repository_roles_directory() -> Path:
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / _ROLES_DIRNAME


class PlatformRoleStore:
    """Platform-scoped Supporting Entity store for `platform_roles`."""

    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS platform_roles (
                    id uuid PRIMARY KEY,
                    name text NOT NULL,
                    normalized_name text NOT NULL UNIQUE,
                    contract_text text NOT NULL,
                    is_builtin boolean NOT NULL DEFAULT false,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            await self._migrate_renamed_builtin_roles(connection)
            await self._seed_from_repository_roles(connection)

    async def _migrate_renamed_builtin_roles(self, connection: psycopg.AsyncConnection) -> None:
        """ADR SS5.31: reconcile any pre-rename `is_builtin=true` rows to the
        current canonical identity BEFORE the repository seed runs, so a
        deployed database never ends up with both the legacy and the
        current built-in role selectable at once.

        Scope is exactly the two renamed managed-machine role contracts and
        `is_builtin=true` rows only -- a custom (`is_builtin=false`) role
        that merely happens to carry a legacy name is never touched. Runs
        inside `initialize()`'s single transaction, so any failure
        (including a custom-name collision) rolls the whole initialization
        back rather than leaving a half-migrated pair.
        """
        roles_dir = _repository_roles_directory()
        async with connection.cursor(row_factory=dict_row) as cursor:
            for legacy_stem, current_stem in _RENAMED_BUILTIN_ROLES:
                legacy_normalized = _normalize_role_name(legacy_stem)
                current_normalized = _normalize_role_name(current_stem)

                await cursor.execute(
                    "SELECT id, is_builtin FROM platform_roles WHERE normalized_name = %s",
                    (legacy_normalized,),
                )
                legacy_row = await cursor.fetchone()
                if legacy_row is None or not legacy_row["is_builtin"]:
                    # Case D (nothing to migrate), or a coincidental custom
                    # role under the legacy name -- leave both alone.
                    continue

                await cursor.execute(
                    "SELECT id, is_builtin FROM platform_roles WHERE normalized_name = %s",
                    (current_normalized,),
                )
                current_row = await cursor.fetchone()

                if current_row is not None and not current_row["is_builtin"]:
                    # Case C: the current name is occupied by a custom role.
                    raise PlatformRoleMigrationConflictError(
                        f'Cannot migrate built-in role "{legacy_stem}" to "{current_stem}": a '
                        f'custom platform role already uses the name "{current_stem}". Rename or '
                        "remove that custom role and restart."
                    )

                if current_row is not None:
                    # Case B: the current built-in already exists and is
                    # authoritative -- drop only the legacy built-in row.
                    await cursor.execute(
                        "DELETE FROM platform_roles WHERE id = %s AND is_builtin = true",
                        (legacy_row["id"],),
                    )
                    if cursor.rowcount != 1:
                        # Case E: the legacy row's ownership changed between
                        # the SELECT and the DELETE -- fail closed.
                        raise PlatformRoleMigrationConflictError(
                            f'Cannot remove legacy built-in role "{legacy_stem}": its ownership '
                            "state changed unexpectedly during initialization."
                        )
                    continue

                # Case A: repurpose the legacy built-in row in place, so its
                # id/created_at are preserved and no duplicate is created,
                # and refresh its content to the current generalized
                # contract (never keep stale VPS text).
                current_file = roles_dir / f"{current_stem}{_ROLE_FILE_SUFFIX}"
                if not current_file.is_file():
                    # Case E: the renamed contract file is missing -- fail
                    # closed rather than migrate to empty/unknown content.
                    raise PlatformRoleMigrationConflictError(
                        f'Cannot migrate built-in role "{legacy_stem}": the current contract file '
                        f'"{current_file.name}" is missing.'
                    )
                contract_text = current_file.read_text(encoding="utf-8", errors="replace")
                try:
                    await cursor.execute(
                        """
                        UPDATE platform_roles
                        SET name = %s, normalized_name = %s, contract_text = %s, updated_at = now()
                        WHERE id = %s AND is_builtin = true
                        """,
                        (current_stem, current_normalized, contract_text, legacy_row["id"]),
                    )
                except psycopg.errors.UniqueViolation as exc:
                    # Case E: a concurrent writer created the current name
                    # between our checks -- fail closed.
                    raise PlatformRoleMigrationConflictError(
                        f'Cannot migrate built-in role "{legacy_stem}" to "{current_stem}": the '
                        "target name was created concurrently."
                    ) from exc
                if cursor.rowcount != 1:
                    # Case E: the legacy row's ownership changed between the
                    # SELECT and the UPDATE -- fail closed, do not guess.
                    raise PlatformRoleMigrationConflictError(
                        f'Cannot migrate built-in role "{legacy_stem}": its ownership state '
                        "changed unexpectedly during initialization."
                    )

    async def _seed_from_repository_roles(self, connection: psycopg.AsyncConnection) -> None:
        # ADR SS5.4: one-time, idempotent seed -- INSERT ... ON CONFLICT
        # DO NOTHING keyed on the same UNIQUE(normalized_name) constraint
        # that also protects /import (SS5.8), so a role already present
        # (built-in or previously imported under the same normalized name)
        # is never overwritten, and re-running this at every backend
        # restart is always safe.
        roles_dir = _repository_roles_directory()
        if not roles_dir.is_dir():
            return
        for entry in sorted(roles_dir.iterdir()):
            if not (entry.is_file() and entry.suffix == _ROLE_FILE_SUFFIX):
                continue
            if entry.stem in _SEED_EXCLUDED_ROLE_STEMS:
                # ADR SS5.19: the automatic managed-machine governance
                # policy is never a selectable Prompt Builder role.
                continue
            name = entry.stem
            contract_text = entry.read_text(encoding="utf-8", errors="replace")
            await connection.execute(
                """
                INSERT INTO platform_roles (id, name, normalized_name, contract_text, is_builtin)
                VALUES (%s, %s, %s, %s, true)
                ON CONFLICT (normalized_name) DO NOTHING
                """,
                (str(uuid.uuid4()), name, _normalize_role_name(name), contract_text),
            )

    async def list_roles(self) -> list[PlatformRole]:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT id, name, is_builtin FROM platform_roles
                    ORDER BY name ASC
                    """
                )
                rows = await cursor.fetchall()
        return [PlatformRole(id=str(row["id"]), name=row["name"], is_builtin=row["is_builtin"]) for row in rows]

    async def get_role_detail(self, role_id: str) -> PlatformRoleDetail | None:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT id, name, is_builtin, contract_text FROM platform_roles
                    WHERE id = %s
                    """,
                    (role_id,),
                )
                row = await cursor.fetchone()
        if row is None:
            return None
        return PlatformRoleDetail(
            id=str(row["id"]), name=row["name"], is_builtin=row["is_builtin"], contract_text=row["contract_text"]
        )

    async def get_role_by_name(self, role_name: str) -> tuple[str, str] | None:
        """Resolves `role_name` for Prompt Builder's own generation call
        (ADR SS5.6) -- the platform-owned analog of Phase 1's
        `resolve_role_contract()`. Returns `(canonical_name, contract_text)`
        with `contract_text` already bounded by `MAX_ROLE_CONTRACT_LENGTH`,
        exactly the discipline the Phase 1 function already applied to a
        file read from disk. Never raises for an unresolved name --
        returns `None`, matching Phase 1's own contract exactly.
        """
        normalized_target = _normalize_role_name(role_name)
        if not normalized_target:
            return None
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT name, contract_text FROM platform_roles
                    WHERE normalized_name = %s
                    """,
                    (normalized_target,),
                )
                row = await cursor.fetchone()
        if row is None:
            return None
        contract_text = row["contract_text"]
        if len(contract_text) > MAX_ROLE_CONTRACT_LENGTH:
            contract_text = contract_text[:MAX_ROLE_CONTRACT_LENGTH] + "\n...[truncated]"
        return row["name"], contract_text

    async def import_role(self, *, name: str, contract_text: str) -> PlatformRoleDetail:
        """Adds one role authored outside the product (ADR SS5.8) --
        always `is_builtin=false`; no caller of this method may set
        `is_builtin=true`, that remains the seed's own, sole privilege
        (SS5.4). Raises `PlatformRoleConflictError` on a name collision
        (case-insensitive, trimmed) -- the existing row is never touched.
        """
        normalized_name = _normalize_role_name(name)
        if not normalized_name:
            raise PlatformRoleError("A role name is required.")
        if not contract_text.strip():
            raise PlatformRoleError("The role contract text is empty.")

        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                try:
                    await cursor.execute(
                        """
                        INSERT INTO platform_roles (id, name, normalized_name, contract_text, is_builtin)
                        VALUES (%s, %s, %s, %s, false)
                        RETURNING id, name, is_builtin, contract_text
                        """,
                        (str(uuid.uuid4()), name.strip(), normalized_name, contract_text),
                    )
                except psycopg.errors.UniqueViolation as exc:
                    raise PlatformRoleConflictError(
                        f'A platform role named "{name.strip()}" already exists.'
                    ) from exc
                row = await cursor.fetchone()
                if row is None:
                    raise RuntimeError("Failed to import platform role.")
        return PlatformRoleDetail(
            id=str(row["id"]), name=row["name"], is_builtin=row["is_builtin"], contract_text=row["contract_text"]
        )

    async def delete_role(self, role_id: str) -> bool:
        """Removes one Added role (Phase 3 ADR SS5.2/SS5.4). Returns
        `True` if a non-built-in row was deleted, `False` if no row with
        `role_id` exists at all. Raises `PlatformRoleBuiltinProtectedError`
        if the row exists but `is_builtin=true` -- that row is left
        completely untouched.

        The `is_builtin=false` guard is enforced by the same statement
        that performs the delete (`WHERE ... AND is_builtin = false`),
        not by a preceding, separately vulnerable `SELECT` + `if` --
        removing the check-then-delete race for the protection rule
        itself, the same discipline `import_role()`'s reliance on the
        `UNIQUE(normalized_name)` constraint already applies to the
        conflict case (ADR SS5.2). A classifying follow-up `SELECT` runs
        only when the delete itself affected zero rows.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    DELETE FROM platform_roles
                    WHERE id = %s AND is_builtin = false
                    RETURNING id
                    """,
                    (role_id,),
                )
                deleted_row = await cursor.fetchone()
                if deleted_row is not None:
                    return True

                await cursor.execute(
                    """
                    SELECT is_builtin FROM platform_roles WHERE id = %s
                    """,
                    (role_id,),
                )
                existing_row = await cursor.fetchone()
        if existing_row is None:
            return False
        raise PlatformRoleBuiltinProtectedError("Built-in platform roles cannot be deleted.")

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


platform_role_store = StoreHandle(PlatformRoleStore)
