import type { ReactNode } from 'react';
import type { PendingExternalOperationRecord } from './model';

// Presentation only. The generic overlay owns all decisions and busy gating.
export type PendingOperationPresentation = {
  payload?: ReactNode;
  reject?: {
    attributes: { title?: string; 'aria-describedby'?: string };
    hint: ReactNode;
  };
  failure?: ReactNode;
};
export type PresentPendingOperation = (operation: PendingExternalOperationRecord) => PendingOperationPresentation;
