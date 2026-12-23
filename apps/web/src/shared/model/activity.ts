// Shared Workspace Activity timeline source types and badge labels
// (extracted from the shared App for Slice 3; the Device timeline
// presentation built on top of these is private).

export type WorkspaceActivitySourceType =
  | 'chat'
  | 'terminal_execution'
  | 'git_execution'
  | 'artifact'
  | 'memory_document'
  | (string & {});

export type WorkspaceActivityType =
  | 'chat_created'
  | 'terminal_execution_completed'
  | 'git_execution_completed'
  | 'artifact_created'
  | 'memory_document_created'
  | (string & {});

export type WorkspaceActivitySourceErrorCategory =
  | 'storage_unavailable'
  | 'invalid_source_data'
  | 'unexpected_source_error';

export type WorkspaceActivitySourceError = {
  source_type: WorkspaceActivitySourceType;
  category: WorkspaceActivitySourceErrorCategory;
};


export const activitySourceBadgeLabels: Record<string, string> = {
  chat: 'Chat',
  terminal_execution: 'Console',
  git_execution: 'Git',
  artifact: 'Artifact',
  memory_document: 'Memory',
};

export const activitySourceErrorCategoryLabels: Record<string, string> = {
  storage_unavailable: 'storage unavailable', invalid_source_data: 'invalid source data', unexpected_source_error: 'unexpected source error',
};
export function formatActivitySourceError(error: WorkspaceActivitySourceError): string {
  return `${activitySourceBadgeLabels[error.source_type] ?? 'Unknown source'} — ${activitySourceErrorCategoryLabels[error.category] ?? 'source error'}`;
}
