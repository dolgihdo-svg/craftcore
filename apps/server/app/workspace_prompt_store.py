import psycopg
from psycopg.rows import dict_row

from .store_composition import DatabaseConfig, StoreHandle, database_url_from_config



class WorkspacePromptStore:
    """Workspace-scoped, singleton Supporting Entity storing the saved
    Prompt editor value (see docs/decisions/
    project-workflow-product-model-clarification-adr.md §5.9/§5.10).

    Exactly one row may exist per (project_id, workspace_id) pair,
    enforced structurally by the composite primary key -- a Save is an
    upsert, never an insert of a new row, and there is no history/version
    list.
    """

    def __init__(self, database_config: DatabaseConfig) -> None:
        self._database_url = database_url_from_config(database_config)

    async def initialize(self) -> None:
        async with await self._connect() as connection:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS workspace_prompts (
                    project_id text NOT NULL,
                    workspace_id text NOT NULL,
                    text text NOT NULL DEFAULT '',
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (project_id, workspace_id)
                )
                """
            )

    async def get_prompt(self, *, project_id: str, workspace_id: str) -> str:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    SELECT text FROM workspace_prompts
                    WHERE project_id = %s AND workspace_id = %s
                    """,
                    (project_id, workspace_id),
                )
                row = await cursor.fetchone()
        return row["text"] if row is not None else ""

    async def save_prompt(self, *, project_id: str, workspace_id: str, text: str) -> str:
        async with await self._connect() as connection:
            async with connection.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    """
                    INSERT INTO workspace_prompts (project_id, workspace_id, text)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (project_id, workspace_id)
                    DO UPDATE SET text = EXCLUDED.text, updated_at = now()
                    RETURNING text
                    """,
                    (project_id, workspace_id, text),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise RuntimeError("Failed to save workspace prompt.")
        return row["text"]

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)


workspace_prompt_store = StoreHandle(WorkspacePromptStore)
