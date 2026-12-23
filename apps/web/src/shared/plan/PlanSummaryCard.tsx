export type ActionPanelAction = 'approve' | 'cancel' | 'retry' | 'continue' | 'commit';

export type PlanDetails = {
  title: string;
  summary: string;
  riskLevel: string;
  affectedArea: string;
  filesCount?: number;
  verificationSummary: string;
  fullText: string;
};

export type PlanMessage = {
  id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  status?: 'streaming' | 'complete' | 'error' | 'cancelled';
};

function findLineValue(content: string, labels: string[]) {
  const lines = content.split(/\r?\n/);
  for (const label of labels) {
    const matcher = new RegExp(`^\\s*(?:[-*]\\s*)?(?:\\*\\*)?${label}(?:\\*\\*)?\\s*[:：-]\\s*(.+)$`, 'i');
    const match = lines.map((line) => line.match(matcher)).find(Boolean);
    if (match?.[1]) return match[1].trim();
  }

  return undefined;
}

function countChecklistItems(content: string) {
  return content
    .split(/\r?\n/)
    .filter((line) => /^\s*(?:[-*]\s+\[[ xX]\]|[-*]\s+)/.test(line))
    .length;
}

function summarizePlan(content: string) {
  const explicitSummary = findLineValue(content, ['summary', 'short summary', 'кратко', 'резюме']);
  if (explicitSummary) return explicitSummary;

  const paragraph = content
    .split(/\r?\n\s*\r?\n/)
    .map((part) => part.replace(/\s+/g, ' ').trim())
    .find((part) => part && !/^#{1,6}\s/.test(part));

  if (!paragraph) return 'Plan is ready for review.';
  return paragraph.length > 160 ? `${paragraph.slice(0, 157).trim()}...` : paragraph;
}

export function parsePlanDetails(message: PlanMessage): PlanDetails | undefined {
  if (message.role !== 'assistant' || message.status === 'streaming' || message.status === 'error') return undefined;

  const content = message.content.trim();
  if (!content) return undefined;

  const hasPlanHeading = /(^|\n)\s*(#{1,6}\s*)?(plan|план)\b/i.test(content);
  const structuredFieldCount = [
    findLineValue(content, ['summary', 'short summary', 'кратко', 'резюме']),
    findLineValue(content, ['risk level', 'risk', 'уровень риска', 'риск']),
    findLineValue(content, ['affected area', 'area', 'затронутая область', 'область']),
    findLineValue(content, ['files', 'files changed', 'number of files', 'файлы', 'количество файлов']),
    findLineValue(content, ['verification', 'verification checklist', 'проверка', 'чеклист']),
  ].filter(Boolean).length;

  if (!hasPlanHeading && structuredFieldCount < 2) return undefined;

  const riskLevel = findLineValue(content, ['risk level', 'risk', 'уровень риска', 'риск']) ?? 'Not specified';
  const affectedArea =
    findLineValue(content, ['affected area', 'area', 'затронутая область', 'область']) ?? 'Not specified';
  const filesValue = findLineValue(content, ['files', 'files changed', 'number of files', 'файлы', 'количество файлов']);
  const filesCount = filesValue ? Number.parseInt(filesValue, 10) : undefined;
  const checklistItems = countChecklistItems(content);
  const verificationSummary =
    findLineValue(content, ['verification', 'verification checklist', 'проверка', 'чеклист']) ??
    (checklistItems > 0 ? `${checklistItems} checklist items` : 'Not specified');

  return {
    title: 'Plan ready',
    summary: summarizePlan(content),
    riskLevel,
    affectedArea,
    filesCount: Number.isFinite(filesCount) ? filesCount : undefined,
    verificationSummary,
    fullText: content,
  };
}

export function ActionPanel<Message extends PlanMessage>({
  message,
  onAction,
  description = 'Review the current assistant response.',
  disabled = false,
  approveDisabled,
  rejectDisabled,
  approveLabel = 'Approve',
  cancelLabel = 'Cancel',
}: {
  message: Message;
  onAction: (action: ActionPanelAction, message: Message) => void;
  description?: string;
  // Additive, optional -- existing callers (Plan cards, the
  // architecture_notes proposal) omit both and keep their exact prior
  // behavior. Used by ArtifactMilestoneLinkProposalCard to show a pending
  // request's loading state and prevent a duplicate submission while one
  // is already in flight (Agent-Proposed Artifact->Milestone Link
  // Foundation Phase 1 ADR SS9).
  disabled?: boolean;
  // Agent-Proposed Artifact->Milestone Link Multi-Artifact Selection
  // Phase 1 (docs/decisions/agent-proposed-artifact-milestone-link-multi-artifact-selection-phase1-adr.md
  // SS8/SS20): minimal, backward-compatible independent disabling for
  // each button. Each defaults to the shared `disabled` prop when
  // omitted, so every existing caller that passes only `disabled` keeps
  // its exact prior behavior on both buttons, unchanged. No other change
  // to this component's markup, `onAction` contract, or label props.
  approveDisabled?: boolean;
  rejectDisabled?: boolean;
  approveLabel?: string;
  // CraftCore MVP Demo Experience Phase 1: Workspace Update Proposal cards
  // pass "Reject" here so the human-approval step reads correctly in the
  // golden-path demo; every other caller (Plan cards, the generic
  // actionable-message fallback) keeps the original "Cancel" wording
  // unchanged.
  cancelLabel?: string;
}) {
  return (
    <section className="action-panel" aria-label="Response actions">
      <div>
        <strong>Action</strong>
        <span>{description}</span>
      </div>
      <div className="action-buttons">
        <button
          type="button"
          className="primary-action"
          onClick={() => onAction('approve', message)}
          disabled={approveDisabled ?? disabled}
        >
          {approveLabel}
        </button>
        <button
          type="button"
          className="secondary-action"
          onClick={() => onAction('cancel', message)}
          disabled={rejectDisabled ?? disabled}
        >
          {cancelLabel}
        </button>
      </div>
    </section>
  );
}

export function PlanSummaryCard<Message extends PlanMessage>({
  plan,
  message,
  isActionable,
  onAction,
}: {
  plan: PlanDetails;
  message: Message;
  isActionable: boolean;
  onAction: (action: ActionPanelAction, message: Message) => void;
}) {
  return (
    <div className="plan-summary-card">
      <div className="plan-summary-header">
        <strong>{plan.title}</strong>
        <span>{plan.riskLevel}</span>
      </div>
      <p>{plan.summary}</p>
      <dl className="plan-summary-meta">
        <div>
          <dt>Affected area</dt>
          <dd>{plan.affectedArea}</dd>
        </div>
        <div>
          <dt>Files</dt>
          <dd>{plan.filesCount ?? 'N/A'}</dd>
        </div>
        <div>
          <dt>Verification</dt>
          <dd>{plan.verificationSummary}</dd>
        </div>
      </dl>
      {isActionable && <ActionPanel message={message} onAction={onAction} />}
    </div>
  );
}

