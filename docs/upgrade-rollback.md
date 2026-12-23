# Детерминированный Upgrade и Resume

Полный пакет предоставляет launcher `craftcore`, собственный stdlib maintenance executor, payload, manifest, frontend/bridge outputs и hash-locked offline Python inputs. Новый ordinary путь не требует старой CLI, source checkout на target, pair/reviewer reports или ручного attestation JSON.

Поддерживаются современная схема установки 3 и исторический переход подлинной A 0.1.2/schema 2. Требования включают Ubuntu 24.04 x86_64, root, systemd и выделенный PostgreSQL 16. При сохранении application DB автоматически конвертируются installation/filesystem metadata. Неподдержанные source/layout/schema/ownership изменения отказывают до effects.

```sh
sudo ./craftcore upgrade --development-instance INSTANCE --trust-local-package \
  --yes --stop-services --writers-stopped --acknowledge-sensitive
```

Запускайте команду из доверенного скачанного пакета. Для пакета release опустите `--development-instance`. `INSTANCE` — существующая instance identity, которую показывает installation state. Embedded hashes проверяют integrity, но не publisher. `--trust-local-package` подтверждает выбор локального developer Artifact и не делает его официальным релизом. Без `--yes` выполняется read-only preflight. При допустимом legacy device renumbering команда отдельно требует `--acknowledge-current-filesystem`; inode/mount/owner ambiguity подтверждением не обходится.

Перед downtime завершите Runs/PEO/terminals и внешние writers. Updater повторяет изменяемые проверки под lifecycle lock, останавливает только нужные собственные APPS, создаёт один свежий comprehensive verified Backup с secrets, готовит отдельную B, конвертирует metadata, переключает current и выполняет health/Doctor/data checks. PG не останавливается; Vault key, DB ownership, settings и пользовательские данные не регенерируются. Старые release и Backup сохраняются. Exit0 при подтверждённом Upgrade означает завершённую операцию и работающую B.

## Границы совместимости текущего Upgrade

Текущий переход сохраняет схему приложения: `schema_level` должен совпадать,
schema-producing SQL inputs — оставаться неизменными, а фактический structural
catalog PostgreSQL — соответствовать установленному контракту. Автоматические
application DB migrations этим переходом не выполняются, включая additive changes.

Не допускается изменение любого из четырёх frozen Python-входов:
`python/dependency-freeze.json`, `python/backend.lock`, `python/mcp.lock`,
`python/build.lock`. Это побайтовое сравнение входов, а не только равенство
номеров библиотек. Новые frontend/bridge outputs сами по себе не разрешают
обход Python или DB compatibility checks.

Неподдержанный переход отклоняется на preflight до downtime и смены релиза;
последующие mutable/runtime checks также могут остановить операцию. Нельзя
удалять guards, править state/locks или считать отказ разрешением повторить
неизвестные effects. Для будущего релиза, меняющего схему БД или frozen Python
inputs, издатель обязан поставить программно поддержанный переход и его
проверки. Универсальный migration framework не требуется; молчаливый обход
существующих ограничений не поддерживается.

Официальные release Upgrade требуют возрастающего номера версии. Исправление
той же версии предназначено только для разных development packages schema 3.

Пакет содержит готовые frontend и bridge, а также зафиксированные Python-зависимости.
Для активной development-установки допускается исправленный пакет той же версии
с другой подтверждённой идентичностью и без изменений схемы приложения.

В прерванной операции используйте исходный пакет и `upgrade --resume OPERATION_ID`
с теми же подтверждениями. Эта команда поддерживает согласованную контрольную
точку после публикации состояния до первого старта приложений. Для известного
сбоя резервирования команды запуска новый доверенный пакет может продолжить
ту же операцию с параметром `--corrected-executor`, если проверка журнала и
systemd подтверждает отсутствие стартового эффекта. При неизвестном результате
используйте диагностику и предусмотренную процедуру восстановления.

Для восстановления применяйте `craftcore restore --archive /absolute/backup.tar
--sha256 BACKUP_SHA256 --instance INSTANCE --yes --writers-stopped
--acknowledge-sensitive` в отдельной пустой установке из того же пакета
с такими же путями, портами и окружением PostgreSQL. Храните архив и его
идентификатор в доверенном закрытом хранилище.

Если Restore прерван после записи базы и файлов, до запуска служб, укажите
напечатанный идентификатор `--resume OPERATION_ID` вместе с тем же архивом,
контрольной суммой и именем цели. Поддерживаемую контрольную точку подтверждает
исполнитель. Для установленной или более новой доверенной версии исполнителя
можно запустить Restore из полного пакета, добавив `--trust-local-package`
и, для development-пакета, `--development-instance INSTANCE`.

## Исторический pair-based internal workflow

Ниже сохранён прежний source-stage contract для historical records и raw internal CLI. Обязательные review reports/external attestation и final gates из этого раздела не относятся к новому complete-package development Upgrade.

# Native Upgrade and recorded-release Rollback — source implementation

Текущий contract — installation/upgrade rebaseline. Изменённая реализация ещё
ожидает независимого Implementation Review и отдельно разрешённой native/Browser
acceptance. Исторические source PASS и recovery success не доказывают успех
исходной Upgrade invocation. Genuine Upgrade требует exit0/completed без Recovery.
Ни совместимая release pair, ни publisher/runtime evidence этим документом не создаются.

Install A using [the standard verified-archive bootstrap](../INSTALL.md#obtain-verify-and-invoke-the-official-installer).
An approved archive can be ready for Install before an Upgrade bundle exists.
The publisher then obtains independent source/fixture/runtime evidence for the
exact frozen A/B archives and provides all bundle attachments beside SHA256SUMS.
Runtime compatibility fixtures precede native Upgrade and never replace its
orchestration acceptance. Parser-test synthetic reports are not release evidence.
В pair-v2 runtime допускается внутри Python3.12.x / Node22.x / npm10.x /
systemd255.x при actual capability checks. Locked resolved dependencies остаются
exact. PostgreSQL schema сравнивается отдельно от собственной PG16/libc environment.

## Operator commands

Use root on the supported Ubuntu 24.04 x86_64 Public Core installation. Its
launcher carries the selected control root; direct release CLI invocations use
`--state-root <installed-control-root>` before the subcommand. Confirmed initial
ports/paths, credentials, Vault and instance identity survive Upgrade; the draft
settings file is not a startup/Upgrade configuration source. Obtain the
release archive, SHA256SUMS, exact-pair document and all its local reports/fixtures
through the trusted release channel. SHA-256 verifies bytes, not reviewer or
publisher identity. Verify provenance independently; invented reviewer fields
cannot establish independent review or release acceptance.

```sh
sudo /usr/bin/python3 -I -B /absolute/verified-target/scripts/craftcore --state-root /absolute/installed-state upgrade --archive /absolute/release.tar.gz \
  --sha256sums /absolute/SHA256SUMS --compatibility /absolute/pair.json
sudo /usr/bin/python3 -I -B /absolute/verified-target/scripts/craftcore --state-root /absolute/installed-state upgrade --archive /absolute/release.tar.gz \
  --sha256sums /absolute/SHA256SUMS --compatibility /absolute/pair.json \
  --yes --stop-services --acknowledge-sensitive --writers-stopped
```

Без `--yes` Upgrade выполняет read-only preflight. Первая rebaseline pair — forward-only;
reverse к reader без schema3 запрещён, аварийный путь — exact-source clean-target Restore.
Historical Rollback evidence остаётся доступным своему original contract.
 Preflight creates
no operation record, builds nothing and does not stop services. Execution repeats
mutable checks under the existing host-global lifecycle lock. There is no
implicit sudo, arbitrary version selection, force, skip-backup, schema override,
remote release download, restore command or public internal bypass.

Exit 0 means verified completion of the requested scope (including a read-only
plan); 1 means refusal/failure/uncertainty; 2 means arguments error. A failed
Upgrade never becomes successful just because the previous release still exists.

Before confirming, finish Runs, PEO continuations, notifications, terminals and
relevant tool/container work; disconnect clients; stop external editors, cron and writers
for the entire window. Unknown completion blocks the operation. Core backend/web
must already be healthy and active; recovery of a broken source is separate.
Only previously active eligible managed services are restarted. Inactive Remote
MCP remains inactive; the CLI never enables a service. PostgreSQL stays running.

The window includes one complete verified Backup, dependency installation and
frontend build. Allow measured capacity for retained releases, isolated build
HOME, dump, archive and private evidence, including shared filesystems. The
installation free-space floor alone is not a Backup estimate.

The mandatory Backup is **unencrypted** and includes Vault keys, credentials and
sessions. Store it privately (directory 0700, archive 0600); protect transport and
any off-host copy independently. No automatic transfer or retention cleanup runs.

## Filesystem device renumbering and legacy receipts

Linux device numbers are mount-local observations, not persistent filesystem
identifiers. A source whose legacy directory receipts contain only device/inode
pairs still refuses changed devices by default. Never edit its install-state or
remove the device check. A verified target bootstrap can execute forward Upgrade;
all its lifecycle helpers must match the target archive exactly. Reverse remains
subject to the separate exact-reader contract.

For a settled legacy installation on one whole ext4 filesystem, the operator may
explicitly approve a private mode-0600 `craftcore-filesystem-attestation-v1` JSON
file and pass `--filesystem-attestation /absolute/attestation.json` to the verified
bootstrap's `backup --plan` and `upgrade` commands. This is an assertion of the
current installation/filesystem identity, not proof of its missing historical
UUID. Review the actual source installation and mount identity before approval;
a file generated by an agent is not operator approval.

The file has exactly `format`, `state_sha256` (SHA-256 of the original protected
install-state bytes), `archive_sha256`, `inputs_sha256`, `receipts` (the complete
unchanged original directory receipt map) and `observation`. The observation has
`uuid`, `mountpoint` and `directories`; each absolute directory records `device`,
`inode`, `uid`, `gid`, and `mode` as integers. Obtain observations read-only using
`filesystem_identity.observe` from the verified target bootstrap. Do not use
historical example identities or carry an attestation onto another source state.
The complete file contains installation metadata and must remain private.

Admission requires exact source-state bytes, all receipt inodes, protected
canonical paths/ancestors, owner/mode, and an unambiguous whole-filesystem mapping.
Nested/stacked managed mounts, a changed root-relative mapping or missing UUID
are refused. External aliases do not bypass the independent PostgreSQL exposure,
writer, credential, source/configuration, service and Backup checks. Read-only
preflight and Backup never publish changed receipts. Normal Upgrade records its
original source and mandatory Backup, then publishes current receipts and stable
UUID/inode metadata only in its existing target-state switch. An interrupted
switch retains the ordinary uncertain-outcome guard; no automatic retry/rebind.
The target's persisted UUID/inode checks subsequently tolerate device renumbering
without this source attestation. Ownership, path, inode, mode and mount changes
continue to fail. This does not protect against hostile root or cloned duplicate
filesystem UUIDs, and does not authorize adoption of foreign installations.

Backup preflight needs system-manager metadata even inside its read-only
sandbox. Exactly the fixed independent-scope listing and job-list queries use
host PID visibility, as do the existing scoped metadata queries. User/IPC/UTS
namespaces, read-only filesystem, capability drop and disabled nested userns
remain active. This does not permit manager mutations or arbitrary listing
arguments, and a failed query is never retried outside confinement.

Generated build receipts from earlier releases remain protected, hash-pinned
artifacts after Upgrade. The bounded receipt reader applies its 48 MiB limit to
those exact tracked `generated-<64-hex>.json` (or partial-receipt) files in the
protected install-logs directory as well as the active receipt. Untracked files,
other paths, malformed references and other modes retain the ordinary 1 MiB
bound. Ownership, no-link and exact hash validation remain mandatory; a retained
receipt does not grant active generated-file membership or authorize recovery.

## What a verified pair means

Target version must be strictly higher, satisfy `min_upgrade_from`, and have the
same `schema_level`. None of those fields proves compatibility. The first
increment supports no schema changes, including additional tables/columns,
constraints/index changes or automatic migrations. PostgreSQL major changes,
unknown startup reconciliation и неподдержанные file-format/runtime изменения
отклоняются. В v2 допускаются reviewed изменения generated APP units, owned nginx
outputs и approved read-only PG validators: old outputs проверяются source renderer,
new outputs — target renderer, все изменения учитываются exact old/desired intent.
PG Compose, PG unit, init-script bytes/binding, roles, PGDATA и port остаются прежними.
Confirmed Configure settings сохраняются, включая поддержанные APP ports.
Unrelated containers are allowed; observable protected-data writers still block
maintenance. Shared measured capacity is checked before service interruption.

Backend and MCP sources may change when exact-pair evidence covers their value
semantics, startup effects, dependencies and file contracts. All target lifecycle
helpers должны совпадать с executing verified target bootstrap. Новые v2 pairs
поддерживают только forward; historical reverse evidence не даёт downgrade к reader без schema3. There is no generic
compatibility registry or publisher-only compatibility override.

A standalone bounded JSON document sits **outside both archives**, adjacent to
all supporting files. SHA256SUMS must contain every document/report/fixture as
well as the target archive, using `hash  basename` lines. Only canonical absolute
input paths and bounded basenames are accepted. Checksums precede JSON parsing.
The four `release.json` fields do not change.

Новые transitions требуют `craftcore-pair-v2`. Исторический `craftcore-pair-v1`
ниже сохранён только как формат historical evidence; новые варианты runtime,
session и PG environment не приписываются его старым bytes.

`craftcore-pair-v2` сохраняет envelope source/target identities, publisher,
release_notes, evidence и только `directions: ["forward"]`. В prerequisites:

- `structural_catalog`: relations/columns/constraints/indexes/sequences, exact equality;
- `database_environment_contract`: postgres_major16, UTF8, provider `c`, icu_locale null,
  collation_versions `self-consistent`; собственный tuple сохраняется до/после,
  publisher locale/version literal не требуется. Versioned recorded=actual; обе NULL
  допустимы для реально unversioned locale. ICU/custom collations/DDL отказывают;
- `session_contract`: absent_allowed true и supported_session_formats с canonical
  schema_sha256, user_version0, telethon_session_version8 и source/target dependency
  version1.44.0. Одна pair поддерживает отсутствие session и session после Install;
  definitive quick_check/fingerprint/sidecars выполняются после orderly APP stop;
- `runtime`: python `3.12`, node22, npm10, systemd255, postgres_major16; остальные
  file_contract/layout/capacity/dependency fields сохраняют bounded semantics.

Все reports v2 дополнительно покрывают session_absent, session_present,
database_unversioned_libc, database_versioned_libc и unsafe_environment_refusal.
Это независимые actual fixtures, а не invented flags в publisher JSON.

Исторический `craftcore-pair-v1` имел поля:

| Field | Required content |
|---|---|
| `format` | `craftcore-pair-v1` |
| `source`, `target` | Exact `release` metadata, `archive_sha256`, `inputs_sha256` |
| `directions` | `["forward"]` or `["forward", "reverse"]` |
| `publisher` | Nonempty public publisher reference, not a user/operator identity |
| `release_notes` | Bounded public notes, displayed JSON escaped |
| `prerequisites` | Contracts below |
| `evidence` | Named report references, each `{ "file": "basename", "sha256": "digest" }` |

Prerequisites contain `catalog` (complete observed `relations`, `columns`,
`constraints`, `indexes`, `sequences`, and database encoding/collation `database`), `source_dependencies` and
`target_dependencies` (sorted `pip list --format=json` records for `backend` and
`mcp`), `runtime` (`python`, `node`, `npm`, `systemd` observed version strings,
`postgres_major: 16`), `file_contract: "unchanged-public-core-v1"`,
`source_layout` (`legacy` or `persistent-v1`), `target_layout: "persistent-v1"`,
`session_schema_sha256` (the offline SQLite schema/user_version fingerprint, or
null for no session), and measured `capacity_bytes` (`release`, `state`, `backup`,
each at least 1 GiB). One catalog/file contract applies to both directions;
a different schema is unsupported. Fingerprints do not contain session bytes.

Required reports: `source-review`, `forward-fixtures`, `runtime-forward`; reverse
also needs `reverse-fixtures` and `runtime-reverse`. Synthetic evidence never
substitutes for independent disposable runtime PASS. Reports use
`craftcore-pair-report-v1`, matching `kind`, `pair_sha256` (canonical encoded
source/target identity object), `prerequisites_sha256`, nonempty independent
`reviewer`, `independent: true`, closing `verdict: "PASS"`, substantive `review`,
`environment` (`source-only`, `synthetic`, or `disposable-ubuntu-24.04` as
applicable), `reviewed_changes`, `coverage` and nonempty `results`.

The source report lists **every** changed source path, its exact old/new hash
(or null for absence), and a substantive assessment in `reviewed_changes`.
Other reports use an empty list. `coverage` requires true for `database_values`,
`persistent_files`, `startup_reconciliation`, `oauth_lineage_grants`, `vault`,
`mtproto`, `services_configuration`, `dependencies`. Each result records
`command`, `fixture: {file, sha256}`, and matching nonempty `expected`/`actual`.
Fixture bytes must be locally accessible and checksum verified. References and
commands are evidence only: the CLI never executes them on the installation.
No genuine release reports or runtime PASS are generated by the updater.

Read-only observations use trusted lifecycle helpers, never candidate backend
imports or initialization. Full catalog comparison covers relation kinds,
column types/defaults, constraints/indexes and sequences; unsupported executable
schema objects and drift are refused. Catalog equality does not prove value
semantics; independently reviewed source and old/new-data fixture results are
also required. OAuth token-file format and session schema must match; registry,
Workspace mappings, Vault decryptability and all existing Backup writer gates
remain mandatory. Missing, stale, inaccessible, contradictory or unsupported
proof means refusal before candidate code/build or service effects.

## Rebaseline ordering и startup admission

Verified **new target bootstrap** исполняет code-owned readers и Backup helper
через проверенный supported interpreter. Old helper source не патчится и не
является обязательным prerequisite для доставки его исправления.

После read-only checks под lock Upgrade сохраняет original source-state/unit
bytes и durable admission_pending. Полный hash-pinned stdlib guard публикуется
в protected lifecycle/admission вне current, затем только positively owned APP
units получают первый ExecStartPre. Daemon-reload и actual effective graph
проверяются перед admission_ready; лишь после ready начинаются stop и mandatory
Backup. Partial/mixed publication или unknown reload outcome не объявляются ready.
PG и unrelated VPS workloads продолжают работу.

После Backup/build выполняются реальные target readers над explicit composed
state с historical receipts (bounded 48MiB), merged artifacts, confirmed settings,
source/runtime/dependency/FS proofs и target-rendered unit/config outputs.
Live current/state для этой проверки не подменяются. Target graph до publication
проверяется статически; actual loaded graph — после publication/reload. Затем
следуют atomic current switch, совместимый state/schema3 и controlled startup.
Post-switch tuple/health/Doctor/preservation checks остаются отдельными.

Guard не запускает backend/Doctor и не берёт lifecycle lock повторно. Normal
settled boot допускается по source/current/control/config proofs. Pending
Upgrade/Configure/Backup/Restore требует exact startup intent, eligible units,
state/current/payload hashes, того же boot и live controller PID/start ticks.
Reboot, dead/reused PID, неизвестный manager outcome или incomplete publication
закрывают APP start. Уже запущенный процесс не превращает failure в success.
Successful Upgrade сам завершает original operation без Recovery.

## Switching and interruption

Candidate files, venvs, node_modules and frontend output are prepared in a new
release directory. Build subprocesses see a read-only host with only that
release writable, isolated build HOME, and masked config/state/backups and host
HOME/runtime paths. Current release, configuration, Vault, A7 resources,
Workspaces, persistent HOME and OAuth lineage/grants are not replaced.

Runtime artifacts receive a bounded content inventory. A verified previous
release must retain both source and prepared-artifact integrity. No dependency
or frontend rebuild is performed during Rollback.

Private `/var/lib/craftcore/upgrade` holds bounded operation records and preserved
input/runtime evidence. Durable intent precedes commands, symlink publication
and startup. `current` is checked for root ownership, exact target and canonical
managed-release boundary, then atomically replaced with parent-directory fsync.
Install-state is published separately **before** startup. This is not a joint
transaction across symlink, install-state, SQLite and PostgreSQL.

Health waits are bounded; read-only Doctor and post-start catalog/file checks
must pass. Startup intent means persistent mutations may have occurred even if
HTTP health fails. A failed build/Backup before switch retains the old selected
release but does not promise running services. After switch, actual current and
evidence remain; no failure handler blindly restarts or reverses anything.

After interruption, SIGKILL, unknown manager outcome, metadata/current mismatch,
partial relocation or failed health/Doctor: stop admitting clients, preserve all
private evidence and inspect actual current, install-state, processes/cgroups,
manager jobs and DB connections through an authorized recovery procedure. Some
services may already have started: do not infer they are stopped from the error.
Do not clear guards, delete partials or rerun blindly. Doctor diagnoses and never
repairs. An unfinished operation blocks Install/Backup/Upgrade/Rollback. If safe
application return cannot be proven, use the [same-source clean-target manual
recovery route](backup-restore.md); never restore a dump in place automatically.

## Rollback и MTProto

Для новой v2 pair Rollback запрещён; аварийный путь — separately authorized
exact-source clean-target Restore. Следующий абзац описывает только historical
v1 reverse contract и не расширяет разрешённые направления v2.


Rollback selects only the recorded previous **completed** Upgrade release. It
requires retained source/runtime integrity, target `rollback_safe: true`, exact
reverse reports, current catalog/file/session compatibility, known service/config
state, and stopped writers before switching. It preserves current PostgreSQL,
Workspaces, config, Vault, OAuth grants and session bytes. It never restores a
Backup, rolls back external actions or replays Runs/PEOs/notifications.

This implementation deliberately provides no automatic rollback or automatic
resume. Failed/uncertain lifecycle records are refused, including after failed
health; recovery needs separately authorized investigation. A changed dependency,
session format, unknown writer or missing reverse proof also refuses Rollback.

New installed releases use only
`/var/lib/craftcore/telegram-mtproto/telegram_mtproto.session`, root:root with
0700 directory and 0600 files, including supported `-wal`, `-shm`, `-journal`
sidecars. Configured sessions require Telethon 1.44.0 on both sides and its
SQLite version 8; unknown/older session formats are refused, never migrated.
This directory and relocation/operation evidence are protected from
Product Runs and denied public export. Private/direct-launch defaults retain
their existing location. Telethon login, credential resolution and disconnect
behavior are unchanged; external Telegram authorization is not guaranteed.

A verified legacy-to-persistent pair may perform one relocation after verified
Backup and writer shutdown. It validates SQLite without network, repair or
checkpoint; nonempty WAL/journal requiring recovery is refused. It publishes a
new private root without replacement, records intent/completion and retains the
unchanged legacy source as recovery evidence. Existing populated/unknown roots,
multiple possible sources or partial intent refuse migration. A preserved source
that changes afterward is also refused. There is no stale-copy overwrite,
release-local symlink trick or fallback to legacy after completion.

Legacy-to-persistent is one-way: a legacy-only release is never an application
Rollback target. Recover its pre-upgrade Backup on a clean target with that exact
legacy source, then use a separately supported transition. Ordinary two-way
transitions require persistence-aware releases on both sides. Session-prerequisite
independent Review and disposable runtime evidence remain separate release gates.

Backup v1 retains legacy interpretation; new persistent-layout Backup v2 captures
the authoritative root exactly once. Follow the layout-specific manual recovery
steps; direct v1 recovery into a different persistent-layout source is forbidden.

## Explicit post-switch, pre-start recovery

Automatic Resume remains unavailable. A separately authorized operator recovery
may use a reviewed, source-provenanced, hash-verified version-independent
maintenance executor (`maintenance prepare`), preserving the installed release
bytes and its archive identity. No installed source patch, launcher redirection,
rebuild, credential regeneration, database restore or previous-effect replay is
performed. This is a one-attempt settlement of the exact failed operation, not
a general recovery engine.

The admitted case is strictly `failed_uncertain`, `failed_stage: switched`,
`switched: true`, `switch_attempted: true`, `startup_may_have_occurred: false`,
and a null settled command guard. In v1 pre-start mode, an operation/state mismatch,
prior recovery attempt, started/unknown services, pending manager jobs, changed source/runtime,
Backup, compatibility evidence, database values, user files, credentials, Vault,
OAuth lineage or configuration blocks recovery before any service action.

The maintenance bundle also pins the PostgreSQL installation init script and
Compose override used as read-only validation inputs. It does not relocate the
configured init-script bind or modify PostgreSQL resources/credentials.

A root-owned mode-0600 `craftcore-switched-recovery-v1` JSON plan has exactly:
`format`, `operation_id`, `operation_sha256`, `state_sha256`, `tool_sha256`,
`baseline_file`, `baseline_sha256`. Hashes bind the original failed record,
published target state, installed verified maintenance executor and the protected
before-Upgrade baseline. The original source/target, complete Backup, prepared
runtime inventories and exact-pair reports are independently revalidated. The
baseline binds database values and the original PostgreSQL container/storage;
the Backup additionally binds registered Workspaces and persistent file/security
metadata. The plan is an exact scope binding, not evidence of user approval.
Obtain explicit operator authorization before setup/execution.

Run only the verified installed maintenance executor, with the selected control
root if needed. Without `--yes` the recovery command is read-only:

```sh
sudo python3 -I -B /absolute/verified-maintenance/scripts/craftcore \
  maintenance recover-upgrade --plan /absolute/recovery-plan.json \
  --sha256 PLAN_SHA256
sudo python3 -I -B /absolute/verified-maintenance/scripts/craftcore \
  maintenance recover-upgrade --plan /absolute/recovery-plan.json \
  --sha256 PLAN_SHA256 --yes --writers-stopped
```

Execution repeats admission under the lifecycle lock, retains the original failed
record in `scoped-recovery`, and durably records recovery intent before starting
only previously active, ownership-verified services. Existing startup, Doctor,
exact-pair, data/persistence and command-settlement checks precede completion.
The original operation is settled in place with an audit trail with a reference to the
exact recovery plan/tool and immutable failure evidence; records and guards
are not deleted. A failure preserves the new actual state and prohibits automatic
retry. No inverse transition or application file/data replacement is attempted.

A newer maintenance reader can validate retained build receipts while the
installed older CLI still has its original reader defect. Do not claim that the
new reader was patched into the installed release. Use the explicitly verified
maintenance CLI for affected Backup validation until a later accepted release
contains the correction. Ordinary installed Doctor must also pass after recovery.

### Verification-only settlement for already active services

If services became active outside the failed updater, the v1 stopped-service
plan must not be forced or made to pass by stopping services. A separately
reviewed v2 plan (`craftcore-switched-recovery-v2`) adds exactly `mode` set to
`verify-active` and `service_witness` with `boot_id` and `units`. The live unit
snapshot binds the full settled manager state, MainPID, service cgroup, process
start ticks and command-line digest; it is checked repeatedly through settlement.
This mode admits only the original eligible active service set and a matching
historical failure/source/target scope. It never calls start/stop/restart,
`start_verify`, release preparation or data repair.

The original failed record is preserved unchanged. Recovery records the actual
observed startup witness, marks `startup_may_have_occurred` true, and performs
real active-runtime Doctor, credentials/ownership/port/PG checks, normal running
writer/session/Run/PEO gates, frozen source/runtime/Backup/exact-pair checks and
before/after data/file preservation proofs before settling the operation. Any
boot/PID/cgroup/command or data drift refuses settlement. HTTP success alone is
insufficient. The startup cause is not inferred from the historical false flag.
