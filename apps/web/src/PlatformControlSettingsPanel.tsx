import { useState, useSyncExternalStore } from 'react';

import { START_COMMAND, platformControl, type LifecycleAction } from './platformControl';

// Settings -> Platform Control. Exactly two actions, Stop and Restart of the
// backend through its systemd lifecycle (see platformControl.ts). No Start:
// after Stop the platform is started over SSH.

const CONFIRM_COPY: Record<LifecycleAction, { title: string; confirm: string; body: string[] }> = {
  stop: {
    title: 'Stop the platform',
    confirm: 'Stop platform',
    body: [
      'This stops the CraftCore backend (and the MCP connector that depends on it). Active backend-owned executions, such as running agents and terminal sessions, may be interrupted.',
      'The platform stays stopped until it is started again over SSH (the command is shown after the stop) or the server reboots.',
    ],
  },
  restart: {
    title: 'Restart the platform',
    confirm: 'Restart platform',
    body: [
      'This restarts the CraftCore backend (and the MCP connector that depends on it). Active backend-owned executions, such as running agents and terminal sessions, may be interrupted.',
      'The normal startup recovery runs when the backend comes back. This page waits for it and reports the result.',
    ],
  },
};

export function PlatformControlSettingsPanel() {
  const state = useSyncExternalStore(platformControl.subscribe, platformControl.getState);
  const [pending, setPending] = useState<LifecycleAction | null>(null);
  const canRequest = state.phase === 'idle' || state.phase === 'failed';

  function confirm() {
    const action = pending;
    setPending(null);
    if (action) void platformControl.request(action);
  }

  return (
    <div className="settings-section-panel" data-testid="platform-control-panel">
      <div className="settings-section-panel-header">
        <h3>Platform Control</h3>
        <span>Stop or restart the CraftCore backend using its normal systemd service.</span>
      </div>
      <div className="settings-secrets-body">
        {state.phase === 'idle' && state.notice && (
          <div className="settings-secret-form" role="status" data-testid="platform-control-notice">
            <span>{state.notice}</span>
          </div>
        )}
        {state.phase === 'submitting' && (
          <div className="settings-secret-form" role="status">
            <span>Sending the request…</span>
          </div>
        )}
        {state.phase === 'restarting' && (
          <div className="settings-secret-form" role="status" data-testid="platform-control-restarting">
            <span>
              {state.unconfirmed
                ? 'The request got no answer; it is not known whether it was accepted. Watching whether the backend restarts…'
                : 'Restarting… waiting for the backend to come back.'}
            </span>
          </div>
        )}
        {state.phase === 'stopping' && (
          <div className="settings-secret-form" role="status">
            <span>
              {state.unconfirmed
                ? 'The request got no answer; it is not known whether it was accepted. Watching whether the backend stops…'
                : 'Stopping… waiting for the backend to go down.'}
            </span>
          </div>
        )}
        {state.phase === 'stopped' && (
          <div className="platform-control-recovery" role="status" data-testid="platform-control-stopped">
            <strong>The platform is stopped.</strong>
            <span>
              The backend was stopped on request. This page stays available, but nothing else works until the
              backend is started. On the server run:
            </span>
            <code>{START_COMMAND}</code>
            <span>This page notices when the backend is available again.</span>
          </div>
        )}
        {state.phase === 'failed' && (
          <div className="settings-roles-error" role="alert" data-testid="platform-control-error">
            {state.message}{' '}
            <button type="button" className="secondary-action" onClick={() => platformControl.dismissFailure()}>
              Dismiss
            </button>
          </div>
        )}

        <div className="settings-secret-form">
          <h4>Restart</h4>
          <span className="settings-roles-empty">
            Restarts the backend and the MCP connector. The frontend keeps running.
          </span>
          <div className="platform-control-actions">
            <button
              type="button"
              className="platform-control-button platform-control-button-restart"
              disabled={!canRequest}
              onClick={() => setPending('restart')}
            >
              Restart
            </button>
          </div>
        </div>

        <div className="settings-secret-form">
          <h4>Stop</h4>
          <span className="settings-roles-empty">
            Stops the backend and the MCP connector and keeps them stopped. Start again over SSH.
          </span>
          <div className="platform-control-actions">
            <button
              type="button"
              className="platform-control-button platform-control-button-stop"
              disabled={!canRequest}
              onClick={() => setPending('stop')}
            >
              Stop
            </button>
          </div>
        </div>
      </div>

      {pending && (
        <div className="overlay-backdrop modal-backdrop" role="presentation">
          <section className="confirm-modal" role="dialog" aria-modal="true" aria-labelledby="platform-control-confirm-title">
            <h2 id="platform-control-confirm-title">{CONFIRM_COPY[pending].title}</h2>
            {CONFIRM_COPY[pending].body.map((line) => (
              <p key={line}>{line}</p>
            ))}
            <div className="confirm-actions">
              <button type="button" className="secondary-action" onClick={() => setPending(null)}>
                Cancel
              </button>
              <button type="button" className="danger-action" onClick={confirm}>
                {CONFIRM_COPY[pending].confirm}
              </button>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
