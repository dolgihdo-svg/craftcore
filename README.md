# CraftCore Community Edition

CraftCore is a browser-based software development console for an owner who
uses AI command-line providers. Projects contain Workspaces; Chats contain
Runs. The browser and optional MCP adapter share the backend's stored state.

This source candidate is not a verified installable release. Source provides
`craftcore install` and strictly read-only `craftcore doctor`. The install/doctor
milestone has passed independent source Implementation Review; clean-machine
acceptance remains pending. Native local `craftcore backup` is implemented in
source and has passed independent source Review; disposable recovery acceptance
remains pending.
Native [Upgrade and recorded-release Rollback](docs/upgrade-rollback.md),
including persistent installed MTProto sessions, are source-implemented and
have passed independent source Review; exact-pair disposable runtime evidence
remains pending.
See [backup and manual recovery](docs/backup-restore.md), [installation boundaries](INSTALL.md)
and [security](SECURITY.md) before evaluating the sources. No production data,
provider accounts or secrets are required for source inspection.

Core sources implement chat, native provider sessions, a chat console,
Artifacts, attachments, Workspace memory, governed Tool calls and human
approval pauses. Optional integrations need the owner's configuration.
Build formats are **Unavailable in this candidate installation**: installation
recipes and clean-install evidence are absent, even though executors exist.
See [features](docs/features.md), [build workflows](docs/build.md),
[architecture](docs/architecture.md), [Run lifecycle](docs/chat-run-lifecycle.md)
and [MCP](docs/mcp.md).

Source checks: install the exact declared dependencies in a separate authorized
development environment, then run `python3 -B tests/public/check_source.py`,
`npm run test:web` and `npm run build:web:public`. These commands do not prove a
working installation. Release-delivery corrections need focused independent Review.
Python artifact freeze has verified exact archives, hashes and static build
inputs; the installer rejects incomplete or changed inputs before creating
venvs. Actual builds/installation remain Candidate A evidence. See INSTALL.md.
Backend and MCP use separate Python dependency manifests;
the native provider bridge has its own npm lockfile and install location.

The intended first installation target is Ubuntu 24.04 on x86_64. Minimum
resources and supported provider/build combinations need clean-machine evidence.
Toolchains are optional and must not be downloaded merely to inspect the core.

## Install an approved candidate

No operational public download channel is claimed here. For authorized candidate
testing, obtain the exact archive, SHA256SUMS and independently approved hash from
the release operator. Follow the [local archive and bootstrap procedure](INSTALL.md#obtain-verify-and-invoke-the-official-installer).
The same standard Linux installer is used on a supported VPS and on an isolated
Windows/WSL2 test host. OS prerequisites are prepared separately; installed
application files, PostgreSQL resources and services are created by the installer.
Source Review, export PASS, an install-ready archive, Upgrade pair acceptance,
native lifecycle acceptance and public publication approval are distinct states.

## Licensing and copyright

Copyright holder: **Dolgikh Dmitrii / Долгих Дмитрий Олегович**.
CraftCore was developed by Dmitry Dolgikh using artificial intelligence tools.
Claude and Codex were development tools; this statement does not assign legal
authorship or ownership to AI systems or claim third-party copyrights.
The adopted [CraftCore Community License 1.0](LICENSE) is a custom
source-available license, not an OSI-approved open-source license. The single LICENSE contains the complete Russian text
followed by the complete English text; both are equally authoritative, and
neither language automatically prevails.
Права и ограничения поясняются в [LICENSING.md](LICENSING.md).
Состояние завершённых проверок и конкретных оставшихся third-party obligations
приведено в [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md); принятие LICENSE не переоткрывается.

The license permits free personal, educational, research and internal
business use, including production and commercial development, private
modifications and internal customized installations. The complete, authentic and
unchanged contents of official Community Edition versions may be redistributed
free of charge with their accurate original version identifiers, origin
information and all applicable license, copyright, attribution and third-party
notices. Unchanged official program files may be repackaged into another archive
format without depending on compression metadata, filename, storage or
transmission channel or a particular SHA-256 hash. A version identifier alone
does not establish authenticity, and a different archive hash alone does not
establish modification. A third-party repackaged archive must not be presented
as published or endorsed by the Licensor. Modified source or binary code, new or
rebuilt executables, altered installers, substituted components and rebranding
are not unchanged-official redistribution. Distributing a modified, derived or
rebranded Platform version, whether paid or free, requires prior written
authorization. Authors retain rights they independently hold in their own
modifications and Independent Outputs.

Independent applications, websites, bots and other outputs can be sold without
a CraftCore royalty merely for using the tool; this does not grant rights in
protected CraftCore or third-party material incorporated into an output.
Selling or renting original or modified Platform copies, selling or
sublicensing Platform licenses, and public third-party platform hosting whether
paid or free require prior written authorization. Genuine installation,
integration, consulting, training, maintenance and support services remain
permitted for otherwise authorized use, but do not authorize platform resale,
modified distribution or public CraftCore SaaS. Public GitHub repository and
fork permissions granted separately under GitHub's applicable terms are
preserved; a fork alone grants no independent external modified-release, sale
or hosting right. Third-party materials retain their own licenses. Public
licensing contact: **dolgih.d.o@outlook.com**. Prior written authorization must
actually be obtained for restricted activities.

External contributions and Pull Requests are not accepted at this stage.
Private modifications, free redistribution of Official Unmodified Versions and
GitHub activity within separately applicable permissions remain possible under
the license terms; no contribution agreement or ownership transfer is
introduced.

The installed full license is available offline at `/opt/craftcore/current/LICENSE`
(the versioned copy is `/opt/craftcore/releases/<version>/LICENSE`). In the public
web interface, open **About CraftCore → License** next to **Third-party notices**.
The read-only page contains both full language texts and needs no new acceptance.
See [installation license acceptance](INSTALL.md#license-acceptance) for interactive
and explicitly authorized non-interactive installation.

## Community and full/private scope

Community is the limited free base edition. The table describes source scope,
not certification of a clean installation or a provider/toolchain combination.

| Capability | Community source | Full/private distinction |
|---|---|---|
| Projects, Workspaces, Chats/Runs, native console, Artifacts and memory | Included | Part of the retained base |
| Local governance roles, human approval pauses and local Tools | Included within documented policies | No remote-administration entitlement |
| Vault and optional MCP, WordPress, browser media and Telegram integrations | Included; configuration/dependencies required | Presence of an integration is not installation evidence |
| Local backup and manual recovery | Source implementation; source Review passed | Unencrypted root-only archive; disposable BR-1 through BR-9 recovery acceptance required |
| Core install and read-only doctor | Included at source level | Clean-machine acceptance pending; native restore absent; Upgrade/Rollback require separately verified exact-pair evidence |
| APK/MSI executors and provider-driven EXE builds | Source retained; Unavailable in this candidate installation | No supported build-format claim |
| Remote-machine administration and device connectivity | Unavailable; excluded | Outside the Community distribution |
| Separate operator console and operator build orchestration | Unavailable; excluded | Outside the Community distribution |
| Research-specific workflows, datasets, methodologies and calculation outputs | Unavailable; excluded | Outside the Community distribution |

Advanced full/private functionality may be commercially licensed in the future.
No price, release date, commercial availability or private-source access is
promised. The Community License does not grant private-edition rights.
License adoption does not authorize public release or activate export approvals.
