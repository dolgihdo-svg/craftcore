import psycopg
from psycopg.rows import dict_row

from .models import ArtifactMilestoneLink
from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config



class ArtifactMilestoneLinkStore:
    """Project-owned Supporting Entity registry for Artifact <-> Milestone
    links -- see
    docs/decisions/milestone-activity-linkage-foundation-phase1-adr.md.

    Mirrors `TargetStore` (target_store.py) exactly: a dedicated Postgres
    table, no synthetic id, no foreign keys (Artifact lives in a filesystem
    manifest, Milestone lives inside `storage/projects.json` -- neither is
    a Postgres row this table could reference), and only the operations
    Phase 1 needs (upsert/list/delete). `artifact_id`/`milestone_id` are
    never validated by this store itself -- the caller (main.py) resolves
    Workspace -> Artifact -> Milestone ownership *before* calling any
    method here (ADR SS8); this store trusts its caller the same way
    `TargetStore` already does.

    Keyed by `(project_id, artifact_id)` -- never `artifact_id` alone --
    so that two Project identities observing the same underlying Artifact
    (a pre-existing, out-of-scope shared-`workspace_path` condition, ADR
    SS3/SS6.2) always keep fully independent link rows.
    """

    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS artifact_milestone_links (
                    project_id text NOT NULL,
                    workspace_id text NOT NULL,
                    artifact_id text NOT NULL,
                    milestone_id text NOT NULL,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (project_id, artifact_id)
                )
                """
            )
            await connection.execute(
                """
                CREATE INDEX IF NOT EXISTS artifact_milestone_links_project_workspace_idx
                ON artifact_milestone_links (project_id, workspace_id)
                """
            )

    async def upsert_link(
        self,
        *,
        project_id: str,
        workspace_id: str,
        artifact_id: str,
        milestone_id: str,
    ) -> ArtifactMilestoneLink:
        """Create the `(project_id, artifact_id)` row if absent, or replace
        its `workspace_id`/`milestone_id` if present.

        `updated_at` only advances when `workspace_id` or `milestone_id`
        actually changes -- resubmitting the identical link is therefore
        fully idempotent, including the returned `updated_at` value, not
        only "no duplicate row" (ADR SS9.1). `created_at` is never touched
        by the `DO UPDATE` branch, so it always reflects the row's original
        creation, regardless of how many times the link is later replaced.
        """
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    INSERT INTO artifact_milestone_links (
                        project_id, workspace_id, artifact_id, milestone_id,
                        created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, now(), now())
                    ON CONFLICT (project_id, artifact_id) DO UPDATE SET
                        workspace_id = EXCLUDED.workspace_id,
                        milestone_id = EXCLUDED.milestone_id,
                        updated_at = CASE
                            WHEN artifact_milestone_links.workspace_id = EXCLUDED.workspace_id
                             AND artifact_milestone_links.milestone_id = EXCLUDED.milestone_id
                            THEN artifact_milestone_links.updated_at
                            ELSE now()
                        END
                    RETURNING project_id, workspace_id, artifact_id, milestone_id,
                              created_at, updated_at
                    """,
                    (project_id, workspace_id, artifact_id, milestone_id),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise RuntimeError("Failed to upsert artifact milestone link.")
                return _link_from_row(row)

    async def list_links(self, *, project_id: str, workspace_id: str) -> list[ArtifactMilestoneLink]:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT project_id, workspace_id, artifact_id, milestone_id,
                           created_at, updated_at
                    FROM artifact_milestone_links
                    WHERE project_id = %s AND workspace_id = %s
                    ORDER BY created_at ASC
                    """,
                    (project_id, workspace_id),
                )
                rows = await cursor.fetchall()
        return [_link_from_row(row) for row in rows]

    async def delete_link(self, *, project_id: str, artifact_id: str) -> bool:
        async with await self._connect() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    DELETE FROM artifact_milestone_links
                    WHERE project_id = %s AND artifact_id = %s
                    """,
                    (project_id, artifact_id),
                )
                return cursor.rowcount > 0

    async def delete_links_for_milestone(self, *, project_id: str, milestone_id: str) -> int:
        async with await self._connect() as connection:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """
                    DELETE FROM artifact_milestone_links
                    WHERE project_id = %s AND milestone_id = %s
                    """,
                    (project_id, milestone_id),
                )
                return cursor.rowcount

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


def _link_from_row(row: dict) -> ArtifactMilestoneLink:
    return ArtifactMilestoneLink(
        project_id=row["project_id"],
        workspace_id=row["workspace_id"],
        artifact_id=row["artifact_id"],
        milestone_id=row["milestone_id"],
        created_at=row["created_at"].isoformat(),
        updated_at=row["updated_at"].isoformat(),
    )


artifact_milestone_link_store = StoreHandle(ArtifactMilestoneLinkStore)
