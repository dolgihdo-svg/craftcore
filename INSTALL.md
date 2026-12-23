> Полный пакет поддерживает Install, Upgrade и clean-target Restore. Для обслуживания см. [Upgrade и Resume](docs/upgrade-rollback.md). Исторический source bootstrap ниже сохранён отдельно; приёмка конкретного production-релиза остаётся отдельной стадией.

# Core installation and diagnostics — source implementation

Руководство описывает source implementation rebaseline Install, Configure и Doctor.
Эти изменённые source bytes ещё требуют независимого Implementation Review;
исторические Review PASS не распространяются на новую реализацию. Native lifecycle,
cold-start и Browser acceptance выполняются отдельно после разрешения оператора.
Документ не устанавливает release readiness и не разрешает операции на VPS.

## Prepare an independent host

Use an independently authorized Ubuntu 24.04 x86_64 machine with root access, systemd 255.x,
working bubblewrap user/mount/PID namespaces, Python 3.12 with venv/ensurepip,
Node.js 22.x, npm 10.x, git, nginx (including its `www-data` account and MIME file),
iproute2 (`ss`), local Docker Engine and its Compose plugin. The daemon must
be running and `postgres:16` must already be available locally.

Node/Docker package sources remain owner decisions (O-17/O-22). The CLI does
not install OS packages, add repositories, pull images, change firewall rules
or configure DNS. Compose's normalized configuration must pass the existing
A7 validator; an unsupported representation fails closed. Do not bypass it.
For read-only bootstrap binds, Compose may omit the false `create_host_path`
value in normalized JSON (`bind: {}`). This is accepted alongside explicit false;
auto-creation, unknown bind options and different sources remain refused.

The installer checks a 4 GiB free-space safety floor on installation
filesystems; doctor requires 1 GiB free. These are operational checks, not
measured minimum hardware requirements. Final RAM/CPU/disk recommendations
and the provider support matrix require TTI measurements.

## Установка из полного пакета

Получите внешний TAR полного пакета и его SHA-256 через доверенный канал
издателя. Конкретный адрес GitHub Release определяется при публикации;
URL и официальную версию эта инструкция не назначает. Внешний файл `.tar.sha256`
поставляется сборщиком рядом с TAR. Хеш из недоверенного источника не удостоверяет
издателя. Исходный checkout и внутренний `payload.tar` не заменяют полный пакет.

В одной Bash-сессии подготовьте защищённую копию скачанного архива на Linux
filesystem. Введите абсолютный путь и доверенный SHA-256. Команды не устанавливают
продукт до явного запуска Install. При несовпадении хеша сессия останавливается:

```sh
set -euo pipefail
read -r -p 'Абсолютный путь скачанного TAR: ' CC_ARCHIVE
read -r -p 'Доверенный SHA-256 архива: ' CC_SHA256
[[ "$CC_ARCHIVE" = /* && "$CC_SHA256" =~ ^[0-9a-f]{64}$ ]]
CC_STAGE=$(sudo mktemp -d /var/tmp/craftcore.XXXXXXXX)
sudo install -m 600 -- "$CC_ARCHIVE" "$CC_STAGE/download.tar"
printf '%s  %s\n' "$CC_SHA256" "$CC_STAGE/download.tar" | sudo sha256sum --check --strict -
sudo install -d -m 700 -- "$CC_STAGE/package"
sudo tar --extract --file "$CC_STAGE/download.tar" --directory "$CC_STAGE/package" --no-same-owner --same-permissions
sudo "$CC_STAGE/package/craftcore" verify
sudo cat "$CC_STAGE/package/LICENSE"
sudo "$CC_STAGE/package/craftcore" install --instance INSTANCE --trust-local-package --yes --accept-license
sudo craftcore doctor
```

Укажите реальное имя экземпляра и подтвердите лицензию только после её
прочтения и принятия. Для сборки development добавьте `--development-instance INSTANCE`.
INSTALL.md, LICENSE, THIRD_PARTY_NOTICES.md, VERSION и release.json доступны
в верхнем уровне распакованного пакета. Для Upgrade/Restore используйте тот же
защищённый пакет и команды соответствующего руководства.

Launcher требует root UID/GID у пакета, его файлов и всех родителей, без
group/other write (для sticky родителей есть ограниченное исключение).
`sudo` не меняет владельца `$HOME` или Downloads: запуск Install оттуда
не поддерживается. Команды выше создают root-owned каталог непосредственно
в системном `/var/tmp`, копируют архив с режимом 0600 и сверяют именно эту
защищённую копию до распаковки. Не переносите туда пользовательское установленное
дерево и не ослабляйте ownership checks. Сохраните путь CC_STAGE для диагностики;
автоматического удаления пакета или архивов нет.
Подготовленный пакет включает frontend, bridge и Python-зависимости.
Необходимые системные компоненты и локальный образ PostgreSQL остаются
предварительными требованиями. По умолчанию используются стандартные пути и
порты из раздела ниже. Для явной настройки путей и портов используйте
`--config`.

## Установка из исторического архива

A public download URL is not established by this source tree. Use the designated
publisher channel only after it exists. For candidate acceptance, the release
operator supplies an approved archive, SHA256SUMS and its independently recorded
archive identity through the agreed local transfer. A repository checkout is
not that distribution. Do not use the development-only TTI installer.

On Windows, transfer the **archive files**, not an installed application tree.
Run the following in the separately authorized Ubuntu 24.04 x86_64 WSL2 target,
with systemd and the prerequisites above already working. WSL2 is a test host;
these are the same Linux commands used on a supported VPS. Place the downloads
and unpacked bootstrap on its Linux filesystem. The actual installation is
performed by `craftcore install`, including its own PostgreSQL provisioning,
Python/npm dependencies, frontend build, configuration and services.

In one Bash session, enter the exact delivered paths and trusted hash. The hash
must agree with the operator's independent delivery record; a checksum file
from an untrusted publisher is insufficient. No example download URL is implied.

```sh
set -euo pipefail
read -r -p 'Absolute approved release archive path: ' CC_ARCHIVE
read -r -p 'Absolute delivered SHA256SUMS path: ' CC_SUMS
read -r -p 'Independently approved archive SHA-256: ' CC_EXPECTED
export CC_ARCHIVE CC_SUMS CC_EXPECTED
python3 -I -B - <<'PYVERIFY'
import hashlib, os, re
from pathlib import Path
archive = Path(os.environ['CC_ARCHIVE'])
sums = Path(os.environ['CC_SUMS'])
assert all(p.is_absolute() and p.resolve() == p and p.is_file() and not p.is_symlink()
           for p in (archive, sums))
expected = os.environ['CC_EXPECTED']
assert re.fullmatch('[0-9a-f]{64}', expected)
records = {}
for line in sums.read_text(encoding='ascii').splitlines():
    match = re.fullmatch(r'([0-9a-f]{64}) [ *]([A-Za-z0-9][A-Za-z0-9._-]*)', line)
    assert match and match[2] not in records
    records[match[2]] = match[1]
with archive.open('rb') as stream:
    actual = hashlib.file_digest(stream, 'sha256').hexdigest()
assert actual == expected == records[archive.name]
print('Approved archive checksum verified before bootstrap extraction.')
PYVERIFY
CC_BOOTSTRAP=$(mktemp -d "$HOME/craftcore-bootstrap.XXXXXXXX")
export CC_BOOTSTRAP
# Approved releases contain only canonical relative regular-file USTAR members.
# Extract only after the independent identity check, into this NEW empty directory.
tar --extract --file="$CC_ARCHIVE" --directory="$CC_BOOTSTRAP" \
  --no-same-owner --no-same-permissions
/usr/bin/python3 -I -B "$CC_BOOTSTRAP/scripts/craftcore" --help
read -r -p 'New lowercase instance ID (3-32 letters/digits/hyphens): ' CC_INSTANCE
read -r -p 'New absolute initial settings file, outside install destinations: ' CC_CONFIG
export CC_INSTANCE CC_CONFIG
sudo /usr/bin/python3 -I -B "$CC_BOOTSTRAP/scripts/craftcore" install \
  --archive "$CC_ARCHIVE" --sha256sums "$CC_SUMS" --instance "$CC_INSTANCE" \
  --print-settings | sudo /bin/sh -c 'umask 077; set -C; cat > "$1"' sh "$CC_CONFIG"
sudoedit "$CC_CONFIG"
sudo /usr/bin/python3 -I -B "$CC_BOOTSTRAP/scripts/craftcore" install \
  --archive "$CC_ARCHIVE" --sha256sums "$CC_SUMS" --instance "$CC_INSTANCE" \
  --config "$CC_CONFIG" --yes
```

The settings creation refuses an existing file; use the existing intended input
when resuming. Choose an existing trusted parent, for example `/root`, for that
private input. Read LICENSE in the verified bootstrap first. The final command
requires interactive `ACCEPT`; for explicitly authorized non-interactive license
acceptance add `--accept-license`. `--yes` alone does not accept the license.
A nonzero command or interrupted pipeline is a stop condition; do not continue
through subsequent blocks. Preserve the bootstrap, archive, checksum and input
for the exact Resume command.

The installer independently checks the archive checksum before parsing, matching
VERSION/release.json, canonical USTAR/single-member gzip, names/modes and required
inputs. It checks its bootstrap against that exact release before host changes.
It rejects links, traversal, duplicate/hidden/trailing payloads. SHA256SUMS uses
standard `hash  basename` lines. Release metadata has exactly version,
min_upgrade_from, schema_level and rollback_safe. Archive creation is a publisher
step; running the installer does not create a distributable release archive.
Upgrade also requires the separately verified exact-pair bundle.

`--yes` authorizes installation-owned directories, dependency downloads,
independent A7 resources, a new Vault key, owned units, daemon-reload and own
service startup. No existing installation is adopted or upgraded. Single-host
multi-instance hosting is unsupported. OS preparation remains a separate,
explicit administrator action; neither this guide nor the installer chooses
package repositories, pulls PostgreSQL images or reconfigures foreign services.

## Initial settings and coexistence

Before invoking Install, create a root-owned mode-0600 JSON file outside all
installation destinations. No installed launcher, backend, UI or database is
needed. `install --print-settings` prints the non-secret defaults using the same
archive/checksum/instance arguments; it performs no installation effects.
For example, edit this input at `/root/craftcore-initial.json`:

```json
{
  "ports": {"web": 18480, "backend": 18400, "mcp": 18401, "mcp_proxy": 18481, "postgres": 15432},
  "paths": {
    "root": "/opt/craftcore", "config": "/etc/craftcore",
    "state": "/var/lib/craftcore", "backups": "/var/backups/craftcore",
    "launcher": "/usr/local/bin/craftcore"
  }
}
```

These are the only input keys; instance/release identity, secrets, commands and
arbitrary environment overrides are not accepted. Paths must be canonical,
mutually disjoint, and use letters, numbers, slash, dot, dash or underscore;
their parents must already exist with trusted ownership. Application ancestors
must permit nginx worker traversal before the application root is materialized;
the installer never changes permissions of an existing ancestor. Bindings remain
loopback; PostgreSQL's internal port remains 5432. Disabled MCP/proxy endpoints
do not reserve listeners. External domains, reverse proxies and TLS remain the
administrator's responsibility; their presence alone is not a violation.

No default is guaranteed free. Conflicts block their target and dependencies,
while safe independent preparation is retained. If the control/state root is
occupied, change that input before any installation effects. Otherwise the
installer retains prefix progress and per-target directory receipts. Edit the
same input and use the exact Resume command printed by the failed boundary,
including `--state-root <original-control-root>` **before** `install`.
Only unused destinations and inactive endpoints can change. A PG endpoint is
final before first container activation. Materialized paths do not relocate;
unknown command, directory or manager outcomes never become settled by editing
settings. Builds, credentials, owner tokens and Vault keys are retained.

Новые installations записывают schema3 с confirmed settings/config revision.
CLI/backend readers также читают поддержанные исторические schema1/2.
Schema3 не записывается несовместимому old installed backend до Upgrade activation.
Для каждого claimed root fresh Install сохраняет собственные ext4 UUID,
mount-relative location, inode/uid/gid/mode. Separate plain ext4 mounts допустимы;
bind/nested/overlay/network mounts не поддерживаются. Числовой st_dev между
boots не является persistent authority. Owned units,
backend environment and private nginx copies are rendered from verified source;
release templates remain immutable. Configuration publication records durable
old/desired intent. A pending publication accepts only its exact desired input;
a stale loaded manager graph needs proof and a bounded reload before startup.
Custom state roots are created by Install; systemd does not create a second
fixed StateDirectory. The installed launcher passes its own control root.
After installation, editing the draft JSON does not reconfigure anything.
Upgrade retains the confirmed snapshot and selected paths/ports.

Fresh dedicated PostgreSQL uses separate bootstrap administrator and application
credentials. The application owns only its database/schema, with no SUPERUSER,
CREATEDB, CREATEROLE, REPLICATION, BYPASSRLS or role memberships. Bootstrap
credentials stay in protected PostgreSQL configuration and never reach the
backend environment. This is not a legacy privilege migration.

## Официальный Configure после Install

Редактирование initial JSON само по себе не меняет installed configuration.
Для completed healthy rebaseline installation используйте её verified CLI:

```sh
sudo craftcore configure --print
sudo craftcore configure --config /absolute/desired.json
sudo craftcore configure --config /absolute/desired.json --yes --stop-services --writers-stopped
```

`--print` выдаёт confirmed non-secret snapshot с `version: 1`; credentials в него
не входят. Сохраните полный JSON в canonical absolute root-owned0600 file вне
installation destinations. Допустимы только `version`, полные `ports`, неизменные
`paths` и полный `application`:

```json
{
  "chat_execution_timeout_seconds": 10800,
  "telegram_target_chat_id": null,
  "wordpress_base_url": null,
  "wordpress_username": null
}
```

Это содержимое `application`, а не самостоятельный Configure input. Timeout —
integer 60–86400. Telegram destination — null, integer chat-id string либо
`@` и 5–32 ASCII letters/digits/underscore. WordPress URL/username задаются вместе
или оба null: absolute HTTPS без userinfo/query/fragment, printable username до
128 characters. Password хранится в существующем Vault. Null destination
публикует пустое env value и выключает outbound target; agent не выбирает адресата.

APP ports backend/web/MCP/proxy могут изменяться только через этот contract.
Paths и active PostgreSQL port не перемещаются. Inactive optional components
не включаются командой Configure. Initial Install JSON по-прежнему содержит
только ports/paths; application settings меняются после успешного Install.

Без `--yes` выполняется read-only plan. Apply повторяет mutable checks под lock,
записывает exact old/desired intent, останавливает affected ранее active own APPS,
проверяет writers, публикует generated outputs и confirmed snapshot, выполняет
reload и controlled startup, затем проверяет config/health/service settlement.
DB provisioning, dependency installation и secret regeneration не повторяются.
Arbitrary manual edits generated env/units/nginx files остаются unsupported.
Doctor, Backup и Upgrade используют confirmed settings, а не pristine defaults.

Legacy schema1/2 Configure plan/apply отказывает до stop или writes: сначала
поддержанный Upgrade через verified target bootstrap. Не редактируйте receipts
и old immutable release для обхода этого gate. При interruption разрешено
продолжить только доказанную exact file publication тем же desired JSON;
unknown manager/startup outcomes требуют отдельной авторизованной recovery.

## License acceptance

The adopted [CraftCore Community License 1.0](LICENSE) contains the complete
Russian and English texts with equal legal force. Read it in the verified
unpacked release before installing; no network is needed to read it.

The native `craftcore install` command is for fresh Community installations only.
`--yes` authorizes host effects and does not accept the license. With a terminal
on both stdin and stdout, the installer displays the full verified bilingual
LICENSE and requires the exact affirmative response `ACCEPT`. Any other answer,
EOF or interruption refuses before installation changes. Without a terminal,
it fails closed unless `--accept-license` is supplied explicitly, in addition
to `--yes`, for example by adding it to the command above after reading LICENSE.
The invoking user or organization must authorize this acceptance; an AI agent
has no independent legal authority. No acceptance is inferred from automation.

The license version, text SHA-256, mechanism and UTC acceptance timestamp are
saved locally in `license_acceptance` in `/var/lib/craftcore/install-state.json`
(0600); no personal information is collected or transmitted. The record is not
proof of legal authority. Interrupted-install retries require explicit acceptance
again but preserve the first recorded acceptance. Completed reruns still require
explicit invocation acceptance and perform doctor only. Server startup, doctor,
backup, upgrade/rollback, the private deployment path and the internal TTI
harness receive no new acceptance flags or prompts. A changed-license upgrade
needs its own reviewed acceptance integration; it is not authorized here.
No graphical installer exists. Any future GUI installer must expose the full
bilingual text and require an initially unchecked acceptance control.

The installed LICENSE is `/opt/craftcore/releases/<version>/LICENSE`, also
available via `/opt/craftcore/current/LICENSE`. The installer checks its exact
adopted bytes before host changes and installs it using the existing immutable
release inventory. `LICENSING.md`, `THIRD_PARTY_NOTICES.md` and accompanying
third-party licenses remain separate. The public frontend bundles those same
LICENSE bytes locally: **About CraftCore → License** beside **Third-party notices**.
The read-only page displays both full texts and does not require acceptance.
License adoption does not authorize export activation, publication or a release.

## Installed layout and services

- Program: `/opt/craftcore/releases/<version>`, linked by `/opt/craftcore/current`.
- Configuration/Vault key: `/etc/craftcore`, private directory 0700, files 0400.
- Installer state: `/var/lib/craftcore/install-state.json`, 0600, schema3 for new installations; supported schema1/2 remain readable by the verified new executor.
- HOME: `/var/lib/craftcore/home`; provider sessions: `/var/lib/craftcore/agent-state`.
- Registry/uploads: `/var/lib/craftcore/platform`; products: `/var/lib/craftcore/products`.
- MCP state: `/var/lib/craftcore/mcp`; backup directory reserved at `/var/backups/craftcore`.
- Installed MTProto session: `/var/lib/craftcore/telegram-mtproto/telegram_mtproto.session` (0700/0600, root:root); no release-local fallback.

All persistent state directories are owner-only. PostgreSQL credentials and
resource ownership belong to `scripts/postgres/provision.py`; configuration
and volume identity are preserved. Backend DATABASE_URL comes only from those
protected installation credentials. Vault uses a new installation-local
Fernet key through LoadCredential, never a replacement environment key.

Backend and MCP have separate Python environments. Backend requirements, the
MCP package, root npm lock and the separate Codex ACP bridge lock are installed
before services start. Public frontend is built with `build:web:public`.
The bridge automatically fetches Codex 0.144.3 and its Linux x64 binary package;
provider authentication remains manual. No Playwright browsers are installed.

Python version selections live in separate `python/backend.lock` and
`python/mcp.lock`, with `python/build.lock` for fixed build tools. The installer
requires a completed `python/dependency-freeze.json` and matching lock hashes
before creating either environment. Locks name exact official PyPI artifact
URLs and SHA-256 values. pip uses --isolated, --no-index, --no-deps and
--no-cache-dir: no index fallback, dynamic dependency resolution or reuse of a
previously built source wheel. Registry packages use verified wheels except
PyAES 1.6.1, whose original sdist is pinned. Fixed setuptools 84.2.1 and
--no-build-isolation prevent unpinned build-environment dependencies. The local
MCP package is built with the same tools and installed without dependency
resolution. The validated release source inventory covers that local package.

All 56 original artifacts (55 wheels and the PyAES sdist) have verified upstream
hashes and static archive checks. Runtime closure was checked against original
archive metadata, separately for backend and MCP. Artifact readiness is true after checking archive identities, exact locks and
static PyAES/local MCP build inputs. No downloaded package or build backend was
executed during that preparation. Actual builds and complete installation are
reserved for separately authorized Candidate A; readiness does not certify them.
Independent source Review and Candidate A installation evidence remain required.

The public frontend build supplies a linked `third-party/` notice index and
original notice files alongside browser assets. These must be retained with
that delivery, not only with the source archive.

Boot order: Docker → craftcore-postgres.service (A7 readiness) →
craftcore-backend.service → craftcore-web.service. The latter runs its own
nginx configuration, PID and temporary paths; it does not replace nginx.service
or the system's default site. Backend retains the accepted root+bwrap model.
Conflicting CraftCore unit sources, effective overrides and occupied required
endpoints block their dependent effects. Empty/non-effective drop-in directories
are allowed. Foreign resources are never stopped or adopted to clear a conflict.

Default web UI: `http://127.0.0.1:18480`; backend: `127.0.0.1:18400`; PostgreSQL:
`127.0.0.1:<selected-port>`. For a remote Linux host, create an owner-controlled
SSH tunnel, for example `ssh -N -L 18480:127.0.0.1:18480 user@your-host`, then
open `http://localhost:18480`. Do not widen bindings to obtain initial access.

The default launcher is `/usr/local/bin/craftcore`; a selected launcher path
carries its own control root. To verify without assuming defaults, use the same
verified bootstrap and enter the confirmed state path from your JSON:

```sh
read -r -p 'Confirmed absolute state/control root: ' CC_CONTROL_ROOT
export CC_CONTROL_ROOT
sudo /usr/bin/python3 -I -B "$CC_BOOTSTRAP/scripts/craftcore" \
  --state-root "$CC_CONTROL_ROOT" doctor
sudo /usr/bin/python3 -I -B - "$CC_BOOTSTRAP/scripts" "$CC_CONTROL_ROOT" <<'PYHEALTH'
import json, sys, urllib.request
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from craftcore_cli.settings import runtime_layout, url
from craftcore_cli.install import load_state
state = load_state(runtime_layout(Path(sys.argv[2])))
assert state['phase'] == 'installed'
reader = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with reader.open(url(state, 'backend', '/api/health'), timeout=10) as response:
    assert json.load(response)['status'] == 'ok'
with reader.open(url(state, 'web', '/'), timeout=10) as response:
    assert response.status == 200
print('Core backend and web are available at the confirmed loopback endpoints.')
PYHEALTH
```

Exit 0 from Install, an installed state and obligatory Doctor checks establish
core installation completion for that invocation. A refused/incomplete Install
is not a configuration-required success: correct its reported unused path or
inactive endpoint in the same JSON, then run the printed Resume command with
`--state-root` before `install`. Never delete partial state or clear guards.
Provider login and optional MCP/HTTPS/toolchains remain configuration-required
or disabled after a successful core install. Their absence does not establish
a failed installation, and core health does not establish a working provider Run.

Provider authorization is manual. Use the service's HOME and executable PATH,
not an unrelated login user's credentials. Doctor discovers CLI executables
without launching them; it does not log in, call an AI provider or send Telegram
messages. No provider is required just to install and inspect core.

## Interruption and repeat invocation

Repeat the command with the same archive and instance. Supported initial edits
use `--config` and the original `--state-root`; arbitrary identity changes refuse.
The root-owned state records archive/input hashes, source inventory, release
identity, ordered completed steps, the pending step and managed artifact hashes.
A host-global abstract socket serializes install attempts without persistent
lock files. A7 retains its own narrower locks.

Completed steps are not replayed. The pending step may continue only after its
inputs/owned files are validated. Existing secrets are checked and retained;
changed/corrupt files, an unknown pre-existing installation, or a leftover
install-state.next.json stop with manual recovery required. No automatic removal,
credential regeneration or adoption occurs. A completed rerun performs doctor
instead of rebuilding or starting services. If core is stopped, doctor reports
that state; it does not repair it.

Installer commands run in a separate process group. Timeout, interruption or
failure stops the group with TERM followed by bounded KILL escalation; the
installer waits for live group members to disappear before allowing retry.
An unsettled `command_guard` is durable: if termination cannot be verified,
automatic continuation is prohibited, including after CLI death. Inspect the
processes and state privately; do not clear this guard merely to retry.
Deliberately detached sessions and already submitted service-manager jobs are
outside the process-group cancellation boundary.

A settled dependency-stage interruption records the exact partial build tree in
a protected, source-bound receipt. An identical-input retry validates every
recorded output before rerunning dependency installation, including partially
created backend and MCP virtual environments. Unknown, changed, missing, linked
or foreign-owned replacements are not adopted. An older partial installation
without this evidence, an unverified command outcome, or a crash during evidence
publication still requires private manual recovery; no automatic reset occurs.
Generated receipts have a 48 MiB format limit; other managed artifacts retain
their smaller read limit. Successful builds keep their authenticated receipt.

Before daemon-reload the installer checks managed disk configuration. Before
each enable/start it rechecks unit identity, overrides and effective manager
properties using the same read-only validator as doctor. Unknown drop-ins,
security-property drift or incomplete evidence cause refusal before the action.
Empty outgoing `.requires`/`.wants` directories are harmless. Actual entries,
symlinks/masks and applicable prefix dependencies require refusal.
Effective Requires and Wants are matched to a scoped, read-only
`systemd-analyze --no-pager dump <managed-unit>` snapshot. Manager-originated
default/implicit edges are distinguished from file configuration by origin
flags, not a list of allowed service names. Additional mount/slice edges must
be justified by verified directory/Slice settings; mount identities are checked
with `systemd-escape` and read-only manager properties. Both tools come from the
systemd toolset on the supported Ubuntu target. Raw dump contents are never
printed or persisted. Unavailable tools, unfamiliar provenance format or
inconsistent snapshots fail closed. There is no unscoped dump fallback.

Each managed unit's metadata is held on a temporary system-bus connection during
effective-property and dependency inspection, including inactive collectible
units. Only LoadUnit/RefUnit are used; no start/enable job is submitted, and
disconnect releases the references. Typed D-Bus evidence is required for omitted
empty arrays and LoadCredential mappings; `[unprintable]` is not credential
evidence. Repeated ExecStartPre rows retain their original order and all commands
must match the verified template. Duplicate scalar properties remain invalid.

Before daemon-reload, on-disk dependency configuration is always checked;
already-loaded units also require effective-graph validation. A genuinely absent
unit has no loaded graph yet, so its full graph is required before enable/start.

Do not change units concurrently: checks and systemctl actions are not atomic
against another root administrator. No absolute protection from privileged
concurrent changes is claimed.

Install command logs are private under `/etc/craftcore/install-logs` (0600).
Inspect them privately after failure. Never publish backend.env, expanded Compose,
Vault key, credentials or raw dependency logs. Retain partial state for review.
Do not delete directories or reset Docker resources to force a successful retry.

## Read-only diagnostics

Doctor performs no provisioning or repair. It does not enter A7 main/status,
locks, prepare or secure_directory, and never imports the backend application.
It checks metadata/source/current, incomplete Upgrade/Rollback and session-layout
state, protected configuration and permissions,
service fragments/drop-ins, enablement/state, effective backend process environment
and LoadCredential delivery (comparison in memory only), loopback listeners, owned Docker
metadata/effective Compose, a read-only authenticated SQL identity query,
separate venv dependency consistency, frontend/bridge presence, health and space.

MCP build and egg-info entries are accepted only when their exact type,
ownership, mode, size and hash match the protected generated-membership receipt.
Extra, missing, modified or linked build entries fail validation. This same
source validator is used by Upgrade/Rollback; build directories are not ignored.

Diagnostic subprocesses run behind bubblewrap with a read-only host filesystem,
namespace-local temporary space, dropped capabilities and disabled nested user
namespaces. Read-only `systemctl show` property queries and scoped
`systemd-analyze --no-pager dump` queries for managed units retain the host PID
namespace so the system manager can resolve their peer credentials. They retain
the same read-only filesystem, user/IPC/UTS isolation and dropped capabilities.
The same narrow exception covers typed `busctl get-property` queries for fixed
managed service-array properties; other D-Bus methods/objects receive no exception.
Other diagnostic commands keep PID isolation; failed probes never retry outside
bubblewrap. Host networking is retained for loopback SQL/health. No Docker
mutation commands are used. If containment is unavailable, dependent probes fail
rather than falling back to unrestricted child execution. Bootstrap uses `-B`;
Python cache generation is disabled. No persistent doctor log or lock is created.

PASS means that check succeeded; FAIL means an obligatory check failed;
UNVERIFIED means required access/evidence was unavailable; WARNING records a
limitation. FAIL/UNVERIFIED returns nonzero. DISABLED describes optional core
components. Messages never echo full configurations or raw subprocess output.
Installer schema_level is not proof of actual database migration history.

External HTTPS and Remote MCP are not enabled by install. If their service is
enabled later, doctor reports unverified certificate/issuer/OAuth acceptance
explicitly; its core result is not a real-client compatibility certificate.
MCP uses existing Settings/Vault/UDS, never a second OAuth env store.
Follow the [HTTPS/Remote MCP setup runbook](docs/mcp.md#httpsremote-mcp-setup-runbook);
DNS, certificates and external ingress remain owner-provisioned prerequisites.

## Local backup and manual recovery — source implementation

The source now provides `craftcore backup --plan` and
`craftcore backup --stop-services --acknowledge-sensitive --writers-stopped`.
The archive is local, unencrypted, root-only and contains the Vault master key.
Read the [backup and manual recovery guide](docs/backup-restore.md) before using
it. Unknown configuration, writers or unsupported filesystem/database metadata
cause refusal. Backup source Implementation Review has passed; disposable-target
BR-1 through BR-9 recovery acceptance remains pending; no real recovery has been
proven by that historical source task. Текущий clean-target Restore и его Resume
описаны в [руководстве обслуживания](docs/upgrade-rollback.md); автоматическое
перезаписывание живой установки не поддерживается.

## Not implemented or accepted here

Native Upgrade and recorded-previous-release Rollback are source-implemented;
read [their command, evidence and failure contract](docs/upgrade-rollback.md).
Исторический source Review не заменяет приёмку конкретного release-пакета.
Текущий native Restore описан выше. Исторический этап не поставлял
package provisioning, HTTPS/MCP enable command or toolchain installer is supplied. APK/MSI/EXE capabilities remain
unverified/unavailable for this installation. Existing operational installations
must not be used for clean-install or destructive lifecycle tests.

Separately authorized clean Ubuntu verification must cover installation,
interruption/retry, cold service start, permissions/confinement, user/browser
flows and final Candidate A/B acceptance. Synthetic tests are not installation
or release acceptance. Approved export, reproducible candidate packaging, exact-pair evidence, native
lifecycle acceptance and explicit publication approval are separate gates.

For the first Community increment, APK, MSI and EXE toolchain installation is
**Unavailable**. No supported toolchain installation command is supplied.
Existing executors do not establish installability or a verified build.

Doctor verifies selected application listeners using the kernel socket cgroup
reported by `ss -e`, matched to the verified service cgroup. Process IDs hidden
by diagnostic PID isolation are not treated as missing ownership; absent,
ambiguous or foreign socket cgroups still refuse. Probe isolation is retained.

Filesystem admission использует штатный `/usr/bin/findmnt` (util-linux) с JSON
выводом UUID/FSROOT/MAJ:MIN. Отсутствующий инструмент — prerequisite refusal,
не разрешение записать неизвестную filesystem identity.
