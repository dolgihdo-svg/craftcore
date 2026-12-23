"""Read-only Workspace Activity Timeline aggregation.

Per docs/decisions/workspace-activity-timeline-foundation-phase1-adr.md:
a synchronous, backend-side, compute-on-read projection over exactly five
already-authoritative, already-Workspace-scoped stores. It owns no
persistent data, introduces no table, no cache, no materialized view, and
mutates nothing. It is advisory and non-authoritative -- never an input to
backend execution decisions -- and remains architecturally separate from
Workspace Snapshot (workspace_snapshot.py), which describes current state
rather than recent historical activity.

Six sources are authorized: the original five (ADR §5) -- Chat creation,
Terminal Execution History, Git Execution History, Artifact creation, and
Workspace Memory document creation -- plus Device Operation History
(Managed-Machine Governance and Device Connections ADR §5.33.7, the
explicit ADR sanction the timeline foundation ADR requires for a sixth
source). Each source is read and mapped by its own small, explicit
function -- there is no shared base class, no generic source-plugin
framework, and no reflection-based mapping layer. Adding another source
means writing one more explicit read+map function pair after a separate
ADR decision, not extending a framework.

Device Operation History stays projection-on-read here (ADR §5.33.7):
`device_operation_history` is the single retained copy; the timeline
never keeps a second copy, and after a Device history Clear those
entries simply stop appearing in future timeline reads while every other
source is unaffected.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from collections.abc import Coroutine
from datetime import UTC, datetime
from typing import Protocol

import psycopg
from pydantic import ValidationError

from .chat_store import ChatSummaryRecord
from .models import (
    ArtifactMetadata,
    GitExecutionHistoryRecord,
    TerminalExecutionHistoryRecord,
    WorkspaceActivityItem,
    WorkspaceActivitySourceError,
    WorkspaceActivitySourceErrorCategory,
    WorkspaceActivitySourceType,
    WorkspaceActivityTimelineResponse,
    WorkspaceMemoryDocument,
)
from .project_store import ProjectStore
logger = logging.getLogger("uvicorn.error")

WORKSPACE_ACTIVITY_TIMELINE_DEFAULT_LIMIT = 50
WORKSPACE_ACTIVITY_TIMELINE_MAX_LIMIT = 100

# One (item, parsed-timestamp) pair per source entry. The parsed datetime is
# an internal sort key only -- WorkspaceActivityItem.occurred_at always
# carries the serialized ISO-8601 string, never a live datetime object.
_ScoredItem = tuple[WorkspaceActivityItem, datetime]


class ChatSource(Protocol):
    async def list_chats(self, *, project_id: str, workspace_id: str) -> list[ChatSummaryRecord]: ...


class TerminalExecutionSource(Protocol):
    def list_completed(
        self, *, project_id: str, workspace_id: str, limit: int
    ) -> list[TerminalExecutionHistoryRecord]: ...


class GitExecutionSource(Protocol):
    async def list_completed(
        self, *, project_id: str, workspace_id: str, limit: int
    ) -> list[GitExecutionHistoryRecord]: ...


class ArtifactSource(Protocol):
    def list_artifacts(self, workspace_path: str) -> list[ArtifactMetadata]: ...


class MemoryDocumentSource(Protocol):
    def list_documents(self, workspace_path: str) -> list[WorkspaceMemoryDocument]: ...


async def build_workspace_activity_timeline(
    *,
    project_id: str,
    workspace_id: str,
    limit: int,
    project_store: ProjectStore,
    chat_store: ChatSource,
    terminal_execution_history_store: TerminalExecutionSource,
    git_execution_history_store: GitExecutionSource,
    artifact_store: ArtifactSource,
    workspace_memory_store: MemoryDocumentSource,
    # Public Distribution ADR §5.7.1 seams S-2/S-3: the sixth source (Device Operation History)
    # is private-edition. `None` (the Public Core) = no `device_operation` source is read.
    device_operation_history_store: object | None = None,
) -> WorkspaceActivityTimelineResponse | None:
    """Resolve the Workspace, read all five sources concurrently, and
    return a bounded, newest-first, merged Timeline.

    Returns None for an unknown Workspace -- the caller is responsible for
    turning that into a 404, matching every other Workspace-scoped
    endpoint's resolve-before-touch shape (see build_workspace_snapshot).
    """
    workspace = project_store.get_workspace(project_id, workspace_id)
    if workspace is None:
        return None

    bounded_limit = max(1, min(limit, WORKSPACE_ACTIVITY_TIMELINE_MAX_LIMIT))

    # Chat and Git Execution History are natively async (ChatStore,
    # GitExecutionHistoryStore). Terminal Execution History and both
    # filesystem-manifest stores (Artifact, Workspace Memory) are
    # synchronous/blocking -- each is offloaded via asyncio.to_thread so a
    # slow disk or DB round trip on one of them never blocks the event
    # loop for other concurrent requests. Five explicit reads, not a
    # generic source-plugin loop.
    reads: dict[WorkspaceActivitySourceType, Coroutine[object, object, list[_ScoredItem]]] = {
        "chat": _read_chat_source(chat_store=chat_store, project_id=project_id, workspace_id=workspace_id),
        "terminal_execution": asyncio.to_thread(
            _read_terminal_execution_source,
            store=terminal_execution_history_store,
            project_id=project_id,
            workspace_id=workspace_id,
            limit=bounded_limit,
        ),
        "git_execution": _read_git_execution_source(
            store=git_execution_history_store,
            project_id=project_id,
            workspace_id=workspace_id,
            limit=bounded_limit,
        ),
        "artifact": asyncio.to_thread(
            _read_artifact_source,
            store=artifact_store,
            workspace_path=workspace.path,
            project_id=project_id,
            workspace_id=workspace_id,
        ),
        "memory_document": asyncio.to_thread(
            _read_memory_document_source,
            store=workspace_memory_store,
            workspace_path=workspace.path,
            project_id=project_id,
            workspace_id=workspace_id,
        ),
    }
    if device_operation_history_store is not None:
        # Managed-Machine Governance and Device Connections ADR §5.33.7: the sixth source,
        # natively async -- `managed_machine_timeline` (private edition). A store handed to an
        # edition without that module is a wiring error and FAILS CLOSED, never ignored.
        if _MANAGED_MACHINE is None:
            raise RuntimeError("Device Operation History is not available in this edition.")
        reads["device_operation"] = _MANAGED_MACHINE.read_device_operation_source(
            store=device_operation_history_store,
            project_id=project_id,
            workspace_id=workspace_id,
            limit=bounded_limit,
        )

    source_types = list(reads.keys())
    results = await asyncio.gather(*reads.values(), return_exceptions=True)

    scored_entries: list[_ScoredItem] = []
    source_errors: list[WorkspaceActivitySourceError] = []
    for source_type, result in zip(source_types, results):
        if isinstance(result, BaseException):
            logger.warning(
                "Workspace activity timeline source failed source_type=%s project_id=%s workspace_id=%s error=%s",
                source_type,
                project_id,
                workspace_id,
                result,
                exc_info=result,
            )
            source_errors.append(
                WorkspaceActivitySourceError(
                    source_type=source_type,
                    category=_classify_source_error(result),
                )
            )
            continue
        scored_entries.extend(result)

    # Newest first, deterministic tie-break by (source_type, source_id).
    # Negating the timestamp keeps a single ascending sort key so the
    # tie-break fields are never affected by a `reverse=True` flag.
    scored_entries.sort(key=lambda scored: (-scored[1].timestamp(), scored[0].source_type, scored[0].source_id))

    entries = [item for item, _ in scored_entries[:bounded_limit]]

    return WorkspaceActivityTimelineResponse(
        project_id=project_id,
        workspace_id=workspace_id,
        generated_at=datetime.now(UTC).isoformat(),
        entries=entries,
        source_errors=source_errors,
    )


def _classify_source_error(exc: BaseException) -> WorkspaceActivitySourceErrorCategory:
    """Bounded, closed classification -- never the exception text itself.

    storage_unavailable: the underlying database/filesystem read itself
    failed. invalid_source_data: a record was read but could not be
    mapped (e.g. an unparseable timestamp). unexpected_source_error: a
    defensive catch-all so the category set stays closed without needing
    an exhaustive exception taxonomy.
    """
    if isinstance(exc, (psycopg.Error, OSError)):
        return "storage_unavailable"
    if isinstance(exc, (ValueError, TypeError, ValidationError)):
        return "invalid_source_data"
    return "unexpected_source_error"


def _normalize_timestamp(value: datetime | str) -> datetime:
    """Normalize a source's raw timestamp (a real datetime for Chat, an
    ISO-8601 string for every other source) to a timezone-aware datetime.

    Raises ValueError for a malformed string or an unsupported type --
    the caller lets this propagate so the whole source is reported via
    source_errors (category invalid_source_data) rather than silently
    dropping or misordering one bad record.
    """
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value)
    else:
        raise ValueError(f"Unsupported Workspace Activity Timeline timestamp type: {type(value)!r}")

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


# --- Chat creation -----------------------------------------------------


async def _read_chat_source(
    *, chat_store: ChatSource, project_id: str, workspace_id: str
) -> list[_ScoredItem]:
    records = await chat_store.list_chats(project_id=project_id, workspace_id=workspace_id)
    return [_map_chat(record, project_id=project_id, workspace_id=workspace_id) for record in records]


def _map_chat(record: ChatSummaryRecord, *, project_id: str, workspace_id: str) -> _ScoredItem:
    # created_at, never updated_at: a rename must not move this activity
    # to the top of the Timeline (ADR §5.1).
    occurred_at = _normalize_timestamp(record.created_at)
    item = WorkspaceActivityItem(
        activity_id=f"chat:{record.id}",
        activity_type="chat_created",
        occurred_at=occurred_at.isoformat(),
        source_type="chat",
        source_id=str(record.id),
        project_id=project_id,
        workspace_id=workspace_id,
        title=record.title,
        summary=f"Chat created with {record.selected_agent}.",
        metadata={"selected_agent": record.selected_agent},
    )
    return item, occurred_at


# --- Terminal Execution History -----------------------------------------


def _read_terminal_execution_source(
    *,
    store: TerminalExecutionSource,
    project_id: str,
    workspace_id: str,
    limit: int,
) -> list[_ScoredItem]:
    records = store.list_completed(project_id=project_id, workspace_id=workspace_id, limit=limit)
    return [_map_terminal_execution(record, project_id=project_id, workspace_id=workspace_id) for record in records]


def _map_terminal_execution(
    record: TerminalExecutionHistoryRecord, *, project_id: str, workspace_id: str
) -> _ScoredItem:
    occurred_at = _normalize_timestamp(record.completed_at)
    item = WorkspaceActivityItem(
        activity_id=f"terminal_execution:{record.execution_id}",
        activity_type="terminal_execution_completed",
        occurred_at=occurred_at.isoformat(),
        source_type="terminal_execution",
        source_id=record.execution_id,
        project_id=project_id,
        workspace_id=workspace_id,
        title=f"Console session completed ({record.agent_id})",
        summary=f"Completion reason: {record.completion_reason}.",
        metadata={
            "agent_id": record.agent_id,
            "provider_id": record.provider_id,
            "completion_reason": record.completion_reason,
            "exit_code": record.exit_code,
        },
    )
    return item, occurred_at


# --- Git Tool Execution History ------------------------------------------


async def _read_git_execution_source(
    *,
    store: GitExecutionSource,
    project_id: str,
    workspace_id: str,
    limit: int,
) -> list[_ScoredItem]:
    records = await store.list_completed(project_id=project_id, workspace_id=workspace_id, limit=limit)
    return [_map_git_execution(record, project_id=project_id, workspace_id=workspace_id) for record in records]


def _map_git_execution(
    record: GitExecutionHistoryRecord, *, project_id: str, workspace_id: str
) -> _ScoredItem:
    occurred_at = _normalize_timestamp(record.finished_at)
    item = WorkspaceActivityItem(
        activity_id=f"git_execution:{record.execution_id}",
        activity_type="git_execution_completed",
        occurred_at=occurred_at.isoformat(),
        source_type="git_execution",
        source_id=record.execution_id,
        project_id=project_id,
        workspace_id=workspace_id,
        title=f"Git {record.action} completed",
        summary=f"Status: {record.status}.",
        metadata={
            "action": record.action,
            "status": record.status,
            "exit_code": record.exit_code,
        },
    )
    return item, occurred_at


# --- Artifact creation ----------------------------------------------------


def _read_artifact_source(
    *,
    store: ArtifactSource,
    workspace_path: str,
    project_id: str,
    workspace_id: str,
) -> list[_ScoredItem]:
    records = store.list_artifacts(workspace_path)
    return [_map_artifact(record, project_id=project_id, workspace_id=workspace_id) for record in records]


def _map_artifact(record: ArtifactMetadata, *, project_id: str, workspace_id: str) -> _ScoredItem:
    occurred_at = _normalize_timestamp(record.created_at)
    metadata: dict[str, str | int | None] = {"mime_type": record.mime_type}
    # ArtifactProducedBy.agent_id is optional; never invent a producer
    # name when it is absent (ADR metadata rules) -- simply omit the key.
    if record.produced_by.agent_id is not None:
        metadata["producer_agent_id"] = record.produced_by.agent_id
    item = WorkspaceActivityItem(
        activity_id=f"artifact:{record.id}",
        activity_type="artifact_created",
        occurred_at=occurred_at.isoformat(),
        source_type="artifact",
        source_id=record.id,
        project_id=project_id,
        workspace_id=workspace_id,
        title=record.filename,
        summary=f"Artifact created ({record.mime_type}).",
        metadata=metadata,
    )
    return item, occurred_at


# --- Workspace Memory document creation -----------------------------------


def _read_memory_document_source(
    *,
    store: MemoryDocumentSource,
    workspace_path: str,
    project_id: str,
    workspace_id: str,
) -> list[_ScoredItem]:
    records = store.list_documents(workspace_path)
    return [_map_memory_document(record, project_id=project_id, workspace_id=workspace_id) for record in records]


def _map_memory_document(
    record: WorkspaceMemoryDocument, *, project_id: str, workspace_id: str
) -> _ScoredItem:
    occurred_at = _normalize_timestamp(record.uploaded_at)
    item = WorkspaceActivityItem(
        activity_id=f"memory_document:{record.id}",
        activity_type="memory_document_created",
        occurred_at=occurred_at.isoformat(),
        source_type="memory_document",
        source_id=record.id,
        project_id=project_id,
        workspace_id=workspace_id,
        title=record.original_filename,
        summary=f"Memory document uploaded ({record.size} bytes).",
        metadata={"mime_type": record.mime_type, "size": record.size},
    )
    return item, occurred_at


# --- Device Operation History (Managed-Machine Governance ADR §5.33.7) ----


# Public Distribution ADR §5.7.1 seams S-2/S-3: the Device Operation History source lives in
# `managed_machine_timeline` (private edition), which imports this module. Loaded here, at the
# very end, by an explicit, name-checked `except ModuleNotFoundError` (a missing dependency of
# ANY OTHER module is re-raised); `import_module` returns the module even when it was imported
# first, and its attributes are only read at call time. `None` = no `device_operation` source.
try:
    _MANAGED_MACHINE = importlib.import_module(f"{__package__}.managed_machine_timeline")
except ModuleNotFoundError as _managed_machine_timeline_error:
    if _managed_machine_timeline_error.name != f"{__package__}.managed_machine_timeline":
        raise
    _MANAGED_MACHINE = None
