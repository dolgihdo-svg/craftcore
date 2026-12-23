# Security model and release limitations

The backend is designed to run as root with an external bubblewrap launch
boundary for Product Runs. This is a high-trust installation: users must
control host configuration, release bytes and provider credentials. A missing
or unusable confinement boundary must prevent provider execution.

A Product Run receives its Workspace and assigned provider state as writable
areas. Platform source, configuration, Vault credentials, OAuth state, backup
and installation-state files must be protected. Host control sockets and
system service metadata must be hidden. Provider environments are built from
an allowlist. The retained launch implementation also has a fixed shared-environment bind
when that host directory exists, with a read-only package subtree. Its presence
and writable exposure must be inspected on the test installation.
These properties require real installed-system tests; source
checks and a healthy HTTP endpoint do not prove them.

The backend, database and MCP adapter listen on loopback. Initial web access
uses an SSH tunnel. A public web endpoint requires TLS and Basic Auth as part
of a separately completed access setup. The application has no independent
account system. Product Runs share the host network namespace: loopback
reachability remains a limitation. A controlled test must prove that a Run
cannot discover or perform protected operations without human authorization.
A failed authorization-boundary test blocks release; it is not waived by this
document or by a scanner exception.

PEO decisions belong to the human. Review evidence is not owner acceptance.
Secrets must remain in protected installation storage; never publish runtime
environment files, OAuth token state, provider account files, database dumps,
backup keys or owner Workspaces. Loss of the Vault key prevents recovery of
its encrypted values; backup handling must protect both data and keys.

Static scanners are conservative and incomplete. Exact reviewed exceptions
are evidence about specific file bytes, not proof of confinement or permission
to ignore a genuine secret. No security exception is approved by these docs.

No clean-install, upgrade, browser or complete confinement verification is
claimed for this source candidate. Vulnerability reporting contact, release
integrity evidence and the final security review await publication approval;
do not send credentials or exploitable details to an unapproved destination.
