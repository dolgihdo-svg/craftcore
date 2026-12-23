import { useEffect, useState } from 'react';
import type { ArtifactMetadata } from '../model/artifacts';
import { fetchArtifactMetadataById } from '../api/artifacts';
import { formatFileSize } from '../ui/formatFileSize';
import type { PendingExternalOperationRecord, PendingExternalOperationState } from './model';
import type { PresentPendingOperation } from './presentation';

function formatPendingOperationState(state: PendingExternalOperationState): string {
  if (state === 'prepared') return 'Awaiting your decision';
  if (state === 'approved') return 'Approved — starting';
  if (state === 'executing') return 'Executing';
  if (state === 'executed_ok') return 'Executed';
  if (state === 'executed_error') return 'Execution failed';
  if (state === 'executed_timeout') return 'Execution timed out';
  return 'Rejected';
}

// Agent Tool Invocation Foundation (docs/decisions/
// agent-tool-invocation-foundation-adr.md SS5.8): the UI a human uses to
// inspect and Approve/Reject every currently-prepared or in-flight
// external-boundary Tool Invocation for this Workspace -- independent of
// which Chat/message originally declared it, mirroring ArtifactsOverlay's
// own Workspace-scoped, non-chat-embedded shape rather than
// WorkspaceUpdateProposalCard's per-message shape, since a Pending
// External Operation's own lifecycle is deliberately decoupled from the
// Chat Run that created it (ADR SS5.4).
export function PendingExternalOperationsOverlay({
  operations,
  isLoading,
  error,
  decidingOperationId,
  projectId,
  workspaceId,
  onRefresh,
  onClose,
  onApprove,
  onReject,
  presentOperation,
}: {
  operations: PendingExternalOperationRecord[];
  isLoading: boolean;
  error: string;
  decidingOperationId: string;
  projectId: string;
  workspaceId: string;
  onRefresh: () => void;
  onClose: () => void;
  onApprove: (operation: PendingExternalOperationRecord) => void;
  onReject: (operation: PendingExternalOperationRecord) => void;
  presentOperation?: PresentPendingOperation;
}) {
  const isAnyDecisionPending = decidingOperationId !== '';

  // ADR SS5.11: additive-only artifact metadata enrichment, self-contained
  // to this overlay -- a local id -> metadata cache, lazily fetched for
  // every currently-listed artifact_id not already cached. 'error' marks
  // an id whose fetch failed, so the raw id can still be shown as a
  // fallback rather than blocking the rest of the overlay.
  const [artifactMetadataById, setArtifactMetadataById] = useState<Record<string, ArtifactMetadata | 'error'>>({});

  useEffect(() => {
    if (!projectId || !workspaceId) return;
    const missingArtifactIds = Array.from(
      new Set(
        operations
          .map((operation) => operation.artifact_id)
          .filter((artifactId): artifactId is string => Boolean(artifactId) && !(artifactId! in artifactMetadataById)),
      ),
    );
    if (missingArtifactIds.length === 0) return;

    let cancelled = false;
    void Promise.all(
      missingArtifactIds.map(async (artifactId) => {
        try {
          const metadata = await fetchArtifactMetadataById({ artifactId, projectId, workspaceId });
          return [artifactId, metadata] as const;
        } catch {
          return [artifactId, 'error'] as const;
        }
      }),
    ).then((entries) => {
      if (cancelled) return;
      setArtifactMetadataById((current) => {
        const next = { ...current };
        for (const [artifactId, value] of entries) next[artifactId] = value;
        return next;
      });
    });
    return () => {
      cancelled = true;
    };
  }, [operations, projectId, workspaceId, artifactMetadataById]);

  return (
    <div className="overlay-backdrop modal-backdrop" role="presentation" onClick={onClose}>
      <section
        className="artifacts-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="pending-external-operations-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="artifacts-modal-header">
          <div>
            <h2 id="pending-external-operations-modal-title">Pending Operations</h2>
            <span>
              External-boundary Tool actions your agent has prepared but not executed. Nothing here has taken effect
              outside CraftCore yet — Approve or Reject each one explicitly.
            </span>
          </div>
          <div className="artifacts-modal-actions">
            <button type="button" className="secondary-action" onClick={onRefresh} disabled={isLoading || isAnyDecisionPending}>
              {isLoading ? 'Refreshing…' : 'Refresh'}
            </button>
            <button type="button" className="secondary-action" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        {error && (
          <div className="memory-error" role="alert">
            {error}
          </div>
        )}

        <div className="artifacts-list">
          {isLoading ? (
            <div className="artifacts-empty">Loading pending operations.</div>
          ) : error ? null : operations.length > 0 ? (
            operations.map((operation) => {
              const presentation = presentOperation?.(operation);
              return (
                <div key={operation.id} className="tool-result">
                  <div className="tool-result-header">
                    <strong>
                      {operation.tool_id} / {operation.action}
                    </strong>
                    <span>{formatPendingOperationState(operation.state)}</span>
                  </div>
                  <dl className="tool-result-meta">
                    <div>
                      <dt>Destination</dt>
                      <dd>{operation.resolved_destination}</dd>
                    </div>
                    {operation.artifact_id && (
                      <div>
                        <dt>Artifact</dt>
                        <dd>
                          {(() => {
                            const metadata = artifactMetadataById[operation.artifact_id];
                            if (!metadata) return 'Loading artifact details…';
                            if (metadata === 'error') return operation.artifact_id;
                            return `${metadata.filename} · ${metadata.mime_type} · ${formatFileSize(metadata.size)}`;
                          })()}
                        </dd>
                      </div>
                    )}
                    <div>
                      <dt>Prepared</dt>
                      <dd>{new Date(operation.created_at).toLocaleString()}</dd>
                    </div>
                  </dl>
                  {operation.action === 'send_text' && typeof operation.params.text === 'string' && (
                    // ADR SS5.11 (Revision 2, closing ADR Review Finding 1):
                    // the exact send_text payload, verbatim and in full,
                    // before Approve/Reject -- params is part of the same
                    // immutable record resolved_destination/artifact_id
                    // already live on, so this can never drift from what
                    // actually executes.
                    <div className="tool-output-block">
                      <strong>Message text</strong>
                      <pre>{operation.params.text}</pre>
                    </div>
                  )}
                  {presentation?.payload}
                  {operation.state === 'prepared' && (
                    <div className="artifacts-modal-actions">
                      <button
                        type="button"
                        className="primary-action"
                        onClick={() => onApprove(operation)}
                        disabled={decidingOperationId === operation.id}
                      >
                        {decidingOperationId === operation.id ? 'Approving…' : 'Approve'}
                      </button>
                      <button
                        type="button"
                        className="secondary-action"
                        onClick={() => onReject(operation)}
                        disabled={decidingOperationId === operation.id}
                        {...presentation?.reject?.attributes}
                      >
                        {decidingOperationId === operation.id ? 'Rejecting…' : 'Reject'}
                      </button>
                      {presentation?.reject?.hint}
                    </div>
                  )}
                  {(operation.state === 'approved' || operation.state === 'executing') && (
                    <div className="artifacts-empty">
                      In progress — this Pending Operation is claimed for execution and cannot be re-approved or
                      rejected.
                    </div>
                  )}
                  {operation.result && (
                    <div className="tool-output-block">
                      <strong>Execution result</strong>
                      <pre>
                        {operation.result.status}
                        {operation.result.stderr ? `\n${operation.result.stderr}` : ''}
                      </pre>
                    </div>
                  )}
                  {operation.failure_reason === 'artifact_unavailable' && (
                    <div className="memory-error" role="alert">
                      The Artifact this operation was bound to is no longer available in this Workspace.
                    </div>
                  )}
                  {operation.failure_reason === 'recipient_unavailable' && (
                    // Telegram MTProto Outbound Delivery Phase 1 ADR SS5.14:
                    // the one new render branch this phase requires --
                    // otherwise this specific failure would silently not be
                    // shown to the user.
                    <div className="memory-error" role="alert">
                      The recipient this operation was bound to is no longer a current private Telegram contact.
                    </div>
                  )}
                  {presentation?.failure}
                </div>
              );
            })
          ) : (
            <div className="artifacts-empty">No pending external operations.</div>
          )}
        </div>
      </section>
    </div>
  );
}

