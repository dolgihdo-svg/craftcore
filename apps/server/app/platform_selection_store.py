"""In-memory store for the current Platform Selection.

docs/decisions/craftcore-mcp-integration-phase9-platform-selection-snapshot-
adr.md SS5.1/SS7: the single, server-resolved projection of the already-
existing frontend Project/Workspace selection (`selectedProjectId`/
`selectedWorkspaceId`, main.tsx) -- not a second selector, not durable.
Holds at most one PlatformSelection at a time, in the process memory of
ai-platform-backend.service only (not Postgres, not a file). Lost on
backend restart by design (SS5.6): the next GET returns None until the
frontend republishes, which it does on its own next reconciliation/
selection trigger without manual intervention.
"""

from __future__ import annotations

from datetime import UTC, datetime

from .models import PlatformSelection


class PlatformSelectionStore:
    def __init__(self) -> None:
        self._current: PlatformSelection | None = None

    def put(self, project_id: str, workspace_id: str) -> PlatformSelection:
        selection = PlatformSelection(
            project_id=project_id,
            workspace_id=workspace_id,
            updated_at=datetime.now(UTC).isoformat(),
        )
        self._current = selection
        return selection

    def get(self) -> PlatformSelection | None:
        return self._current
