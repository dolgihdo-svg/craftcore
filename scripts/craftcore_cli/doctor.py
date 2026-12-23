"""Strictly non-repairing installation diagnostics. No application imports."""
from __future__ import annotations
from .common import release_path
from .settings import url
import os
from pathlib import Path
import shutil
import shlex
import re

from .common import (ENV, LAYOUT, Probe, Refusal, db_probe, digest, health, postgres_values,
                     prerequisites, read_environment, read_file, secure, vault_key, service_properties, postgres_module)
from .release import metadata


class Findings:
    def __init__(self):
        self.rows = []

    def add(self, name, status, detail):
        self.rows.append(dict(check=name, status=status, detail=detail))

    def check(self, name, action):
        try:
            action()
            self.add(name, 'PASS', 'Verified without repair.')
            return True
        except PermissionError:
            self.add(name, 'UNVERIFIED', 'Insufficient permissions; rerun doctor with authorized read access.')
        except postgres_module().Refusal as error:
            self.add(name, 'FAIL', 'PostgreSQL: ' + postgres_module().safe_reason(error))
        except Refusal as error:
            self.add(name, 'FAIL', str(error))
        except Exception:
            # Neither subprocess text, raw parser errors nor config values escape.
            self.add(name, 'FAIL', 'Check failed; inspect this component privately. No repair performed.')
        return False

    def finish(self):
        for row in self.rows:
            print('{status}: {check}: {detail}'.format(**row))
        return int(any(row['status'] in {'FAIL', 'UNVERIFIED'} for row in self.rows))


def release_check(layout, state):
    release = release_path(layout, state)
    secure(layout.root, directory=True, mode=0o755)
    secure(release, directory=True, mode=0o755)
    from .upgrade import verify_link
    verify_link(layout, release)
    if not layout.current.is_symlink() or layout.current.readlink() != release:
        raise Refusal('Current release link differs.')
    actual = metadata(read_file(release / 'VERSION', protected=True),
                      read_file(release / 'release.json', protected=True))
    if actual != state['release']:
        raise Refusal('Installed release metadata differs.')
    from .upgrade import source_files
    source_files(release, state, layout)
    return release


def unit_directives(data):
    """Only our hash-verified templates; no generic systemd parser/rewriter."""
    directives = {}
    for line in data.decode().splitlines():
        if line and not line.startswith(('#', '[')) and '=' in line:
            key, value = line.split('=', 1)
            directives.setdefault(key, []).append(value)
    return directives


def unit_search_roots(layout):
    return (layout.units, *(Path(p) for p in (
        '/etc/systemd/system.control', '/run/systemd/system.control',
        '/run/systemd/transient', '/run/systemd/generator.early',
        '/run/systemd/system', '/run/systemd/system.attached',
        '/etc/systemd/system.attached', '/run/systemd/generator',
        '/usr/local/lib/systemd/system', '/usr/lib/systemd/system',
        '/lib/systemd/system', '/run/systemd/generator.late')))


def no_unit_overrides(layout, name):
    # Include unloaded on-disk overrides: DropInPaths alone is a loaded snapshot.
    prefixes = ['service.d', name + '.d']
    stem = name.removesuffix('.service')
    for i, char in enumerate(stem):
        if char == '-':
            prefixes.append(stem[:i + 1] + '.service.d')
    seen = set()
    for root in unit_search_roots(layout):
        canonical = root.resolve()
        if canonical in seen:
            continue
        seen.add(canonical)
        for prefix in prefixes:
            path = root / prefix
            if path.exists() or path.is_symlink():
                # systemd reads only *.conf entries. An empty directory is not
                # an override; still reject unsafe directory identities.
                secure(path, directory=True)
                if any(entry.name.endswith('.conf') for entry in path.iterdir()):
                    raise Refusal('Unexpected systemd drop-in configuration; no service mutation authorized.')
        for base in (prefix[:-2] for prefix in prefixes):
            for suffix in ('.requires', '.wants'):
                path = root / (base + suffix)
                # Empty directories add no dependency. Never follow an alias
                # or accept an actual dependency entry.
                if path.exists() or path.is_symlink():
                    try:
                        secure(path, directory=True)
                    except (Refusal, OSError):
                        raise Refusal('Unsafe systemd dependency directory; no service mutation authorized.') from None
                    if any(path.iterdir()):
                        raise Refusal('Unexpected systemd dependency directory; no service mutation authorized.')
        path = root / name
        if canonical != layout.units.resolve() and (path.exists() or path.is_symlink()):
            raise Refusal('Conflicting systemd unit source; no service mutation authorized.')


def check_exec_property(value, expected):
    # systemctl's fixed show representation; unfamiliar/ambiguous forms refuse.
    records = list(re.finditer(r'\{ path=([^;{}]+) ; argv\[\]=(.*?) ; ignore_errors=(no|yes) ; [^{}]*\}', value))
    if ' '.join(m[0] for m in records) != value.strip() or len(records) != len(expected):
        raise Refusal('Unverifiable effective systemd command; no service mutation authorized.')
    for match, command in zip(records, expected):
        argv = shlex.split(command)
        if match[1] != argv[0] or match[2] != ' '.join(argv) or match[3] != 'no':
            raise Refusal('Effective systemd command differs from managed template.')


def mount_paths(expected):
    # systemd 255 unit_add_exec_dependencies(), for the hash-verified templates.
    paths = set(expected.get('WorkingDirectory', []))
    for key, prefix in (('RuntimeDirectory', '/run'), ('StateDirectory', '/var/lib'),
                        ('CacheDirectory', '/var/cache'), ('LogsDirectory', '/var/log'),
                        ('ConfigurationDirectory', '/etc')):
        for value in expected.get(key, []):
            for directory in value.split():
                paths.add(str(Path(prefix) / directory))
    return paths


def dependency_origins(text, name):
    # Scoped systemd 255 dump, not a full manager dump. Never echo raw output:
    # other fields may contain sensitive unit configuration. Format changes fail.
    headers = [line.strip() for line in text.splitlines() if line.strip().startswith('-> Unit ')]
    if headers != ['-> Unit ' + name + ':']:
        raise Refusal('Missing or ambiguous scoped systemd dependency evidence.')
    result = {'Requires': {}, 'Wants': {}}
    known = {'file', 'implicit', 'default', 'udev', 'path', 'mount-file',
             'mountinfo', 'proc-swap', 'slice-property'}
    for line in text.splitlines():
        if not line.strip().startswith(('Requires:', 'Wants:')):
            continue
        match = re.fullmatch(r'\t(Requires|Wants): ([^\s()]+) \(([^()]*)\)', line)
        if not match:
            raise Refusal('Unverifiable dependency provenance format.')
        kind, target, flags = match.groups()
        tokens = flags.split()
        if (not tokens or len(tokens) != len(set(tokens)) or target in result[kind]
                or any(not re.fullmatch(r'(origin|destination)-(' + '|'.join(known) + ')', t) for t in tokens)):
            raise Refusal('Unknown or duplicate dependency provenance.')
        origins = {t.removeprefix('origin-') for t in tokens if t.startswith('origin-')}
        if not origins:
            raise Refusal('Dependency lacks authoritative origin evidence.')
        result[kind][target] = origins
    return result


def service_dependencies(name, expected, values, probe):
    paths = mount_paths(expected)
    if (values['DefaultDependencies'] != 'yes'
            or values['Slice'] != expected.get('Slice', ['system.slice'])[0]
            or set(values['RequiresMountsFor'].split()) != paths):
        raise Refusal('Effective dependency-generating settings differ from the managed contract.')
    evidence = dependency_origins(probe.run(['systemd-analyze', '--no-pager', 'dump', name]), name)
    for kind in ('Requires', 'Wants'):
        declared = set(' '.join(expected.get(kind, [])).split())
        actual_list = values[kind].split()
        actual = set(actual_list)
        if len(actual) != len(actual_list) or not declared <= actual or set(evidence[kind]) != actual:
            raise Refusal('Effective dependency snapshots disagree or declared dependencies are missing.')
        for target in actual - declared:
            origin = evidence[kind][target]
            # Manager-originated defaults/implicit edges, not a unit-name allowlist.
            # A mixed file/default edge does not silently authorize a file change.
            if origin <= {'default', 'implicit'}:
                continue
            if kind == 'Requires' and target == values['Slice'] and origin == {'file'}:
                continue  # unit_add_slice_dependencies() for this verified Slice.
            if kind == 'Requires' and target.endswith('.mount') and origin <= {'file', 'path'}:
                where = probe.run(['systemd-escape', '--unescape', '--path', '--', target[:-6]])
                if (not where.startswith('/') or str(Path(where)) != where
                        or not any(Path(where) == Path(p) or Path(where) in Path(p).parents for p in paths)
                        or probe.run(['systemd-escape', '--path', '--suffix=mount', '--', where]) != target):
                    raise Refusal('Additional mount dependency is unrelated to managed service paths.')
                info = probe.run(['systemctl', 'show', '--property=LoadState',
                                  '--property=Where', '--property=FragmentPath', '--', target])
                mount = dict(line.split('=', 1) for line in info.splitlines())
                if (len(info.splitlines()) == 3 and set(mount) == {'LoadState', 'Where', 'FragmentPath'} and mount['LoadState'] == 'loaded'
                        and mount['Where'] == where and mount['FragmentPath']):
                    continue  # Same condition used by unit_add_mount_dependencies().
            raise Refusal('Unexpected effective Requires/Wants dependency; no service mutation authorized.')


def service_publication(layout, state, probe, *, manager_templates=None):
    """Prove the entire unit publication set before creating any shadow file.

    A receipt, not matching bytes or a matching name, authorizes an existing
    destination. Loaded owned graphs retain the full effective-unit checks.
    """
    from .install import UNIT_NAMES
    for name in UNIT_NAMES:
        no_unit_overrides(layout, name)
        path = layout.units / name
        if path.exists() or path.is_symlink():
            if str(path) not in state['artifacts']:
                raise Refusal('Unowned systemd unit destination; no publication authorized: ' + str(path))
            services(layout, state, probe, require_running=False, manager=False,
                     manager_templates=manager_templates, unit_names=(name,), check_outputs=False)
        elif probe.run(['systemctl', 'show', name, '--property=LoadState', '--value']) != 'not-found':
            # Includes cached foreign fragments, aliases, masks and transient units.
            raise Refusal('Existing systemd manager identity without an owned source; no publication authorized: ' + name)


def services(layout, state, probe, *, require_running=True, manager=True, uninstall_inventory=False, manager_templates=None, unit_names=None, check_outputs=True):
    from .install import UNIT_NAMES
    from .admission import overlay
    state = overlay(layout, state)
    for name in (UNIT_NAMES if unit_names is None else unit_names):
        no_unit_overrides(layout, name)
        path = layout.units / name
        record = state['artifacts'][str(path)]
        data = read_file(path, protected=True, mode=0o644)
        if digest(data) != record['sha256']:
            raise Refusal('Managed service input differs.')
        if not manager:
            # New units can still be absent from the manager cache. Disk checks
            # are mandatory; any already-loaded graph is validated before reload.
            load = probe.run(['systemctl', 'show', name, '--property=LoadState', '--value'])
            if load == 'not-found':
                continue
            if load != 'loaded':
                raise Refusal('Unverifiable service load state before daemon-reload.')
        with probe.hold_unit(name) as metadata_path:
            expected = unit_directives(manager_templates.get(name,data) if manager_templates is not None else data)
            properties = ('Id', 'Names', 'LoadState', 'FragmentPath', 'SourcePath', 'DropInPaths',
                          'NeedDaemonReload', 'Transient', 'User', 'Group', 'WorkingDirectory',
                          'RootDirectory', 'RootImage', 'EnvironmentFiles', 'LoadCredential',
                          'ExecStart', 'ExecStartPre', 'KillMode', 'UMask', 'Requires', 'Wants', 'After',
                          'DefaultDependencies', 'Slice', 'RequiresMountsFor',
                          'ActiveState', 'UnitFileState')
            values = service_properties(probe, name, properties, metadata_path)
            fixed = dict(Id=name, Names=name, LoadState='loaded', FragmentPath=str(path),
                         SourcePath='', DropInPaths='', NeedDaemonReload=(values['NeedDaemonReload'] if manager_templates is not None and values['NeedDaemonReload'] in {'no','yes'} else 'no'), Transient='no',
                         User='root', Group='', RootDirectory='', RootImage='',
                         WorkingDirectory=expected.get('WorkingDirectory', [''])[0],
                         KillMode=expected.get('KillMode', ['control-group'])[0],
                         EnvironmentFiles=' '.join(v + ' (ignore_errors=no)' for v in expected.get('EnvironmentFile', [])),
                         LoadCredential=' '.join(expected.get('LoadCredential', [])))
            if any(values[k] != v for k, v in fixed.items()):
                raise Refusal('Unexpected effective service identity/security properties; no service mutation authorized.')
            if 'UMask' in expected and int(values['UMask'], 8) != int(expected['UMask'][0], 8):
                raise Refusal('Effective service umask differs.')
            service_dependencies(name, expected, values, probe)
            if not set(' '.join(expected.get('After', [])).split()) <= set(values['After'].split()):
                raise Refusal('Effective service ordering differs.')
            for key in ('ExecStart', 'ExecStartPre'):
                check_exec_property(values[key], expected.get(key, []))
            if require_running and name != 'craftcore-mcp-remote.service':
                if values['ActiveState'] != 'active' or values['UnitFileState'] != 'enabled':
                    raise Refusal('Required service is not active/enabled.')
    for path in ((layout.config / 'nginx.conf', layout.launcher) if check_outputs else ()):
        record = state['artifacts'][str(path)]
        if path == layout.launcher and uninstall_inventory:
            from .nul_files import safely_absent
            if safely_absent(path):
                continue  # Initial absence is accounted for by the selective planner.
        if digest(read_file(path, protected=True, mode=record['mode'])) != record['sha256']:
            raise Refusal('Managed ingress/launcher differs; inspect it privately.')


def runtime_configuration(layout, state, probe):
    # Compare in memory, never print process environment or credential bytes.
    pid = probe.run(['systemctl', 'show', 'craftcore-backend.service', '--property=MainPID', '--value'])
    if not pid.isascii() or not pid.isdigit() or int(pid) <= 1:
        raise Refusal('Backend MainPID is unavailable; runtime configuration cannot be verified.')
    process = Path('/proc') / pid
    raw = read_file(process / 'environ', 1024 * 1024)
    actual = {}
    for part in raw.split(b'\0'):
        if not part:
            continue
        key, value = part.split(b'=', 1)
        if key in actual:
            raise Refusal('Duplicate runtime environment key; inspect the owned backend privately.')
        actual[key] = value
    _, values = postgres_values(layout, state['instance'], state['postgres_port'])
    expected = read_environment(layout, values)
    if any(actual.get(key.encode()) != value.encode() for key, value in expected.items()):
        raise Refusal('Running backend environment differs from backend.env; an explicitly authorized restart may be needed.')
    directory = b'/run/credentials/craftcore-backend.service'
    if actual.get(b'CREDENTIALS_DIRECTORY') != directory or b'CRAFTCORE_CREDENTIAL_MASTER_KEY' in actual:
        raise Refusal('Backend credential delivery differs from the systemd contract.')
    command = read_file(process / 'cmdline', 65536).split(b'\0')
    if (not command or command[0] != str(layout.current / '.venv/bin/python').encode()
            or str(layout.current / 'apps/server').encode() not in command):
        raise Refusal('Running backend command differs from the installed release.')
    delivered = read_file(process / 'root/run/credentials/craftcore-backend.service/craftcore_credential_master_key', 128)
    if delivered != vault_key(layout):
        raise Refusal('Running Vault credential differs from the protected source key; never regenerate it.')


def listeners(probe, port, *, remote=False, state=None):
    configured = bool(state and 'settings' in state)
    output = probe.run(['ss', '-H', '-ltne' if configured else '-ltn'])
    from .settings import selected
    ports = selected(state or {'postgres_port': port})['ports']
    required = {port, ports['backend'], ports['web']} | ({ports['mcp']} if remote else set())
    if len(required) != 3 + int(remote):
        raise Refusal('Enabled selected endpoints overlap.')
    watched = required
    if configured:
        # Docker may publish through kernel NAT without a userspace ss listener.
        # Owned Compose identity and authenticated DB readiness are checked by
        # postgres_check; application listeners still require process ownership.
        required = required - {port}
    found = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 5:
            raise Refusal('Listener inventory is malformed.')
        address, number = fields[3].rsplit(':', 1)
        number = int(number)
        if number not in watched:
            continue
        if configured and address not in {'127.0.0.1','[::1]','::1','*','0.0.0.0','[::]','::'}:
            continue  # A foreign specific address does not intersect own loopback.
        if address not in {'127.0.0.1', '[::1]', '::1'}:
            raise Refusal('Application port is exposed beyond loopback.')
        if configured and number in (ports['backend'], ports['web'], *([ports['mcp']] if remote else [])):
            unit = ('craftcore-backend.service' if number == ports['backend'] else
                    'craftcore-web.service' if number == ports['web'] else 'craftcore-mcp-remote.service')
            group = probe.run(['systemctl','show',unit,'--property=ControlGroup','--value'])
            if group != '/system.slice/'+unit:
                raise Refusal('Selected listener service cgroup identity is unverified.')
            # INET_DIAG reports the socket's kernel cgroup even in our private
            # PID namespace, where ss -p cannot enumerate host process owners.
            # Retain all Probe isolation; missing/foreign/ambiguous evidence fails.
            owners = re.findall(r'(?:^|\s)cgroup:(\S+)', line)
            if (len(owners) != 1 or str(Path(owners[0])) != owners[0]
                    or '..' in Path(owners[0]).parts
                    or not (owners[0] == group or owners[0].startswith(group+'/'))):
                raise Refusal('Selected required listener is not owned by the verified service cgroup.')
        found.add(number)
    if not required <= found:
        raise Refusal('Required listener is absent.')


def postgres_check(layout, state, probe):
    # Read-only A7 functions only: NO main/status/locked/secure_directory/prepare.
    pg, values = postgres_values(layout, state['instance'], state['postgres_port'])

    class ReadDocker(pg.Docker):
        def run(self, args):
            return probe.run(['docker', '--context', 'default', *args])

    docker = ReadDocker()
    docker.environment.update(ENV)
    args = pg.compose_args(layout.config / 'postgres', values, layout.current / 'docker-compose.yml', None)
    pg.validated_compose(docker, args, values, None)
    status = pg.check_resources(values, docker.snapshot(), None,
                               port_probe=lambda number: None)  # Never bind a diagnostic TCP listener.
    if status != 'healthy':
        raise Refusal('Owned PostgreSQL is not healthy; doctor never starts it.')
    db_probe(probe, layout.current, values)


def dependency_check(release, probe):
    for root in (release, release / 'apps/mcp-adapter'):
        probe.run([root / '.venv/bin/python', '-I', '-B', '-m', 'pip', 'check'])
    for path in (release / 'apps/web/dist-public/index.html',
                 release / 'apps/codex-acp-bridge/node_modules/@agentclientprotocol/sdk/package.json'):
        if not path.is_file():
            raise Refusal('Built frontend or auxiliary dependency is absent.')


def doctor(layout=LAYOUT, probe=None, *, accepting=False, lifecycle_operation=None):
    from .install import DIRECTORIES, load_state
    probe = probe or Probe()
    findings = Findings()
    findings.check('platform/prerequisites', lambda: prerequisites(probe))
    if os.geteuid() != 0:
        findings.add('protected installation', 'UNVERIFIED', 'Root read access is needed; no privilege escalation attempted.')
        return findings.finish()
    from .upgrade import operation_check
    findings.check('Upgrade/Rollback operation state', lambda: operation_check(layout, active=lifecycle_operation))
    state_box = []
    if not findings.check('install-state', lambda: state_box.append(load_state(layout))):
        return findings.finish()
    state = state_box[0]
    if state['phase'] != 'installed' and not accepting:
        findings.add('installation progress', 'FAIL', 'Installation is incomplete; rerun install with identical inputs.')
    release = release_path(layout, state)
    from .mtproto import layout_check
    findings.check('MTProto session authority/layout', lambda: layout_check(layout, state, release))
    source_ok = findings.check('release/current/source integrity', lambda: release_check(layout, state))

    def config():
        _, values = postgres_values(layout, state['instance'], state['postgres_port'])
        read_environment(layout, values)
        vault_key(layout)
        secure(layout.config, directory=True, mode=0o700)
        secure(layout.backups, directory=True, mode=0o700)
        secure(layout.state, directory=True, mode=0o700)
        for name in DIRECTORIES:
            secure(layout.state / name, directory=True, mode=0o700)
    config_ok = findings.check('configuration/Vault/HOME/permissions', config)
    if source_ok and config_ok:
        findings.check('PostgreSQL ownership/Compose/authenticated connection', lambda: postgres_check(layout, state, probe))
        findings.check('dependencies/frontend/ACP bridge', lambda: dependency_check(release, probe))
    else:
        findings.add('release-dependent probes', 'UNVERIFIED', 'Source/config identity failed; no installed Python or SQL probe executed.')
    services_ok = findings.check('effective service fragments/enablement', lambda: services(layout, state, probe))
    if source_ok and config_ok and services_ok:
        findings.check('running backend configuration/LoadCredential', lambda: runtime_configuration(layout, state, probe))
    else:
        findings.add('running backend configuration/LoadCredential', 'UNVERIFIED', 'Installation identity failed; process secrets were not inspected.')
    remote = probe_remote(probe, findings)
    findings.check('loopback listeners', lambda: listeners(probe, state['postgres_port'], remote=remote, state=state))

    def endpoints():
        data = health(url(state, 'backend', '/api/health'))
        from .common import parse_json
        if parse_json(data).get('status') != 'ok':
            raise Refusal('Backend is not healthy.')
        if not health(url(state, 'web', '/')):
            raise Refusal('Web assets are unavailable.')
    if source_ok and services_ok:
        findings.check('backend/web health', endpoints)
    else:
        findings.add('backend/web health', 'UNVERIFIED', 'Service/release identity failed; endpoints were not queried.')
    findings.check('storage', lambda: storage(layout))
    available = [name for name in ('claude', 'codex', 'qwen', 'gemini', 'aider')
                 if shutil.which(name, path=ENV['PATH'])]
    findings.add('provider CLI discovery', 'WARNING',
                 ('Found: ' + ', '.join(available) + '. ' if available else 'No provider CLI found. ') +
                 'No provider executed; version, login and Run compatibility require separate verification.')
    findings.add('schema history', 'WARNING', 'schema_level is installer metadata; actual migration history cannot be proven without a DB marker.')
    findings.add('optional toolchains', 'DISABLED', 'No toolchains installed by core install; APK/MSI/EXE support is not established.')
    return findings.finish()


def probe_remote(probe, findings):
    try:
        active = probe.run(['systemctl', 'show', 'craftcore-mcp-remote.service', '--property=ActiveState', '--value'])
        enabled = probe.run(['systemctl', 'show', 'craftcore-mcp-remote.service', '--property=UnitFileState', '--value'])
        if active == 'inactive' and enabled == 'disabled':
            findings.add('optional Remote MCP/HTTPS', 'DISABLED', 'Not enabled by core install.')
            return False
        # Do not claim external TLS/OAuth readiness from a service state.
        findings.add('optional Remote MCP/HTTPS', 'WARNING',
                     'Enabled or transitional; issuer, certificate, OAuth metadata and real-client checks remain unverified. No Apply/restart performed.')
        return True
    except Exception:
        findings.add('optional Remote MCP/HTTPS', 'UNVERIFIED', 'Cannot inspect optional service state.')
        return False


def storage(layout):
    if any(shutil.disk_usage(p).free < 1024**3 for p in (layout.root, layout.state, layout.backups)):
        raise Refusal('Less than 1 GiB free; plan capacity before further writes.')


def prospective_units(layout, state, outputs):
    """Pure target unit contract before publication; no future manager queries."""
    import shlex
    root=layout.current
    payload=state['admission']
    expected_exec={
        'craftcore-backend.service':[str(root/'.venv/bin/python'),'-m','uvicorn','app.main:app','--app-dir',str(root/'apps/server'),'--host','127.0.0.1','--port',str(state['settings']['ports']['backend'])],
        'craftcore-web.service':['/usr/sbin/nginx','-g','daemon off;','-c',str(layout.config/'nginx.conf')],
        'craftcore-mcp-remote.service':[str(root/'apps/mcp-adapter/.venv/bin/craftcore-mcp-adapter-remote')]}
    dependencies={'craftcore-backend.service':'craftcore-postgres.service',
                  'craftcore-web.service':'craftcore-backend.service','craftcore-mcp-remote.service':'craftcore-backend.service'}
    for name, command in expected_exec.items():
        mode,data=outputs[str(layout.units/name)]
        directives=unit_directives(data)
        guard=['/usr/bin/python3','-I','-B',payload['path'],str(layout.state_file),name,payload['sha256']]
        pre=[shlex.split(v) for v in directives.get('ExecStartPre',[])]
        expected_pre=[guard]
        if name=='craftcore-web.service':
            expected_pre += [['/usr/bin/install','-d','-o','www-data','-g','www-data','-m','0700','/run/craftcore-web/client-body','/run/craftcore-web/proxy'],
                             ['/usr/sbin/nginx','-t','-c',str(layout.config/'nginx.conf')]]
        if (mode!=0o644 or directives.get('User')!=['root'] or directives.get('Type')!=['simple']
                or directives.get('KillMode')!=['control-group'] or directives.get('ExecStart') is None
                or len(directives['ExecStart'])!=1 or shlex.split(directives['ExecStart'][0])!=command
                or pre!=expected_pre or directives.get('Requires')!=[dependencies[name]]
                or any(key in directives for key in ('RootDirectory','RootImage','Group','SupplementaryGroups','ExecCondition','ExecStartPost','ExecStop','ExecStopPost'))):
            raise Refusal('Prospective APP service command/security/dependency contract is unsupported.')
        if name=='craftcore-backend.service':
            if (directives.get('EnvironmentFile')!=[str(layout.config/'backend.env')]
                    or directives.get('LoadCredential')!=['craftcore_credential_master_key:'+str(layout.config/'credential_master_key')]):
                raise Refusal('Prospective backend configuration/credential delivery differs.')
        elif directives.get('EnvironmentFile') or directives.get('LoadCredential'):
            raise Refusal('Unexpected APP environment or credential dependency.')
