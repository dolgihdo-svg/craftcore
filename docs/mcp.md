# MCP interface and configuration

The adapter is an optional Python package with two entry points:
craftcore-mcp-adapter (stdio) and craftcore-mcp-adapter-remote (Streamable HTTP).
Stdio uses `CRAFTCORE_MCP_PROJECT_ID` and `CRAFTCORE_MCP_WORKSPACE_ID` at
launch. Remote MCP gets its configured pair from Settings → MCP. Neither path
supplies fallback targets for Phase 15 explicit-target or durable-owner operations.
`CRAFTCORE_BACKEND_URL` defaults to loopback port 8000 for standalone use.
The installed unit injects its confirmed selected endpoint (default 18400),
MCP port (default 18401), and selected protected OAuth-state path. The dependency manifest is
apps/mcp-adapter/pyproject.toml; use its own virtual environment.

Public inventory is 32 Tools when platform-global Tools are enabled and 28
when disabled. Tools cover Projects/Workspaces, Chats/Runs, Artifacts,
attachments, memory, terminal and retained local platform operations. Nine
Resources and three Resource Templates expose related read views. The actual
names and JSON schemas are provided by tools/list and resource discovery;
counts alone are not a compatibility certificate. Write/agent-execution calls
retain backend authority and human-approval boundaries.

Remote transport binds only 127.0.0.1 (default port 8001). Configure the public
HTTPS origin, existing Project/Workspace, exactly two static clients (ChatGPT and
Claude), their exact redirect URI allowlists, client secrets, shared authorization
passphrase and legacy bearer in Settings → MCP. Empty installations have no real
origin, ID or secret default. Placeholder `https://mcp.example.com` is not accepted
for operation. Validation is static; DNS/TLS ownership and deployment are separate.

The nonsecret profile, revision, lineage and two OAuth generations are in PostgreSQL.
The four static secrets use the existing encrypted Vault. Settings GET never reveals
their values; empty secret inputs retain the previous values, explicit replacement
rotates them, and fields clear after submission. Clear/delete is not offered.
The general Secrets UI shares the same transaction and stale-write protection.

Save writes the next-start configuration, even if incomplete. Apply requests only
this installation's MCP service restart after a complete snapshot check. Any later
restart can use the latest save without Apply. Apply failure retains saved values;
accepted restart does not prove effective issuer or readiness. Required fields
present does not prove successful Vault decryption. Backend/UI/chat and stdio do
not depend on Remote MCP configuration or successful secret resolution.

Service templates set `CRAFTCORE_MCP_BOOTSTRAP_SOCKET` to an installation-specific
/run pathname and `CRAFTCORE_MCP_OAUTH_STATE_FILE` to protected persistent state.
No OAuth plaintext env file is required or read. Bootstrap is a separate backend
ASGI application on a 0600 Unix socket under a root-owned 0700 directory. Kernel
peer UID/GID, endpoint ownership and path checks precede plaintext transfer. There
is no ordinary TCP reveal API or arbitrary Vault-key selector. The adapter receives
neither database credentials nor the master key. Product Runs retain masked host
/run and /var/run; installed-layout isolation still requires independent verification.

Both clients keep client_secret_post, PKCE S256, exact redirect matching, consent,
refresh rotation and the legacy bearer branch. Grants bind to origin, configured
binding, client slot/ID, durable lineage and generation. Client rotation invalidates
only that slot; origin/binding change invalidates both; unchanged restarts preserve
compatible grants. Passphrase/bearer replacement does not revoke OAuth grants.
A → B → A cannot reuse a generation. Legacy unbound grants are not adopted.

Token state v2 is intentionally unreadable by pre-Settings adapters; rolling back
to those readers is unsupported and fails on the new envelope. Profile/database
restore requires a new lineage and regrant before MCP is enabled. Restoring old
token state alone across an invalidation cannot revive grants. Full installation
rollback outside the required restore procedure cannot be detected automatically.
Temporary token files are created 0600, fsynced and safely replaced atomically.

Incomplete/unavailable bootstrap exits with status 78 after a bounded readiness
wait; templates suppress restart loops for that exit. Real issuer/resource,
ChatGPT/Claude sessions, OS/service behavior and runtime confinement require a
separately authorized disposable installation. Source tests do not establish them.

## Source Tool inventory

The shared registration functions declare the following Tools (runtime schemas
must still be checked on the exact candidate):

- Conversation: send_chat_turn, start_chat, get_chat, list_chats,
  list_chat_messages, list_chat_runs, get_chat_run_status, cancel_chat_run,
  update_chat_model_selection.
- Projects/context: list_projects, get_project, rename_project,
  update_project_lifecycle, create_milestone, update_milestone,
  get_project_context, get_workspace_snapshot, get_orchestrator_recommendation.
- Artifacts/memory: get_artifact, read_artifact, upload_workspace_memory_document.
- Discovery: list_agents, list_execution_roles, get_platform_capabilities,
  get_model_catalog, refresh_model_catalog.
- Local operations: run_git_tool, approve_pending_external_operation.
- Optional platform-global metadata calls: run_docker_tool, run_postgres_tool,
  run_wordpress_tool, run_telegram_bot_tool. Disabling platform-global Tools
  removes these four only; it does not add a new permission model.

The backend and adapter templates provision the installation-prefix token-state
StateDirectory as 0700 before Product Runs can start. Installation confinement
masks that directory in both editions, including the private default without an
install-state file. Do not relocate token state outside the protected layout.

## HTTPS/Remote MCP setup runbook

This is a manual procedure for a separately authorized disposable installation,
not an automatic setup command or evidence that external clients already work.
Core install leaves Remote MCP and public HTTPS disabled. Complete the source
and security review gates before enabling external access. Keep the browser UI,
ordinary backend API, PostgreSQL and bootstrap socket out of this public ingress.

### 1. Arrange the endpoint and TLS ownership

The installation owner must provide a real public DNS hostname, control its
A/AAAA records, and arrange an externally reachable HTTPS listener, normally 443.
Publish only addresses that actually reach this ingress; a broken AAAA record
can break clients even when IPv4 works. Firewall/NAT changes and port ownership
are external prerequisites, not effects of `craftcore install` or Settings Apply.
Use an independent test hostname and credentials for acceptance.

Choose one canonical HTTPS origin, with no path, query or fragment. Settings
accepts a public ASCII hostname or supported public IP and optional port; local,
reserved and example origins are rejected. The MCP resource is that origin plus
`/mcp`; the OAuth issuer is the origin itself. Do not configure the `/mcp` path
as the Settings public URL. Keep the scheme, hostname and non-default port
consistent in Settings, DNS, TLS, proxy and connector configuration.

The owner is responsible for obtaining a trusted certificate covering that
hostname, keeping its private key restricted to the ingress service, renewal,
expiry monitoring and a tested reload after renewal. CraftCore does not issue
certificates, install an ACME client, schedule renewal or prove DNS ownership.
Use the certificate provider's approved procedure; do not copy a production key
into the disposable installation or disable TLS verification to pass a test.

### 2. Prepare a dedicated HTTPS ingress

The installer renders a private `mcp.conf` in its selected configuration root
(default diagnostic endpoint **127.0.0.1:18481**) from the immutable source
template. This optional loopback diagnostic proxy is disabled initially. It provides no certificate or external listener.
Core web nginx has its own managed `/etc/craftcore/nginx.conf` and
`craftcore-web.service`; its default selected loopback endpoint is 18480. Changing managed templates or
that configuration can invalidate lifecycle identity checks. Do not replace
these files or publish the ordinary web/backend server to expose MCP.

Have the owner provision a separately owned nginx HTTPS server on the same
host, after checking existing listeners, units and configuration ownership.
A remote ingress host needs a separately reviewed private upstream transport;
127.0.0.1 there would refer to that other host. Do not widen adapter binding.
No integration with an existing proxy or system nginx unit is automatic.

The following is a **configuration sketch**, to adapt and independently review
in that ingress's `http` context. `HOSTNAME_TO_REPLACE` and certificate paths are
nonoperational placeholders. Do not copy it over installation-managed files.

```nginx
server {
    listen 443 ssl;
    server_name HOSTNAME_TO_REPLACE;
    ssl_certificate /OWNER_MANAGED_TLS/fullchain.pem;
    ssl_certificate_key /OWNER_MANAGED_TLS/privkey.pem;
    access_log off;
    location / {
        proxy_pass http://127.0.0.1:8001;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Authorization $http_authorization;
        proxy_buffering off;
        proxy_read_timeout 10800s;
    }
}
```

Route this entire dedicated hostname to the adapter, preserving paths and query
strings. This includes `/mcp`, discovery under `/.well-known/`, `/authorize`,
`/authorize/consent`, `/token` and `/revoke`. The pinned SDK supplies the OAuth
metadata routes; verify the actual discovery URLs it advertises. A proxy that
only forwards `/mcp` leaves OAuth unusable. Never route to the bootstrap UDS or
the backend TCP port. Preserve `Authorization`, the external Host including any
non-default port, and streaming behavior. No path rewrite, HTML login redirect,
cache or extra proxy challenge should replace the OAuth protocol on these routes.
Existing access policy must be reviewed explicitly; do not disable unrelated
host authentication. Keep request bodies, tokens, codes, cookies and consent
passphrases out of access/debug logs, captures and shared diagnostics.

Before activation, the owner must validate the **actual** ingress configuration
with nginx's `-t` against its own config, check certificate/key permissions and
port collisions, and authorize the appropriate service reload. No universal
nginx reload command is supplied because the ingress unit/config is owner-owned.
Changing installation-managed unit/config identities requires a separately
reviewed lifecycle integration, not an unrecorded edit for this runbook.

### 3. Configure static OAuth clients through Settings

Use the existing protected browser access, initially the SSH tunnel described
in INSTALL.md. In Settings → MCP select an existing Project and Workspace,
enter the canonical origin, and configure both fixed client slots, ChatGPT and
Claude. Client IDs must be different and both records are required. There is no
dynamic registration endpoint or arbitrary third-client registry.

In each client's supported custom OAuth configuration, register this MCP
resource URL and supply the matching static client ID/secret. Obtain the exact
HTTPS callback URI from that client's current connection flow and put it in the
corresponding Settings redirect allowlist. Preserve callback bytes, path and
query exactly; no wildcard or prefix matching. Client UI steps and callback
availability must be checked on the actual test accounts. If a client cannot
supply the required static credentials or callback, stop that client acceptance
and record the limitation. Do not invent a callback or claim an inert placeholder
proves authorization.

Provision four independently generated secrets: the ChatGPT client secret,
Claude client secret, consent authorization passphrase and legacy bearer.
Generate/store them through an owner-approved secret-handling procedure; do not
put them in command arguments, shell history, env files, public source, reports
or Workspaces. The legacy bearer is a separate compatibility branch, not a
substitute for testing standard OAuth. The flow retains `client_secret_post`,
PKCE S256, exact redirects, explicit consent and refresh rotation, with empty
scopes. The consent page uses the shared authorization passphrase, not either
client secret. Enter credentials only through protected Settings/client UI.

Save uses PostgreSQL/Vault and configures the **next process start**, even if it
is incomplete. Empty secret fields keep previous values; there is no reveal or
clear/delete. Review missing-field metadata before Apply. Any later restart
can load the latest Save without Apply. Apply retains saved data on restart
failure; HTTP 202 means the restart request was accepted, not issuer readiness.

### 4. Start the installation-owned Remote MCP service

These commands are for a future authorized installed Public Core host, **not**
for source preparation or a production installation. First inspect the actual
unit, its drop-ins, ownership and effective configuration:

```sh
sudo systemctl cat craftcore-mcp-remote.service
sudo systemctl status craftcore-backend.service craftcore-mcp-remote.service --no-pager
```

The core installer installs the MCP unit but neither enables nor starts it.
Its executable is the MCP-specific venv entry point under
`/opt/craftcore/current/apps/mcp-adapter/.venv/bin/`. Apply calls exactly
`systemctl restart craftcore-mcp-remote.service` for this public layout; it does
**not** enable boot startup or configure nginx. A manual first start after a
complete Save, and boot enablement if the owner wants it, are separate actions:

```sh
sudo systemctl start craftcore-mcp-remote.service
sudo systemctl enable craftcore-mcp-remote.service
sudo systemctl is-active craftcore-mcp-remote.service
sudo systemctl is-enabled craftcore-mcp-remote.service
```

The unit requires/starts the backend and orders after it; `Type=simple` does not
prove backend readiness. The adapter waits boundedly for its protected bootstrap
snapshot, then binds 127.0.0.1:8001. `/run/craftcore-mcp/bootstrap.sock` is a 0600
socket under a root-owned 0700 directory. OAuth state is under
`/var/lib/craftcore/mcp`, provisioned 0700 by StateDirectory. Do not inspect or
print the snapshot, Vault key or token state. Exit 78 means missing/incomplete,
unavailable or rejected bootstrap; `RestartPreventExitStatus=78` prevents an
automatic restart storm. Correct configuration/permissions through the approved
path, then explicitly start again. Do not add env fallback or relax peer checks.

### 5. Test before claiming acceptance

Check DNS and certificate hostname/chain/expiry from outside the host, then
check listeners locally (`ss -ltn`) and the exact service state. No adapter,
backend or database listener should have become externally bound. Fetch OAuth
metadata without credentials; verify the issuer and advertised endpoints use
the canonical HTTPS origin, and protected resource metadata names `/mcp`.
An unauthenticated MCP request must not succeed as an authorized Tool call.

Use a controlled standard OAuth client on the disposable installation: PKCE
S256, the exact redirect, correct client authentication, consent, token issuance,
MCP initialize and read-only discovery. Exercise wrong secret/redirect/client
rejection and refresh rotation without publishing token values. Then separately
verify ChatGPT and Claude connection/consent and read-only discovery with their
real test accounts. Avoid agent execution, mutating Tools, Telegram sends and
paid AI calls. Record source/archive identity, nonsecret configuration, actual
results and effective issuer. A local/loopback proxy PASS does not establish
external HTTPS or either real client PASS. Doctor reports optional HTTPS/MCP
as unverified; core health is not a certificate or OAuth compatibility test.

### Failure diagnostics

| Symptom | Check / next step |
|---|---|
| TLS/DNS failure or inconsistent clients | DNS A/AAAA, NAT/firewall, external listener, certificate chain/name/expiry and renewal reload; do not disable certificate verification |
| nginx 502 or connection refused | MCP active state, executable/venv and loopback 8001; a running backend does not mean the adapter started |
| Exit 78, no listener | Missing Settings fields/secrets, unavailable Vault decryption, backend/UDS readiness, owner/mode/peer checks; inspect bounded sanitized diagnostics privately |
| Apply fails after Save | Saved configuration remains; check exact unit availability and service-manager permissions; do not resubmit secrets blindly |
| Apply accepted, issuer wrong | Check active process start and canonical origin, proxy Host/port/path and latest Save; request acceptance is not readiness |
| OAuth discovery/consent 404 | Forward the dedicated hostname's OAuth routes, not only /mcp; check actual SDK metadata and /authorize/consent |
| Invalid client/redirect | Both static records, client_secret_post, exact current callback, PKCE S256 and correct slot secret; no wildcard workaround |
| Old grant rejected after edit/restore | Client/origin/binding generations or restored lineage require reauthorization; do not restore old token state to bypass invalidation |
| Adapter not running after boot | Apply/start did not enable the unit; inspect is-enabled and owner-approved startup policy |

Inspect `journalctl -u craftcore-mcp-remote.service` only in a private operator
session; redact diagnostics before sharing. Never share `systemctl show`
environment dumps, HTTP traces with credentials, Vault files or oauth-state.json.
Do not change unrelated proxy, systemd, firewall or provider configuration to
force acceptance. External ingress provisioning, certificate automation and real
client UI compatibility remain explicit prerequisites and runtime gates.
