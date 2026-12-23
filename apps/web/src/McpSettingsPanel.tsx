import { useEffect, useState } from 'react';

const secretLabels = {
  mcp_oauth_chatgpt_client_secret: 'ChatGPT client secret',
  mcp_oauth_claude_client_secret: 'Claude client secret',
  mcp_oauth_authorize_passphrase: 'Authorization passphrase',
  mcp_remote_bearer_token: 'Legacy bearer token',
};
type SecretKey = keyof typeof secretLabels;
type Profile = {
  public_url: string | null; project_id: string | null; workspace_id: string | null;
  chatgpt_client_id: string | null; chatgpt_redirect_uris: string[];
  claude_client_id: string | null; claude_redirect_uris: string[];
};
type Settings = {
  profile: Profile; revision: number; secret_versions: Record<SecretKey, number | null>;
  secrets: Record<SecretKey, { configured: boolean; version: number | null }>;
  complete: boolean; missing: string[];
};
type Project = { id: string; name: string; workspaces: { id: string; name: string }[] };

export function McpSettingsPanel() {
  const [saved, setSaved] = useState<Settings | null>(null);
  const [profile, setProfile] = useState<Profile | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [secrets, setSecrets] = useState<Partial<Record<SecretKey, string>>>({});
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [dirty, setDirty] = useState(false);
  async function reload() {
    setError('');
    try {
      const [mcp, projectResponse] = await Promise.all([fetch('/api/settings/mcp'), fetch('/api/projects')]);
      if (!mcp.ok || !projectResponse.ok) throw Error();
      const settings = await mcp.json() as Settings;
      setSaved(settings); setProfile(settings.profile); setDirty(false); setSecrets({});
      setProjects((await projectResponse.json()).projects);
    } catch { setError('Could not load MCP Settings. Reload and retry.'); }
  }
  useEffect(() => { void reload(); }, []);
  function update<K extends keyof Profile>(key: K, value: Profile[K]) {
    setProfile(current => current ? { ...current, [key]: value } : current); setDirty(true);
  }
  async function save() {
    if (!saved || !profile || busy) return;
    setBusy(true); setError(''); setMessage('');
    const replacements = Object.fromEntries(Object.entries(secrets).filter(([, value]) => value !== '')
      .map(([key, value]) => [key, { replace: value }]));
    // Clear on submission, including failures; never retain an old secret in UI.
    setSecrets({});
    try {
      const response = await fetch('/api/settings/mcp', { method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ profile, expected_revision: saved.revision, expected_versions: saved.secret_versions, secrets: replacements }) });
      if (!response.ok) {
        if (response.status === 409) setError('Configuration changed elsewhere. Reload before saving again.');
        else setError('Save failed. Check the HTTPS origin, binding, independent secrets and exact HTTPS redirect URIs; Vault must be available for secret changes.');
        return;
      }
      const result = await response.json() as Settings;
      setSaved(result); setProfile(result.profile); setDirty(false);
      setMessage('Saved for the next MCP startup. Apply has not been requested.');
    } catch { setError('Save outcome is unknown. Reload Settings before retrying.'); }
    finally { setBusy(false); }
  }
  async function apply() {
    if (!saved || busy || dirty) return;
    setBusy(true); setError(''); setMessage('');
    try {
      const response = await fetch('/api/settings/mcp/apply', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expected_revision: saved.revision }) });
      if (!response.ok) { setError('Apply failed or configuration changed. Saved configuration is retained. Reload and check Vault / MCP service availability.'); return; }
      setMessage('MCP restart request accepted. Effective issuer and runtime readiness have not been verified.');
    } catch { setError('Apply outcome is unknown. Saved configuration is retained.'); }
    finally { setBusy(false); }
  }
  if (!profile || !saved) return <div className="settings-section-panel"><p role="status">{error || 'Loading MCP Settings…'}</p><button onClick={() => void reload()}>Reload</button></div>;
  const selectedProject = projects.find(project => project.id === profile.project_id);
  return <div className="settings-section-panel">
    <div className="settings-section-panel-header"><h3>MCP</h3><p>Configure this instance’s Remote MCP for ChatGPT and Claude.</p></div>
    <p>Save configures the next MCP startup. Any later restart can use the latest save, even without Apply. Apply starts or restarts only this installation’s MCP service.</p>
    <p>Saved revision: {saved.revision}. {saved.complete ? 'Required fields are present; secret decryption and runtime readiness remain unverified.' : `Incomplete: ${saved.missing.join(', ')}`}</p>
    {message && <p role="status">{message}</p>}{error && <p role="alert">{error}</p>}
    <form className="settings-secret-form" onSubmit={event => { event.preventDefault(); void save(); }}>
      <fieldset disabled={busy}>
        <label>Public HTTPS origin<input value={profile.public_url || ''} placeholder="https://mcp.example.com" onChange={e => update('public_url', e.target.value)} /></label>
        <label>Project<select value={profile.project_id || ''} onChange={e => { setProfile({ ...profile, project_id: e.target.value || null, workspace_id: null }); setDirty(true); }}>
          <option value="">Not configured</option>{projects.map(project => <option key={project.id} value={project.id}>{project.name}</option>)}
        </select></label>
        <label>Workspace<select value={profile.workspace_id || ''} onChange={e => update('workspace_id', e.target.value || null)}>
          <option value="">Not configured</option>{selectedProject?.workspaces.map(workspace => <option key={workspace.id} value={workspace.id}>{workspace.name}</option>)}
        </select></label>
        {(['chatgpt', 'claude'] as const).map(slot => <div key={slot}>
          <label>{slot === 'chatgpt' ? 'ChatGPT' : 'Claude'} client ID<input value={profile[`${slot}_client_id`] || ''} onChange={e => update(`${slot}_client_id`, e.target.value)} /></label>
          <label>Exact redirect URIs, one per line<textarea value={profile[`${slot}_redirect_uris`].join('\n')} onChange={e => update(`${slot}_redirect_uris`, e.target.value.split('\n'))} onBlur={() => update(`${slot}_redirect_uris`, profile[`${slot}_redirect_uris`].filter(uri => uri !== ''))} /></label>
        </div>)}
        {(Object.keys(secretLabels) as SecretKey[]).map(key => <label key={key}>{secretLabels[key]} — {saved.secrets[key].configured ? `configured (v${saved.secrets[key].version})` : 'not configured'}
          <input type="password" autoComplete="new-password" value={secrets[key] || ''} placeholder="Leave empty to retain" onChange={e => { setSecrets(current => ({ ...current, [key]: e.target.value })); setDirty(true); }} />
        </label>)}
        <p>Secrets can be added or replaced. Empty fields retain the saved values. Stored values cannot be revealed or cleared here.</p>
        <button type="submit">Save</button>
        <button type="button" disabled={dirty || !saved.complete} onClick={() => void apply()}>Apply</button>
        <button type="button" onClick={() => void reload()}>Reload saved configuration</button>
      </fieldset>
    </form>
  </div>;
}
