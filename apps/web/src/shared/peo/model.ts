import type { ToolExecutionResult } from '../model/tools';

// Mirrors apps/server/app/models.py's PendingExternalOperationRecord
// field-for-field (ADR SS5.8).
export type PendingExternalOperationState =
  | 'prepared'
  | 'approved'
  | 'executing'
  | 'executed_ok'
  | 'executed_error'
  | 'executed_timeout'
  | 'rejected';

export type PendingExternalOperationRecord = {
  id: string;
  project_id: string;
  workspace_id: string;
  chat_id: string;
  message_id: string;
  run_id: string;
  agent_id: string;
  tool_id: string;
  action: string;
  params: Record<string, unknown>;
  artifact_id: string | null;
  resolved_destination: string;
  state: PendingExternalOperationState;
  created_at: string;
  decision: 'approved' | 'rejected' | null;
  decided_at: string | null;
  executed_at: string | null;
  result: ToolExecutionResult | null;
  // Telegram MTProto Outbound Delivery Phase 1 ADR SS5.7/SS5.8.1/SS5.14:
  // 'recipient_unavailable' is additive -- the execution-time live
  // membership check (contacts.GetContactsRequest immediately before send)
  // found the bound recipient is no longer a current private Telegram
  // contact.
  failure_reason:
    | 'artifact_unavailable'
    | 'recipient_unavailable'
    | string
    | null;
};

