# Local Backup and Manual Restore — source implementation

Штатные `craftcore restore` и ограниченный Restore Resume описаны в
[актуальном руководстве](upgrade-rollback.md). Они восстанавливают только
отдельную пустую установку из того же исходного пакета. Неизвестный результат
операции не разрешает слепой retry; автоматического отката данных и
перезаписывания живой установки нет. Практическая development-приёмка не
заменяет приёмку конкретного production-пакета.

Ниже сохранены подробности Backup и исторического ручного восстановления;
они не отменяют штатный clean-target Restore. Не используйте рабочую установку
для destructive acceptance tests.
[Native application Upgrade/Rollback](upgrade-rollback.md) is a separate source
implementation; it never restores database or file contents.

## Supported boundary

Ubuntu 24.04 x86_64, PostgreSQL 16, the same verified Community release **and
source inventory**, the confirmed initial settings/layout, original absolute Workspace paths,
and a new installation with no existing user data. Cross-version recovery,
Workspace relocation, partial installations and in-place replacement are excluded.
A compatible version number or schema_level alone is insufficient.

The initial implementation refuses unknown configuration, extra backend.env
settings, any private-only or unknown application tables (even empty), other
relevant container writers, unobservable relevant mutable access, custom database ACLs,
extra schemas/routines/extensions, unknown provider/PEO completion, unverified
public terminal cleanup, special files, unsupported mount boundaries,
security capabilities and conflicting numeric owner/ACL principal identities. Do not remove
these protections or delete user state to get a backup. Resolve unsupported cases
through a separately reviewed recovery procedure. There is no force switch.

An operator maintenance window is required: disconnect browser/MCP clients,
finish jobs and consoles, stop external editors, cron and other writers, and keep
all roots unchanged until the command returns. The process checks detect observable
writers; they cannot prevent future writes by another privileged administrator.
No distributed snapshot or protection against hostile root is claimed.

For legacy directory receipts after Linux device renumbering, see the explicit
operator-attestation procedure in [Upgrade](upgrade-rollback.md#filesystem-device-renumbering-and-legacy-receipts).
The verified target bootstrap can perform the following read-only check without
changing source receipts (replace both paths with verified local inputs):

```sh
sudo python3 -I -B /absolute/verified-target/scripts/craftcore backup --plan \
  --filesystem-attestation /absolute/attestation.json
```

A pre-upgrade Backup
retains the original source state. This does not prove that the old source CLI
will accept those original device numbers after clean-target Restore; that needs
its own recovery acceptance and is not established by Upgrade success.

## Community database schema boundary

The fixed supported schema comes from the included `main.startup()` store
initializers. `vault_secret_store.initialize()` also initializes the MCP profile.
All 20 application tables below are mandatory for this release:

```text
chats, messages, chat_runs, adr_review_evidence, chat_run_provider_attempts
model_catalog_entries, model_catalog_refresh_state
git_execution_history, postgres_execution_history, wordpress_execution_history
vault_secrets, mcp_configuration, workspace_prompts, platform_roles
artifact_milestone_links, agent_interaction_session_history
agent_interaction_decision_history, workspace_update_proposal_decisions
pending_external_operations, terminal_execution_history
```

There are no optional public application tables in these initialization paths.
Known private-only tables such as `credentials`, `independent_console_settings`,
`build_jobs`, Targets and Devices tables cause refusal even when empty. Any
unknown additional application table also causes refusal. Do not convert or drop
private/unknown state to pass this gate. No excluded store is added to Community.

SQL backup inspection, archive manifest verification, manual recovery inspection
and OAuth lineage preflight share this schema contract. Table object inventory
and row-count keys must agree exactly; every public table has a row count.
`vault.verified_records` contains exactly `vault_secrets`, whose verification
count must match its row count. Every ciphertext is authenticated/decrypted with
the same master key in memory; no kind filter omits Standard or Custom records.
The excluded private `credentials` table is neither queried nor required.

Legacy archive v1 keeps its original release-local session interpretation.
Historical persistent-layout sources wrote v2 with `session_layout: persistent-v1`
and one `telegram_persistent` root. The new reader accepts both without changing
v1 meaning; old readers need not accept v2. Source/release/layout equality remains
mandatory. Malformed private-shaped manifests are still refused.

The v2 reader requires `telegram_persistent` to be a root:root directory, mode
0700, at `telegram-mtproto` beside the source `install-state.json`. An empty root
is valid for a fresh installation. A populated root contains only regular 0600
root:root `telegram_mtproto.session` and supported `-wal`, `-shm`, `-journal`
sidecars; sidecars without the main file, nested paths, other names/types,
unsupported metadata and manifest/member mismatches are rejected. These v2
constraints do not reinterpret legacy v1 archives.

After relocation, retained legacy session directories remain protected from
Product Runs even when another release becomes active. Trusted install-state
records the retained source release (`mtproto_retained_release`); a fresh install
explicitly records null. Missing or inconsistent retained-location evidence
blocks confinement. The retained root is historical evidence, never a session
fallback or an additional authoritative Backup v2 collection root. Keep the
existing clean-target rule: source install-state and relocation records are
recovery evidence, not replacements for the new target's installation metadata.


## Native backup

Run from the verified installed release as root:

```sh
sudo craftcore backup --plan
sudo craftcore backup --stop-services --acknowledge-sensitive --writers-stopped
```

`--plan` is read-only, creates no files and stops no service. It validates and
shows the exact JSON-escaped root/Workspace path plan without credentials.
Keep that private inventory metadata out of public logs. Execution repeats
identity and quiescence checks under the same `craftcore-install.v1` interlock as
Install. The three execution flags explicitly acknowledge service downtime,
unprotected sensitive contents, and the operator's external-writer maintenance.
No arbitrary output directory, overwrite, upload, provider call or notification
is supported. Exit 0 means the backup completed and previously active application
services were independently checked and restarted; argument errors return 2;
refusal/failure returns 1. An archive may already be complete when restart fails:
inspect the protected completion record, do not blindly retry.

The command validates source/current, install-state, managed inputs, effective
service origins and A7 Compose/ownership. It refuses nonterminal Runs, unfinished
PEOs, pending/initiating notifications, active consoles/children, unknown writers
and relevant container writers. It stops only previously active managed web, Remote MCP and
backend services, and keeps PostgreSQL running. Post-stop process/cgroup and SQL
checks precede `pg_dump -Fc` of the complete application DB. `pg_restore --list`
and full `pg_restore --file=/dev/null` read the dump without executing SQL.
Files, Vault decryptability, row counts, stable inventory and checksums are
checked before atomic no-replace publication.

Completed archives are `/var/backups/craftcore/<UTC>-<ID>.tar`, root-owned 0600;
the directory is 0700. The archive is **not encrypted** and includes the Vault
master key, credentials and sessions. Keep its independently recorded SHA-256
in protected storage. SHA-256 does not authenticate a publisher. Use independently
secured storage/transport if moving it; the command never transfers anything.

Private `<ID>.partial` directories retain incomplete work, command guards and
previous service state. No failure handler restarts applications. SIGKILL,
unknown child completion or a manager-operation failure requires manual process
and service inspection. A leftover `.partial` blocks another backup; never delete
it merely to retry. Successful command evidence and a private duplicate dump are
retained under `<ID>.evidence`; no automatic retention cleanup is implemented.

## Archive versions and inventory

New native Backups use uncompressed streaming PAX format `craftcore-local-backup`,
version 3. The reader also validates historical formats 1 and 2 according to their
original contracts; they are not inputs to the current walkthrough below.
Version 3 preserves regular files, directories, symlink text, internal hardlink
groups, case-distinct Linux names, modes/UID/GID/account identities/mtime, user
xattrs and POSIX ACLs. It refuses unsupported special files, capabilities,
metadata and mount boundaries before interruption. No essential Workspace state
is excluded merely because a directory has a familiar cache/build name.

`files/<label>` contains config, platform, products, home, agent_state,
installation, database and database_toc, plus external workspace and optional
Telegram/Independent Console file roots. Labels do not authorize extraction to
absolute paths. Lifecycle and retained Upgrade records are captured as evidence,
never authority to replay effects on a new target. OAuth grant files are excluded;
MCP profile/client secrets remain in PostgreSQL/Vault and require a new lineage.
PGDATA, cluster globals, reinstallable releases/venvs/builds and source Docker
resources are not restored. All public application tables, row counts and Vault
records remain subject to the schema checks above.

The manifest binds source archive, exact files/modes, selected installation
snapshot, roots, Workspace IDs/paths, DB consistency, member metadata and bytes.
Metadata bounds remain 1,000,000 entries, 48 MiB inventory, 256 directory levels
and 64 MiB manifest. Backups contain sensitive material; preserve root-only
storage and independently secured transfer. A verified archive is not proof
that the complete application can be recovered.

## Manual Restore v3: authorize and open the maintenance shell

Для этой процедуры manifest обязан содержать verified `postgres.environment` и
`postgres.structural_catalog`. Historical archives без этих полей по-прежнему
читаются для evidence, но их нельзя автоматически усвоить по publisher fixture;
для них нужна отдельная exact-source recovery assessment.

Процедура относится к новым format3 Backups с verified DB metadata: как
`persistent-v1`, так и mandatory Backup legacy schema1/2 **до relocation**.
Legacy encoding — отсутствие `session_layout` и либо отсутствие session root,
либо единственный `telegram_0` directory в exact-source release-local
`apps/server/.telegram_mtproto_session`. Это не разрешение неизвестных historical
форматов. Schema1 target допускается только в исходном fixed public Layout с
историческими APP ports; schema2/3 сохраняют selected custom paths/ports и
поддержку отдельных plain ext4 roots.
Используется validated target Layout во всех readers и MCP lineage helpers.
Настройки приложения восстанавливаются из confirmed snapshot, а новые target
instance, PostgreSQL credentials, control receipts и filesystem identities сохраняют
собственную authority. Legacy schema2 target без UUID требует отдельной exact target filesystem
attestation существующего формата; неизвестная identity не усваивается.
Для genuine fresh schema1 target отсутствие `directory_receipts` и
`directory_filesystem_identity` — исходный historical contract, а не необходимость
ручного repair. `PYRESTOREINTENT` автоматически выполняет bounded target-only
подготовку после archive/empty-target preflight: positive verified source/current,
source-derived outputs, effective own units, dedicated PG ownership, fixed Layout,
owner/mode/no-follow и fresh ext4 observations. Пустые managed data roots и
installer npm/pip caches проверяются; чужие/использованные roots не усваиваются.
До effects записывается durable intent, затем сохраняются original target-state
bytes и bound target attestation, повторяются actual observations/authorization,
атомарно записываются target receipts/identity. Только после этого создаются новые
owned upgrade/lifecycle directories с intent и no-adoption mkdir; затем действует
обычный admission/reload/stop/Restore порядок. Persistent Telegram root при этом
не создаётся. Общий legacy `authorize` не принимает missing receipts.

Partially prepared state, interruption или identity drift требуют отдельной
оценки, не автоматического replay. До effective admission старые units ещё могут
стартовать, как допускает ADR §8.1; protected Restore data interval начинается
после admission-ready. Existing корректно prepared targets проходят строгую
проверку сохранённых filesystem identities, а не повторное усвоение.

Schema1 не получает `settings` или schema3: old installed readers продолжают
читать исходный format. Legacy session восстанавливается в исходный release-local
путь, не переносится молча в persistent root. Следующий официальный Upgrade
выполнит существующую relocation после своего нового mandatory Backup.
Любой неизвестный schema/layout/profile отказывает. Для legacy exact-source
архива используйте соответствующий исторический verified Install bootstrap,
а для этой процедуры — проверенные новые Restore helpers из trusted target
bootstrap; наличие нового helper не меняет old immutable source.
Verified maintenance bootstrap предоставляет все новые code-owned readers;
старые immutable source files и backend schema2 не переписываются в schema3. Native acceptance этой реализации ещё не выполнена.
Ни новой Restore CLI, ни автоматической recovery engine нет.
Do not execute these mutation blocks until the exact disposable/clean target and
operation have been authorized. A failure stops the procedure; do not rerun a
mutation block, clear receipts, delete partials or start applications to see
whether they recover themselves.

Install the clean target through [the standard installer](../INSTALL.md#obtain-verify-and-invoke-the-official-installer)
using the **same release archive, source inventory, dependencies and selected
paths/ports** as the backup, with a new instance ID and new PostgreSQL ownership
and credentials. Backup A requires a clean A target, not B. Do not visit the UI,
authorize providers or create target user data. Preserve the initial Install and
Doctor evidence. No manual PostgreSQL provisioning replaces this installation.
Keep the target PG container, volume, bootstrap credentials and application
credentials throughout recovery; source cluster globals/PGDATA are never restored.

Use the verified bootstrap and confirmed control root from INSTALL.md. Open a
root shell under the existing lifecycle lock (the shell owns it until exit):

```sh
sudo /usr/bin/python3 -I -B - "$CC_BOOTSTRAP/scripts" "$CC_CONTROL_ROOT" <<'PYLOCK'
import os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from craftcore_cli.settings import runtime_layout
from craftcore_cli.install import lifecycle_lock
from craftcore_cli.common import ENV
layout = runtime_layout(Path(sys.argv[2]))
with lifecycle_lock(), open('/dev/tty', 'rb') as tty:
    result = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-i'], stdin=tty,
        cwd='/', env=dict(ENV, HISTFILE='/dev/null', CC_CONTROL_ROOT=str(layout.state),
        CC_SCRIPTS=str(Path(sys.argv[1]).resolve()), CC_PY=str(layout.current/'.venv/bin/python')))
    raise SystemExit(result.returncode)
PYLOCK
```

Run every remaining block **inside that shell**, in order, with no concurrent
operators, clients, cron, editors or other writers. Transfer the trusted backup
as a root-owned 0600 regular file in protected 0700 storage. Obtain its expected
hash independently. Set a new absolute private stage path under the confirmed
backup root; its parent must exist and be trusted. Do not use an existing stage.

```sh
set -euo pipefail
umask 077
read -r -p 'Trusted absolute backup archive path: ' CC_BACKUP
read -r -p 'Independently recorded backup SHA-256: ' CC_SHA256
read -r -p 'New absolute private extraction stage: ' CC_STAGE
# Optional label -> new stage paths, only when data roots use other filesystems.
# Each stage must be on the same filesystem as the roots published from it.
read -r -p 'Additional label-to-stage JSON (enter {} for one filesystem): ' CC_ROOT_STAGES
read -r -p 'Existing schema2 filesystem attestation path (empty for stable or raw historical schema1): ' CC_FS_ATTESTATION
export CC_BACKUP CC_SHA256 CC_STAGE CC_ROOT_STAGES CC_FS_ATTESTATION
```

The mapping selects **private staging locations**, never replacement restore
paths. Original absolute Workspace paths and confirmed settings remain fixed.
For example, if `workspace_0` uses another filesystem, assign it a new stage under
an already approved trusted parent on that filesystem. The next block rejects
unknown labels, occupied/overlapping stages and splitting a captured hardlink
group between stages. Each distinct stage receives a complete verified capture;
this permits cross-root hardlinks without separate copying of their members.
Capacity must cover every such extraction. No filesystem or account is created
to work around a mismatch.

## Verify source, clean target, metadata and capacity before stopping

```sh
"$CC_PY" -I -B - <<'PYPREFLIGHT'
import json, os, shutil, sys
from pathlib import Path, PurePosixPath
sys.path.insert(0, os.environ['CC_SCRIPTS'])
from craftcore_cli.settings import runtime_layout
from craftcore_cli.backup import Backup
from craftcore_cli.backup_archive import verify_archive, extract_private
from craftcore_cli.common import trusted_parents
b = Backup(runtime_layout(Path(os.environ['CC_CONTROL_ROOT'])),
           filesystem_attestation=Path(os.environ['CC_FS_ATTESTATION']) if os.environ.get('CC_FS_ATTESTATION') else None)
s, release = b.validate(readonly_restore=True)
from craftcore_cli.backup_database import restore_archive_plan, restore_session_check
m, archived_source, plan = restore_archive_plan(b.layout, Path(os.environ['CC_BACKUP']), os.environ['CC_SHA256'])
from craftcore_cli.backup_database import check_restore_environment
check_restore_environment(b.layout, m['postgres']['environment'])
assert m['format_version'] == 3  # Exact schema/layout/source/profile proved by restore_archive_plan.
assert m['release'] == s['release'] and m['source_files'] == s['files']
assert m['source_inventory_sha256'] == s['inputs_sha256']
assert m['source_archive_sha256'] == s['archive_sha256']
d = b.database(s, release, idle=False)
assert all(item['owner'] == m['postgres']['owner'] for item in m['postgres']['objects'])
assert d['objects'] == [dict(item, owner=d['owner']) for item in m['postgres']['objects']]
assert all(n == 0 for k, n in d['row_counts'].items()
           if k not in ('platform_roles', 'mcp_configuration'))
assert d['row_counts']['mcp_configuration'] == 1
# No custom target roles; this is not authority to overwrite an in-use target.
from craftcore_cli.common import postgres_values
import psycopg
pg, values = postgres_values(b.layout, s['instance'], s['postgres_port'])
with psycopg.connect(pg.client_values(values)['DATABASE_URL']) as connection:
    assert connection.execute('SELECT count(*) FROM platform_roles WHERE NOT is_builtin').fetchone()[0] == 0
labels = set(plan['data_labels'])
assert labels <= m['roots'].keys()
assert set(m['roots']) <= labels | {'config', 'installation', 'database', 'database_toc', 'upgrade_evidence', 'lifecycle'}
expected = dict(platform=b.layout.state/'platform', products=b.layout.state/'products',
    home=b.layout.state/'home', agent_state=b.layout.state/'agent-state',
    **{label:Path(plan['session_target']) for label in plan['session_labels']})
for label, path in expected.items():
    assert Path(m['roots'][label]) == path
for label in labels:
    target = Path(m['roots'][label]); trusted_parents(target)
    assert target.resolve() == target and not target.is_symlink()
    if label.startswith('workspace_') or label == 'independent_console':
        assert not target.exists()  # No populated or pre-existing external destination.
base = Path(os.environ['CC_STAGE'])
assert base.parent == b.layout.backups
custom = json.loads(os.environ['CC_ROOT_STAGES'])
assert isinstance(custom, dict) and custom.keys() <= labels
stages = {label: Path(custom.get(label, str(base))) for label in labels}
unique = set(stages.values()) | {base}
for stage in unique:
    assert stage.is_absolute() and stage.resolve() == stage
    trusted_parents(stage)
    assert not stage.exists() and not stage.is_symlink() and not stage.name.endswith('.partial')
    for other in unique - {stage}:
        assert stage not in other.parents and other not in stage.parents
    for raw in m['roots'].values():
        source = Path(raw)
        assert stage != source and stage not in source.parents and source not in stage.parents
for label, stage in stages.items():
    assert stage.parent.stat().st_dev == Path(m['roots'][label]).parent.stat().st_dev
for name, record in m['files'].items():
    if record['type'] == 'hardlink':
        a, z = PurePosixPath(name).parts[1], PurePosixPath(record['link']).parts[1]
        if a in labels and z in labels:
            assert stages[a] == stages[z]
needs = {}
amount = sum(v['size'] for v in m['files'].values() if v['type'] == 'file') * 2 + 1024**3
for stage in unique:
    device = stage.parent.stat().st_dev
    needs[device] = needs.get(device, 0) + amount
for stage in unique:
    assert shutil.disk_usage(stage.parent).free >= needs[stage.parent.stat().st_dev]
# Existing codec verifies UID/GID account names, ACL principals, bytes, link graph
# and full envelope before creating a NEW stage. It never writes original roots.
for stage in sorted(unique):
    extract_private(Path(os.environ['CC_BACKUP']), stage, os.environ['CC_SHA256'], preserve_metadata=True)
source = json.loads((base/'files/installation').read_bytes())
assert source['phase'] == 'installed'
assert source == archived_source
for label in plan['session_labels']:
    restore_session_check(stages[label], dict(plan, session_labels=[label]))
assert not (b.layout.state/'mcp/oauth-state.json').exists()
print('Exact source, empty target, account/metadata and capacity checks passed; stages retained privately.')
PYPREFLIGHT
```

Any refusal leaves private stages for inspection and does not authorize cleanup
or replay. Stage extraction alone is not recovery. Before the first mutation,
review the target identity and the exact stages/roots privately. PostgreSQL
continues running; only these verified target application services are stopped:

```sh
"$CC_PY" -I -B - <<'PYRESTOREINTENT'
import os, sys
from pathlib import Path
sys.path.insert(0, os.environ['CC_SCRIPTS'])
from craftcore_cli.settings import runtime_layout
from craftcore_cli.common import parse_json
from craftcore_cli.backup_database import begin_restore
source = parse_json((Path(os.environ['CC_STAGE'])/'files/installation').read_bytes())
begin_restore(runtime_layout(Path(os.environ['CC_CONTROL_ROOT'])), source,
              os.environ['CC_SHA256'], authorization='clean-target-manual-recovery',
              filesystem_attestation=Path(os.environ['CC_FS_ATTESTATION']) if os.environ['CC_FS_ATTESTATION'] else None,
              structural_catalog=parse_json((Path(os.environ['CC_STAGE'])/'manifest.json').read_bytes())['postgres']['structural_catalog'],
              manifest=parse_json((Path(os.environ['CC_STAGE'])/'manifest.json').read_bytes()))
PYRESTOREINTENT
systemctl stop craftcore-web.service craftcore-mcp-remote.service
systemctl stop craftcore-backend.service
"$CC_PY" -I -B - <<'PYSTOP'
import os, sys
from pathlib import Path
sys.path.insert(0, os.environ['CC_SCRIPTS'])
from craftcore_cli.settings import runtime_layout
from craftcore_cli.backup import Backup, storage_plan
b = Backup(runtime_layout(Path(os.environ['CC_CONTROL_ROOT'])),
           filesystem_attestation=Path(os.environ['CC_FS_ATTESTATION']) if os.environ.get('CC_FS_ATTESTATION') else None)
s, release = b.validate(readonly_restore=True); b.state = s
states = b.states()
assert all(v['ActiveState'] == 'inactive' for v in states.values())
roots, _ = storage_plan(b.layout, release)
b.processes(roots, states, release); b.database(s, release, idle=True)
print('Own services stopped and observable writers excluded; PostgreSQL retained.')
PYSTOP
```

## Retain target configuration and recover the Vault key

Retain the new target's initial state/config privately before replacing the key.
The source config is evidence. Rendered files and non-identity backend settings
must agree with the new target; never overwrite target PostgreSQL credentials,
Docker ownership or the entire install-state. This block changes only the Vault
key and its managed artifact hash. A failure between publications requires
inspection of the actual key and state; never regenerate a key or retry blindly.

```sh
"$CC_PY" -I -B - <<'PYKEY'
import os, shutil, sys
from pathlib import Path
sys.path.insert(0, os.environ['CC_SCRIPTS'])
from craftcore_cli.settings import runtime_layout
from craftcore_cli.backup import Backup
from craftcore_cli.common import parse_json, postgres_values, read_environment, read_file, digest
from craftcore_cli.install import new_file, save_state, sync_directory
b = Backup(runtime_layout(Path(os.environ['CC_CONTROL_ROOT'])),
           filesystem_attestation=Path(os.environ['CC_FS_ATTESTATION']) if os.environ.get('CC_FS_ATTESTATION') else None)
s, release = b.validate(readonly_restore=True)
p = Path(os.environ['CC_STAGE'])
m = parse_json((p/'manifest.json').read_bytes())
source = parse_json((p/'files/installation').read_bytes())
assert m['source_files'] == s['files']
retained = p/'target-initial'; retained.mkdir(mode=0o700)
shutil.copytree(b.layout.config, retained/'config', symlinks=True)
shutil.copy2(b.layout.state_file, retained/'install-state.json')
key = (p/'files/config/credential_master_key').read_bytes()
assert digest(key) == m['postgres']['vault']['key_sha256']
from craftcore_cli.backup_database import restore_configuration
restore_configuration(b.layout, source, key, authorization='clean-target-manual-recovery')
print('Target-owned config and source Vault key published; source control/PG credentials not adopted.')
PYKEY
```

## Restore only the clean target application database

This is the explicitly destructive **authorized clean-target** boundary. It
rechecks the empty target immediately before restore. Do not run it against an
in-use DB. Only the application owner restores the native dump; no cluster
superuser, cluster globals, source roles or source passwords are imported.
Object comparisons translate only the verified source application owner to the
verified new target application owner; every source object must have that source
owner and the native inspector independently enforces target ownership. Names,
kinds and row counts are unchanged. Literal owner-name equality across new
instance IDs would incorrectly reject this supported clean-target operation.
Keep logs private. Do not repeat a failed or interrupted SQL block automatically.

```sh
CC_PG_IDENT=$("$CC_PY" -I -B - <<'PYDB'
import os, sys
from pathlib import Path
sys.path.insert(0, os.environ['CC_SCRIPTS'])
from craftcore_cli.settings import runtime_layout
from craftcore_cli.backup import Backup, storage_plan
from craftcore_cli.common import postgres_values, parse_json
b = Backup(runtime_layout(Path(os.environ['CC_CONTROL_ROOT'])),
           filesystem_attestation=Path(os.environ['CC_FS_ATTESTATION']) if os.environ.get('CC_FS_ATTESTATION') else None)
s, release = b.validate(readonly_restore=True); b.state = s
states = b.states(); assert all(v['ActiveState'] == 'inactive' for v in states.values())
roots, _ = storage_plan(b.layout, release); b.processes(roots, states, release)
d = b.database(s, release, idle=True)
m = parse_json((Path(os.environ['CC_STAGE'])/'manifest.json').read_bytes())
assert all(item['owner'] == m['postgres']['owner'] for item in m['postgres']['objects'])
assert d['objects'] == [dict(item, owner=d['owner']) for item in m['postgres']['objects']]
assert all(n == 0 for k,n in d['row_counts'].items() if k not in ('platform_roles','mcp_configuration'))
from craftcore_cli.backup_database import prepare_restore_environment
prepare_restore_environment(b.layout, m['postgres']['environment'], authorization='clean-target-manual-recovery')
pg, values = postgres_values(b.layout, s['instance'], s['postgres_port'])
print(values['CRAFTCORE_PG_PROJECT']+'-postgres-1', values['POSTGRES_DB'], values['POSTGRES_USER'])
PYDB
)
read -r CC_CONTAINER CC_DATABASE CC_OWNER <<< "$CC_PG_IDENT"
docker --context default exec -i "$CC_CONTAINER" pg_restore -w \
  -U "$CC_OWNER" -d "$CC_DATABASE" --clean --if-exists \
  --no-owner --no-acl --exit-on-error --single-transaction \
  < "$CC_STAGE/files/database" > "$CC_STAGE/pg-restore.log" 2>&1
docker --context default exec -i "$CC_CONTAINER" psql -X -w \
  -U "$CC_OWNER" -d "$CC_DATABASE" -v ON_ERROR_STOP=1 \
  >> "$CC_STAGE/pg-restore.log" 2>&1 <<'SQL'
BEGIN;
ALTER SCHEMA public OWNER TO pg_database_owner;
GRANT USAGE ON SCHEMA public TO PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO pg_database_owner;
COMMIT;
SQL
```

`--clean --if-exists` replaces only the verified same-source application's initial
objects. PostgreSQL `--no-owner --no-acl` retains target application ownership;
the explicit schema grants restore the standard supported PostgreSQL 16 model.
При отличающейся locale bounded helper предварительно пересоздаёт только
доказанно unused target application DB из template0 с source-compatible PG16
libc environment. Это отдельный destructive effect внутри явно разрешённого
clean-target Restore; он сохраняет target roles/credentials/container/volume.
Он никогда не применяется к in-use DB или при Upgrade. The commands require the
existing target container's local application-owner connection, without putting
credentials on argv. A nonzero command preserves stopped services and private logs.

## Publish persistent roots without losing cross-root hardlinks

Publish only data roots, at their original paths. Source config, install-state,
DB dump/TOC, Upgrade and lifecycle ledgers remain retained evidence in the stages;
they never replace the target's execution authority. Old OAuth grant files are
not copied. All prior checks and maintenance exclusion remain mandatory.

Each root is moved from a verified stage on **the same filesystem**; no `mv`
cross-device fallback or separate `cp` calls can split hardlinks. Additional
stages were fully extracted before interruption. The block checks every
destination before moving anything, retains installer-created data roots and
updates only those target directory receipts whose directories were explicitly
replaced. Source inode receipts are never adopted. If movement or state
publication fails, keep the partial layout and old/new evidence; do not start,
retry or hand-edit receipts to make validation pass.

```sh
"$CC_PY" -I -B - <<'PYFILES'
import json, os, sys
from pathlib import Path, PurePosixPath
sys.path.insert(0, os.environ['CC_SCRIPTS'])
from craftcore_cli.settings import runtime_layout
from craftcore_cli.backup import Backup, storage_plan
from craftcore_cli.common import parse_json, trusted_parents
from craftcore_cli.install import save_state, sync_directory
b = Backup(runtime_layout(Path(os.environ['CC_CONTROL_ROOT'])),
           filesystem_attestation=Path(os.environ['CC_FS_ATTESTATION']) if os.environ.get('CC_FS_ATTESTATION') else None)
s, release = b.validate(readonly_restore=True); b.state = s
states = b.states(); assert all(v['ActiveState'] == 'inactive' for v in states.values())
roots, _ = storage_plan(b.layout, release); b.processes(roots, states, release)
base = Path(os.environ['CC_STAGE']); m = parse_json((base/'manifest.json').read_bytes())
custom = json.loads(os.environ['CC_ROOT_STAGES'])
plan = s['restore_intent']['session_plan']
assert plan is not None
labels = set(plan['data_labels'])
stages = {k: Path(custom.get(k, str(base))) for k in labels}
for stage in set(stages.values()) | {base}:
    assert parse_json((stage/'manifest.json').read_bytes()) == m
for label in labels:
    target = Path(m['roots'][label]); source = stages[label]/'files'/label
    trusted_parents(target)
    assert not target.is_symlink() and source.is_dir() and not source.is_symlink()
    assert source.stat().st_dev == target.parent.stat().st_dev
    if label.startswith('workspace_') or label == 'independent_console' or (plan['session_layout']=='legacy' and label in plan['session_labels']):
        assert not target.exists()
    else:
        assert str(target) in s['directory_receipts']
        st = target.lstat()
        assert st.st_ino == s['directory_receipts'][str(target)][1]
    saved = stages[label]/'target-initial'/label
    assert not saved.exists() and not saved.is_symlink()
for name, record in m['files'].items():
    if record['type'] == 'hardlink':
        a,z = PurePosixPath(name).parts[1],PurePosixPath(record['link']).parts[1]
        if a in labels and z in labels: assert stages[a] == stages[z]
for label in sorted(labels):
    target = Path(m['roots'][label]); stage = stages[label]
    retained = stage/'target-initial'; retained.mkdir(mode=0o700, exist_ok=True)
    if target.exists(): os.rename(target, retained/label)
    assert not target.exists() and not target.is_symlink()
    os.rename(stage/'files'/label, target)
    sync_directory(target.parent); sync_directory(retained)
# Only the exact restored roots receive newly observed target receipts.
from craftcore_cli.backup_database import refresh_restore_receipts
refresh_restore_receipts(b.layout, authorization='clean-target-manual-recovery')
print('Persistent roots published; new target receipts recorded, historical ledgers retained privately.')
PYFILES
```

## Verify every restored member, Vault and database before startup

Symlink text is compared without following its target. Hardlinks use the captured
primary's bytes and the same inode/device, including primaries in retained
capture evidence. Modes, UID/GID, mtime and all supported xattrs/ACLs are compared;
account-name/ID equality was already enforced by extraction. Unexpected members
or metadata are failures, not omissions from the acceptance report.

```sh
"$CC_PY" -I -B - <<'PYCOMPARE'
import json, os, stat, sys
from pathlib import Path, PurePosixPath
sys.path.insert(0, os.environ['CC_SCRIPTS'])
from craftcore_cli.settings import runtime_layout
from craftcore_cli.backup import Backup, storage_plan
from craftcore_cli.backup_archive import entries, checksum, metadata_xattrs, verify_archive
from craftcore_cli.common import parse_json
b = Backup(runtime_layout(Path(os.environ['CC_CONTROL_ROOT'])),
           filesystem_attestation=Path(os.environ['CC_FS_ATTESTATION']) if os.environ.get('CC_FS_ATTESTATION') else None)
s, release = b.validate(readonly_restore=True); b.state = s
states = b.states(); assert all(v['ActiveState'] == 'inactive' for v in states.values())
roots, _ = storage_plan(b.layout, release); b.processes(roots, states, release)
m = verify_archive(Path(os.environ['CC_BACKUP']), os.environ['CC_SHA256'])
d = b.database(s, release, idle=True)
assert all(item['owner'] == m['postgres']['owner'] for item in m['postgres']['objects'])
assert d['objects'] == [dict(item, owner=d['owner']) for item in m['postgres']['objects']]
for key in ('row_counts','vault','mcp_lineage','environment'): assert d[key] == m['postgres'][key]
assert all(v == 0 for v in d['lifecycle'].values())
base = Path(os.environ['CC_STAGE']); custom = json.loads(os.environ['CC_ROOT_STAGES'])
plan = s['restore_intent']['session_plan']
assert plan is not None
labels = set(plan['data_labels'])
for label in labels:
    target = Path(m['roots'][label]); seen = set()
    for path, relative, st in entries(target):
        name = 'files/'+label+('/'+relative if relative else '')
        seen.add(name); record = m['files'][name]
        assert stat.S_IMODE(st.st_mode) == record['mode']
        assert (st.st_uid,st.st_gid,st.st_mtime_ns) == (record['uid'],record['gid'],record['mtime_ns'])
        assert metadata_xattrs(path) == record['xattrs']
        kind = record['type']
        if kind == 'directory': assert stat.S_ISDIR(st.st_mode)
        elif kind == 'symlink':
            assert stat.S_ISLNK(st.st_mode) and os.readlink(path) == record['link']
        else:
            assert stat.S_ISREG(st.st_mode)
            primary = record
            if kind == 'hardlink':
                primary = m['files'][record['link']]
                parts = PurePosixPath(record['link']).parts; other = parts[1]
                linked = Path(m['roots'][other]).joinpath(*parts[2:]) if other in labels else Path(custom.get(label,str(base)))/record['link']
                other_st = linked.lstat()
                assert not linked.is_symlink() and (st.st_dev,st.st_ino) == (other_st.st_dev,other_st.st_ino)
            assert st.st_size == primary['size'] and checksum(path) == primary['sha256']
    assert seen == {k for k in m['files'] if k == 'files/'+label or k.startswith('files/'+label+'/')}
assert not (b.layout.state/'mcp/oauth-state.json').exists()
print('All restored members, metadata, hardlink membership, DB counts and all-record Vault checks match.')
PYCOMPARE
```

## Renew MCP lineage, start own services and run Doctor

Only after all comparisons passed, renew the one restored MCP lineage through
the existing guarded transaction. Old grants and in-memory consents are not
adopted. This does not replay Runs, PEO decisions or notifications. Unknown
commit outcome is a stop condition, never permission to repeat the transaction.

```sh
"$CC_PY" -I -B - <<'PYLINEAGE'
import os, sys
from pathlib import Path
sys.path.insert(0, os.environ['CC_SCRIPTS'])
from craftcore_cli.settings import runtime_layout
from craftcore_cli.backup import Backup
from craftcore_cli.backup_database import renew_lineage
from craftcore_cli.common import parse_json, postgres_values
import psycopg
b = Backup(runtime_layout(Path(os.environ['CC_CONTROL_ROOT'])),
           filesystem_attestation=Path(os.environ['CC_FS_ATTESTATION']) if os.environ.get('CC_FS_ATTESTATION') else None)
s, release = b.validate(readonly_restore=True)
m = parse_json((Path(os.environ['CC_STAGE'])/'manifest.json').read_bytes())
assert m['source_inventory_sha256'] == s['inputs_sha256']
pg, values = postgres_values(b.layout, s['instance'], s['postgres_port'])
os.environ.update(POSTGRES_DB=values['POSTGRES_DB'], POSTGRES_USER=values['POSTGRES_USER'])
with psycopg.connect(pg.client_values(values)['DATABASE_URL'], connect_timeout=5,
        options='-c statement_timeout=60000 -c lock_timeout=3000') as connection:
    connection.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
    renewed = renew_lineage(connection, m['postgres']['mcp_lineage'], authorization='clean-target-manual-recovery', layout=b.layout)
    assert renewed != m['postgres']['mcp_lineage']
d = b.database(s, release, idle=True)
assert d['mcp_lineage'] == renewed
assert all(item['owner'] == m['postgres']['owner'] for item in m['postgres']['objects'])
assert d['objects'] == [dict(item, owner=d['owner']) for item in m['postgres']['objects']]
for key in ('row_counts','vault'): assert d[key] == m['postgres'][key]
from craftcore_cli.backup_database import start_restored
start_restored(b.layout, authorization='clean-target-manual-recovery')
print('New lineage committed and controlled startup settled; external reauthorization remains separate.')
PYLINEAGE
/usr/bin/python3 -I -B "$CC_SCRIPTS/craftcore" --state-root "$CC_CONTROL_ROOT" doctor
"$CC_PY" -I -B - <<'PYREADY'
import json, os, sys, urllib.request
from pathlib import Path
sys.path.insert(0, os.environ['CC_SCRIPTS'])
from craftcore_cli.settings import runtime_layout, url
from craftcore_cli.install import load_state
s = load_state(runtime_layout(Path(os.environ['CC_CONTROL_ROOT'])))
reader = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with reader.open(url(s,'backend','/api/health'),timeout=10) as response:
    assert json.load(response)['status'] == 'ok'
with reader.open(url(s,'web','/'),timeout=10) as response: assert response.status == 200
print('Restored core health and web checked at selected endpoints.')
PYREADY
systemctl show craftcore-mcp-remote.service --property=ActiveState --property=MainPID
```

Leave Remote MCP disabled until separate old-grant rejection and new client
reauthorization checks pass. Provider authorizations may expire; do not promise
that external providers accept restored sessions. Administrators retain control
of external domains, reverse proxies and TLS. A failed required Doctor/health
check or unexpected application effects means stop own application services and
inspect privately; never repeatedly start them or change history for a PASS.

Retain source archive/hash, target initial state, stage mappings, new receipt/key
bindings, full member comparisons, native DB restore log, all-record Vault check,
new lineage and Doctor/startup evidence. Confirm registered Workspace IDs and
original paths, Git state, uploads, Artifacts and Memory in separately authorized
functional acceptance. Source tests and extraction do not prove clean-target
recoverability. Native BR-1 through BR-9, reboot and later Browser Verification
remain unexecuted until explicitly authorized; no recovery PASS is claimed here.
