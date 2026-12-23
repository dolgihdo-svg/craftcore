# Capability matrix

“Implemented” below describes source behavior, not a passed installation gate.
Optional features remain unavailable until their owner-supplied prerequisites
exist. No live provider or clean-machine compatibility is certified here.

| Capability | Source state | Installation requirement / verification |
|---|---|---|
| Projects, Workspaces, Chats and Runs | Implemented | Explicit database configuration and backend |
| Native sessions and Chat console | Implemented | Compatible provider CLI and confinement |
| Artifacts, attachments and Workspace memory | Implemented | Owner Workspace and persistent storage |
| Tool declarations and PEO continuation | Implemented | Human decision at protected boundaries |
| Nine local workflow roles | Implemented | Public governance contract approval |
| Vault | Implemented | Protected key via systemd credentials |
| Git Tool | Implemented | Scoped local repository operations |
| Docker Tool | Implemented, read-only | Installation Compose context; ps/images only |
| PostgreSQL Tool | Implemented, read-only | Fixed own-database metadata queries |
| WordPress | Optional | Explicit HTTPS origin, username and Vault secret |
| Browser media | Optional | Configured origin, browser/media dependencies |
| Telegram integrations | Optional | Owner configuration and approval rules |
| MCP | Implemented | Fixed Workspace binding; optional remote OAuth setup |
| APK | Executor implemented; Unavailable | Toolchain recipe/install and clean-machine evidence missing |
| MSI | Executor implemented; Unavailable | Toolchain recipe/install and clean-machine evidence missing |
| EXE | Provider-driven build; Unavailable | Go preparation/visibility and evidence missing |
| HTTP Tool | Not implemented | No supported executable action |
| Image generation Tool | Not implemented | No supported executable action |
| Core installation CLI and read-only doctor | Implemented at source level; source Implementation Review passed | Runtime/clean-install acceptance pending; not production-accepted |
| Native Backup | Implemented at source level; source Review passed | Disposable BR-1 through BR-9 recovery acceptance pending |
| Native Upgrade | Implemented at source level; source Review passed | Exact-pair compatibility and disposable runtime acceptance pending |
| Limited application Rollback | Implemented at source level; source Review passed | Recorded previous release only; exact-pair reverse evidence required |
| Native Restore command | Not implemented | No craftcore restore command |
| Manual Restore | Documented | Clean-target recovery acceptance pending |

Private-edition remote-machine administration, separate operator console,
operator build orchestration and research-specific workflows are not published
in this source candidate. They are not labelled prototypes and no future
publication is promised. No replacement remote-administration role is added.

A build format is Supported (verified) only after preparation, minimal build
and artifact validation succeed on the clean test installation. Device-side
installation may be promised only after its own verification. Having executors
in source does not make any format Supported (verified).

For the first Community increment, APK, MSI and EXE toolchain installation is
**Unavailable**. No supported toolchain installation command is supplied.
Existing executors do not establish installability or a verified build.
