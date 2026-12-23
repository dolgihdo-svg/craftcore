// Artifacts: a separate Supporting Entity from Chat Attachments and
// Workspace Memory (see docs/decisions/artifacts-foundation-adr.md).
// A message only ever holds this minimal, denormalized reference — never
// bytes, never a path — and calls the Artifact API by id for Open/
// Download/Save to Memory.
export type ArtifactReference = {
  id: string;
  filename: string;
  mime_type: string;
  size: number;
};

// Workspace Artifacts Management Foundation Phase 2 (docs/decisions/
// workspace-artifacts-management-foundation-phase2-adr.md): mirrors
// apps/server/app/models.py's ArtifactProducedBy/ArtifactMetadata/
// ArtifactListResponse field-for-field. ArtifactMetadata is a strict
// superset of ArtifactReference (id/filename/mime_type/size), so it can
// be passed directly to the existing openArtifact()/downloadArtifact()
// without an adapter object. stored_filename and every produced_by field
// are part of the contract but are never rendered (SS8/SS15 of the ADR --
// internal provenance, not a display field).
//
// Build Infrastructure ADR SS6.13.1 / Phase 6: `produced_by` is a union
// discriminated by `producer_kind` -- the Chat producer (unchanged shape) or a
// Build producer, whose `chat_id`/`run_id`/`agent_id` are nullable and which
// adds `build_job_id`. Every existing read (`agent_id`, `run_id`) exists on
// BOTH variants and already tolerates null, so Chat Artifacts are unaffected.
export type ChatArtifactProducedBy = {
  producer_kind?: 'chat';
  project_id: string;
  workspace_id: string;
  chat_id: string;
  message_id: string | null;
  run_id: string | null;
  agent_id: string | null;
};

export type BuildArtifactProducedBy = {
  producer_kind: 'build';
  project_id: string;
  workspace_id: string;
  build_job_id: string;
  chat_id: string | null;
  run_id: string | null;
  agent_id: string | null;
};

export type ArtifactProducedBy = ChatArtifactProducedBy | BuildArtifactProducedBy;

export type ArtifactMetadata = {
  id: string;
  filename: string;
  stored_filename: string;
  mime_type: string;
  size: number;
  created_at: string;
  produced_by: ArtifactProducedBy;
};

