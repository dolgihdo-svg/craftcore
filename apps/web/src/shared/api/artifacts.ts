import type { ArtifactMetadata } from '../model/artifacts';

// Telegram Outbound Delivery Phase 1 (docs/decisions/
// telegram-outbound-delivery-phase1-adr.md SS5.11): additive-only overlay
// enhancement -- when a Pending External Operation is bound to an
// artifact_id, the overlay fetches this existing, unmodified endpoint to
// display filename/mime_type/size alongside the id already shown, instead
// of only the raw id.
export async function fetchArtifactMetadataById(params: {
  artifactId: string;
  projectId: string;
  workspaceId: string;
}): Promise<ArtifactMetadata> {
  const query = new URLSearchParams({ project_id: params.projectId, workspace_id: params.workspaceId });
  const response = await fetch(`/api/artifacts/${params.artifactId}?${query.toString()}`);
  if (!response.ok) {
    const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(errorBody?.detail || `Request failed with status ${response.status}`);
  }
  return (await response.json()) as ArtifactMetadata;
}

