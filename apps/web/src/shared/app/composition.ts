import type { ReactNode } from 'react';
import type { ArtifactReference } from '../model/artifacts';
import type { WorkspaceActivitySourceError } from '../model/activity';
import type { PresentPendingOperation } from '../peo/presentation';

// Static presentation and lifecycle seams (S-7 Slices 2–3).
export type FrontendComposition = {
  presentPendingOperation?: PresentPendingOperation;
  independentConsolePanel?: ReactNode;
  independentConsoleSettings?: { label: string; panel: ReactNode };
  independentConsoleTitle?: string;
  formatCapabilityGroup?: (group: string) => string;
  // Slice 3 (S-7 §5.7.4.3): private managed-machine state/API extraction.
  // The private wrapper owns the state and passes presentation nodes plus
  // typed callbacks; the shared App keeps every existing call site and
  // renders private UI only through these seams. All fields are optional:
  // the public entry omits the whole group.
  managedMachine?: ManagedMachineComposition;
  // Reverse channel for the narrow shared facts the private state domain
  // legitimately needs (the true-current chat and resolved Workspace scopes).
  // Populated by the shared App; never rendered.
  managedMachineHost?: ManagedMachineHost;
  // Private navigation contribution (the Workspace "Devices" action).
  workspaceActions?: WorkspaceActionContribution[];
  onWorkspaceAction?: (action: string) => void;
};

export type WorkspaceActionContribution = {
  label: string;
  action: string;
  title: string;
};

// Reverse channel object. The shared App writes the current scope into
// `chatScope`/`workspaceScope` when raw or resolved selection ids change.
// Shared UI generation stays entirely in App. The private hook reads
// these fields synchronously at call time (event
// handlers / async guards), exactly as the inlined code previously read the
// App's own refs and closures.
export type ManagedMachineHost = {
  // Mirrors the App's selectedChatScopeRef (raw selection ids).
  chatScope: { projectId: string; workspaceId: string; chatId: string };
  // Mirrors the RESOLVED selectedProject/selectedWorkspace ids ('' when none).
  workspaceScope: { projectId: string; workspaceId: string };
};

export type ManagedMachineComposition = {
  consoleMode: 'confined' | 'independent';
  invalidateScopeAuthority: () => void;
  resetRunSelection: () => void;
  onActiveChatChanged: (chatId: string) => void;
  loadDevices: () => void;
  refreshTargets: (scope: { projectId: string; workspaceId: string }) => void;
  commitRunIndicator: (run: unknown, scope: { projectId: string; workspaceId: string; chatId: string }) => void;
  // Only the existing private destination field is returned; shared owns
  // all common fields and the one request. This is not an interceptor.
  resolveRunDestination: (agentId: string) => object;
  openDevicesOverlay: () => void;
  closeDevicesOverlay: () => void;
  closeBuildsOverlay: () => void;
  renderDestinationSelectors: (agentId: string) => ReactNode;
  renderRunPresentation: (agentId: string, chatId: string) => ReactNode;
  renderServerPanel: (scope: { projectId: string; workspaceId: string }) => ReactNode;
  renderBuildConnector: (scope: { projectId: string; workspaceId: string }) => ReactNode;
  renderConsoleModeSelector: (blurConfinedTerminal: () => void) => ReactNode;
  targetServerModal: ReactNode;
  renderDevicesOverlay: (host: {
    projectId: string; workspaceId: string; serverOrigin: string; onOpenChat: (chatId: string) => void;
  }) => ReactNode;
  renderBuildsOverlay: (host: {
    projectId: string; workspaceId: string; onDownloadArtifact: (artifact: ArtifactReference) => void;
  }) => ReactNode;
  formatActivityMetadata: (activityType: string, metadata: Record<string, string | number | null>) => { label: string; value: string }[] | undefined;
  formatActivityBadge: (sourceType: string) => string | undefined;
  formatActivitySourceError: (error: WorkspaceActivitySourceError) => string | undefined;
};
