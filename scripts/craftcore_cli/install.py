"""Step-based initial installation only. No upgrade, reset or adoption path."""
from __future__ import annotations
from .common import CONTROL_STATE_LIMIT, SOURCE_INVENTORY_LIMIT
from .common import release_path
import base64
from datetime import datetime, timezone
import sys
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import re
import socket
import shlex
import signal
import subprocess
import time
import urllib.parse

from .common import (ENV, LAYOUT, Refusal, Probe, db_probe, digest, encoded,
                     environment, encode_environment, health, parse_json, postgres_module, postgres_values,
                     prerequisites, read_environment, read_file, secure, trusted_parents, vault_key)
from .release import archive_input
from .settings import url

STEPS = ('directories', 'release', 'dependencies', 'postgres-config', 'configuration',
         'postgres-ready', 'services', 'start', 'health')
UNIT_NAMES = ('craftcore-postgres.service', 'craftcore-backend.service',
              'craftcore-mcp-remote.service', 'craftcore-web.service')
DIRECTORIES = ('home', 'products', 'agent-state', 'platform', 'platform/uploads',
               'platform/uploads/files', 'mcp')


LICENSE_VERSION = 'CraftCore Community License 1.0'
LICENSE_SHA256 = 'f18f9e224c06232a28b91a0cd0fbf167488b72321356a3eb730d5cbc20655617'


def accept_community_license(files, *, accepted=False):
    """Read verified archive bytes before any host effect; never infer AI authority."""
    for name in ('LICENSE', 'LICENSING.md', 'THIRD_PARTY_NOTICES.md', 'README.md'):
        if name not in files:
            raise Refusal('Community release is missing required licensing documents.')
    data = files['LICENSE'][1]
    if digest(data) != LICENSE_SHA256:
        raise Refusal('Community LICENSE identity mismatch; this installer accepts only ' + LICENSE_VERSION + '.')
    text = data.decode('utf-8')
    if accepted:
        mechanism = 'cli --accept-license'
    elif sys.stdin.isatty() and sys.stdout.isatty():
        print(text)
        print('Acceptance requires authority from the invoking user or organization. '
              'An AI agent has no independent legal authority to accept.')
        try:
            answer = input('Accept ' + LICENSE_VERSION + '? Type ACCEPT to agree [default: refusal]: ')
        except (EOFError, KeyboardInterrupt):
            raise Refusal('Community license was not accepted; nothing installed.') from None
        if answer != 'ACCEPT':
            raise Refusal('Community license was not accepted; nothing installed.')
        mechanism = 'interactive ACCEPT'
    else:
        raise Refusal('Non-interactive Community installation requires explicitly authorized --accept-license. '
                      'Read the full bilingual LICENSE in the verified unpacked release first. '
                      'An AI agent has no independent acceptance authority.')
    return dict(version=LICENSE_VERSION, sha256=LICENSE_SHA256, mechanism=mechanism,
                accepted_at=datetime.now(timezone.utc).isoformat())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def new_file(path, data, mode):
    trusted_parents(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, 'wb') as stream:
        os.fchown(stream.fileno(),0,0)
        os.fchmod(stream.fileno(), mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)


def same_file(path, data, mode):
    if path.exists() or path.is_symlink():
        secure(path, mode=mode)
        if read_file(path, max(len(data), 1)) != data:
            raise Refusal('Existing managed file differs; preserved unchanged. Inspect the failed step offline.')
    else:
        new_file(path, data, mode)


def directory(path, mode):
    if not path.exists() and not path.is_symlink():
        trusted_parents(path)
        path.mkdir(mode=mode)
        path.chmod(mode)
        sync_directory(path.parent)
    secure(path, directory=True, mode=mode)


def save_state(layout, state):
    temporary = layout.state / 'install-state.next.json'
    # A leftover incomplete publication needs private manual inspection, not cleanup.
    raw = encoded(state)
    if len(raw) > CONTROL_STATE_LIMIT:
        raise Refusal('Install state exceeds its bounded reader contract; no publication performed.')
    new_file(temporary, raw, 0o600)
    os.replace(temporary, layout.state_file)
    sync_directory(layout.state)


def load_state(layout, *, prospective_bytes=None):
    state = parse_json(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600) if prospective_bytes is None else prospective_bytes)
    try:
        if (state['schema'] not in (1,2,3) or type(state['schema']) is not int
                or (state['schema'] in (2,3)) != ('settings' in state) or state['toolchains'] != {}
                or state['phase'] not in {'installing', 'installed'}
                or state['completed'] != list(STEPS[:len(state['completed'])])
                or len(state['completed']) > len(STEPS)
                or state['pending'] not in (None, *STEPS)
                or (state['pending'] is not None and state['pending'] != STEPS[len(state['completed'])])
                or (state['phase'] == 'installed' and (state['completed'] != list(STEPS) or state['pending']))
                or not isinstance(state['artifacts'], dict)):
            raise ValueError()
        postgres_module().identity(state['instance'], 'installation', state['postgres_port'])
        if state['schema'] == 2 and state['phase'] == 'installed' and any(state.get(key) is not None for key in ('configuration_intent','directory_intent','settings_reload_old')):
            raise ValueError()
        if state['schema'] == 3:
            if (type(state.get('config_revision')) is not int or state['config_revision'] < 1
                    or 'application' not in state.get('settings', {})):
                raise ValueError()
        elif 'application' in state.get('settings', {}):
            raise ValueError()
        if 'settings' in state:
            from .settings import validate
            if validate(state['settings'])['ports']['postgres'] != state['postgres_port']:
                raise ValueError()
        admission = state.get('admission')
        if admission is not None:
            if (not isinstance(admission,dict) or set(admission)!={'sha256','path'}
                    or not isinstance(admission['sha256'],str) or not re.fullmatch('[0-9a-f]{64}',admission['sha256'])
                    or admission['path']!=str(layout.state/'lifecycle/admission'/admission['sha256']/'guard.py')):
                raise ValueError()
        if state['schema']==3 and state['phase']=='installed' and admission is None:
            raise ValueError()
        if 'package_sha256' in state and (not re.fullmatch('[0-9a-f]{64}', state['package_sha256'])
                or state.get('package_kind') not in ('development', 'release')):
            raise ValueError()
        from .release import metadata
        metadata((state['release']['version'] + '\n').encode(), encoded(state['release']))
        if state['phase'] == 'installed' and (type(state['schema_level']) is not int or state['schema_level'] != state['release']['schema_level']):
            raise ValueError()
        if (not isinstance(state['files'], dict) or not state['files']
                or state['inputs_sha256'] != digest(encoded(state['files']))
                or not re.fullmatch('[0-9a-f]{64}', state['archive_sha256'])):
            raise ValueError()
        for name, record in state['files'].items():
            from pathlib import PurePosixPath
            p = PurePosixPath(name)
            if (p.is_absolute() or p.as_posix() != name or '..' in p.parts or record['mode'] not in {0o644, 0o755}
                    or type(record['mode']) is not int or set(record) != {'sha256', 'mode'}
                    or not re.fullmatch('[0-9a-f]{64}', record['sha256'])):
                raise ValueError()
        if state.get('command_guard') is not None:
            raise Refusal('Previous command termination is unverified; automatic continuation is prohibited. Inspect processes and install-state privately before manual recovery.')
        return state
    except (KeyError, TypeError, ValueError, IndexError):
        raise Refusal('Unsupported or inconsistent install-state; preserve it and inspect it offline.') from None


@contextmanager
def lifecycle_lock():
    # Host-global, across instance IDs. No persistent lock file or registry.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as lock:
        try:
            lock.bind('\0craftcore-install.v1')
        except OSError:
            raise Refusal('Another lifecycle operation is active or the lock is unavailable.') from None
        yield


TERM_GRACE_SECONDS = 1.0
KILL_GRACE_SECONDS = 3.0


def group_active(pgid):
    """Positive /proc proof; zombies cannot perform effects and are not live writers."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    found = False
    with os.scandir('/proc') as entries:
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                raw = Path(entry.path, 'stat').read_text()
            except (FileNotFoundError, ProcessLookupError):
                continue
            # comm may contain spaces and parentheses; fields after its final ')'.
            fields = raw[raw.rindex(')') + 2:].split()
            if int(fields[2]) == pgid:
                found = True
                if fields[0] not in {'Z', 'X'}:
                    return True
    if not found:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        raise Refusal('Process-group inventory is ambiguous; termination is unverified.')
    return False


def stop_group(process):
    """Keep the lifecycle boundary until no live group members remain."""
    for sig, grace in ((signal.SIGTERM, TERM_GRACE_SECONDS), (signal.SIGKILL, KILL_GRACE_SECONDS)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + grace
        while True:
            process.poll()  # Reap our direct child, including a killed session leader.
            if not group_active(process.pid):
                process.wait(timeout=max(0.01, deadline - time.monotonic()))
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
    return False


def python_dependency_locks(release):
    """Validate the exact public artifact selection before any dependency effects.

    Original archive provenance/closure is reviewed at preparation time. At
    installation pip verifies the same direct-URL bytes with mandatory hashes;
    no index lookup, dependency resolution, cached source wheel or build-isolation
    dependency download is allowed.
    """
    locks = release / 'python'
    try:
        freeze = parse_json(read_file(locks / 'dependency-freeze.json', 512 * 1024))
        if (not isinstance(freeze, dict) or freeze.get('schema') != 1 or
                freeze.get('target') != 'ubuntu24.04-x86_64-cpython312' or
                freeze.get('missing_artifacts') != []):
            raise Refusal('Community Python artifact freeze is incomplete.')
        artifacts = freeze['artifacts']
        environments = freeze['environments']
        if (not isinstance(artifacts, list) or not artifacts or
                set(environments) != {'backend', 'mcp', 'build'}):
            raise Refusal('Invalid Community Python artifact selection.')
        indexed = {}
        for artifact in artifacts:
            name, version = artifact['package'], artifact['version']
            filename, url = artifact['filename'], artifact['url']
            parsed = urllib.parse.urlsplit(url)
            if (not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', name) or
                    not re.fullmatch(r'[0-9][a-zA-Z0-9.!+_-]*', version) or
                    (name, version) in indexed or
                    parsed.scheme != 'https' or parsed.netloc != 'files.pythonhosted.org' or
                    parsed.query or parsed.fragment or
                    urllib.parse.unquote(parsed.path.rsplit('/', 1)[-1]) != filename or
                    '/' in filename or '\\' in filename or
                    not re.fullmatch(r'[a-f0-9]{64}', artifact['sha256']) or
                    type(artifact['size']) is not int or artifact['size'] <= 0 or
                    artifact.get('upstream_hash_verified') is not True or
                    artifact.get('archive_verified') is not True):
                raise Refusal('Unverified Community Python artifact identity.')
            if artifact['kind'] == 'bdist_wheel':
                prefix, interpreter, abi, platform = filename[:-4].rsplit('-', 3)
                if (not filename.endswith('.whl') or
                        prefix.lower() != name.replace('-', '_') + '-' + version or
                        not supported_python_wheel(interpreter, abi, platform)):
                    raise Refusal('Unsupported Community Python wheel.')
            elif not (artifact['kind'] == 'sdist' and name == 'pyaes' and version == '1.6.1'
                      and filename == 'pyaes-1.6.1.tar.gz'):
                raise Refusal('Unapproved Community Python source artifact.')
            indexed[name, version] = artifact
        used = set()
        for label, packages in environments.items():
            name = label + '.lock'
            data = read_file(locks / name, 128 * 1024)
            if digest(data) != freeze.get('locks', {}).get(name):
                raise Refusal('Community Python lock identity mismatch.')
            expected, names = [], set()
            for package in packages:
                key = package['name'], package['version']
                if key[0] in names:
                    raise Refusal('Duplicate Community Python package.')
                names.add(key[0])
                artifact = indexed[key]
                extras = package['extras']
                if (not isinstance(extras, list) or extras != sorted(set(extras)) or
                        not all(re.fullmatch(r'[a-z0-9-]+', extra) for extra in extras)):
                    raise Refusal('Invalid Community Python extras.')
                requirement = key[0] + ('[' + ','.join(extras) + ']' if extras else '')
                expected.append(requirement + ' @ ' + artifact['url'] +
                                ' --hash=sha256:' + artifact['sha256'])
                used.add(key)
            actual = [line for line in data.decode('utf-8').splitlines()
                      if line.strip() and not line.startswith('#')]
            if actual != expected:
                raise Refusal('Community Python lock does not match verified artifacts.')
        if used != set(indexed):
            raise Refusal('Unaccounted Community Python artifact.')
        if environments['build'] != [{'name': 'setuptools', 'version': '84.2.1', 'extras': []}]:
            raise Refusal('Unapproved Community Python build tools.')
        # Artifact readiness is distinct from executed-build/installation acceptance.
        # Bind the local build metadata and the reviewed source-build policy too.
        policy = freeze.get('build_policy', {})
        if (freeze.get('release_ready') is not True or
                set(policy) != {'setuptools', 'no_build_isolation', 'source_allowlist',
                                'verification', 'pyaes_setup_sha256', 'mcp_pyproject_sha256'} or
                policy.get('setuptools') != '84.2.1' or
                policy.get('no_build_isolation') is not True or
                policy.get('source_allowlist') != ['pyaes==1.6.1'] or
                policy.get('verification') != 'static_build_inputs' or
                not re.fullmatch(r'[a-f0-9]{64}', policy.get('pyaes_setup_sha256', '')) or
                digest(read_file(release / 'apps/mcp-adapter/pyproject.toml')) !=
                policy.get('mcp_pyproject_sha256')):
            raise Refusal('Community Python artifact freeze is incomplete; build input verification is required.')
        return locks
    except (OSError, ValueError, KeyError, TypeError, UnicodeError, AttributeError):
        raise Refusal('Invalid or missing Community Python freeze input.') from None


def supported_python_wheel(interpreter, abi, platform):
    """Conservative filename-tag check for the supported CPython/glibc target."""
    def python_tag(tag):
        if tag in {'py3', 'py312'}:
            return 'none' in abi.split('.')
        if tag == 'cp312' and 'cp312' in abi.split('.'):
            return True
        if re.fullmatch(r'cp3[0-9]+', tag) and int(tag[3:]) <= 12:
            return 'abi3' in abi.split('.')
        return False
    def platform_tag(tag):
        if tag in {'any', 'manylinux1_x86_64', 'manylinux2010_x86_64', 'manylinux2014_x86_64'}:
            return True
        match = re.fullmatch(r'manylinux_2_([0-9]+)_x86_64', tag)
        return bool(match and 5 <= int(match[1]) <= 39)
    return (any(python_tag(tag) for tag in interpreter.split('.')) and
            all(platform_tag(tag) for tag in platform.split('.')))


class Installer:
    def __init__(self, layout=LAYOUT, probe=None, *, filesystem_proof=None):
        self.layout = layout
        self.probe = probe or Probe()
        self.state = None
        self.filesystem_proof = filesystem_proof

    @property
    def release(self):
        return release_path(self.layout, self.state)

    def run(self, argv, *, env=None, cwd=Path('/'), timeout=120):
        # Guard publication precedes spawning: a killed installer cannot authorize
        # resume merely because its kernel socket lock disappeared.
        if self.state is None or self.state.get('command_guard') is not None:
            raise Refusal('Command state is unavailable or unsettled; automatic execution is prohibited.')
        log = self.layout.config / 'install-logs' / ('step-' + os.urandom(8).hex() + '.log')
        self.command_log = log
        process = None
        handlers = {}
        signals = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
        def interrupted(signum, frame):
            raise InterruptedError('Installation interrupted')
        try:
            fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as output:
                self.state['command_guard'] = {'status': 'unsettled'}
                save_state(self.layout, self.state)
                for sig in signals:
                    handlers[sig] = signal.signal(sig, interrupted)
                controlled = self.state.get('schema') == 3 and list(map(str,argv))[:2] == ['systemctl','start']
                if controlled:
                    from .admission import intent
                    intent(self.layout, 'install', self.state['instance'], ('craftcore-web.service','craftcore-backend.service'), startup=True)
                try:
                    process = subprocess.Popen(list(map(str, argv)), cwd=cwd,
                        env=dict(ENV, **dict({'HOME': str(self.layout.state / 'home')}, **(env or {}))),
                        stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                        start_new_session=True, close_fds=True)
                    if not controlled:
                        self.state['command_guard'] = {'status': 'running', 'pgid': process.pid}
                        save_state(self.layout, self.state)
                    result = process.wait(timeout=timeout)
                    if result:
                        raise Refusal('Installation command failed.')
                    if group_active(process.pid):
                        raise Refusal('Command left live descendants after exit.')
                except BaseException:
                    # Repeated Ctrl-C/TERM must not interrupt bounded cleanup.
                    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, signals)
                    try:
                        try:
                            stopped = process is not None and stop_group(process)
                        except BaseException:
                            stopped = False
                        if not stopped:
                            raise Refusal('UNSAFE: command termination is unverified. Durable command_guard prohibits automatic continuation; inspect processes and protected logs privately. Do not retry.') from None
                        self.state['command_guard'] = None
                        save_state(self.layout, self.state)
                        raise Refusal('Installation command failed, timed out or was interrupted; process group stopped. Inspect protected install-logs; only identical inputs may be retried.') from None
                    finally:
                        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
                else:
                    self.state['command_guard'] = None
                    save_state(self.layout, self.state)
        except OSError:
            # Even a spawn/publication failure remains conservatively guarded if
            # we cannot prove that no process was created.
            raise Refusal('Command setup or state publication failed; inspect protected logs/state. No automatic cleanup or continuation authorized.') from None
        finally:
            for sig, previous in handlers.items():
                signal.signal(sig, previous)

    def artifact(self, path, data, mode):
        same_file(path, data, mode)
        self.state['artifacts'][str(path)] = dict(sha256=digest(data), mode=mode)
        save_state(self.layout, self.state)

    def verify_current(self):
        if not self.layout.current.is_symlink() or self.layout.current.readlink() != self.release:
            raise Refusal('current changed; preserve it and review recovery before starting any service.')

    def verify_directory_receipts(self):
        if 'settings' in self.state or 'directory_filesystem_identity' in self.state:
            from .filesystem_identity import verify
            if verify(self.state, self.filesystem_proof, self.probe):
                return
            if self.state.get('schema')==1:
                raise Refusal('Prepared historical filesystem identity is incomplete.')
            for raw, identity in self.state.get('directory_receipts',{}).items():
                path = Path(raw)
                trusted_parents(path)
                st = path.lstat()
                if not path.is_dir() or path.is_symlink() or st.st_uid != 0 or [st.st_dev,st.st_ino] != identity:
                    raise Refusal('Materialized directory identity changed; no configuration effects authorized.')

    def verify_artifacts(self, *, prospective_outputs=None):
        self.verify_directory_receipts()
        if prospective_outputs is None and 'services' in self.state['completed']:
            self.verify_current()
        from .nul_profiles import artifact_limit, generated_receipt, membership_path
        from .admission import overlay
        checked = overlay(self.layout, self.state) if prospective_outputs is None else self.state
        for raw, record in checked['artifacts'].items():
            path = Path(raw)
            if prospective_outputs is not None and raw in prospective_outputs:
                mode, data = prospective_outputs[raw]
                if mode != record['mode'] or len(data) > artifact_limit(self.layout, self.state, path):
                    raise Refusal('Prospective generated output exceeds its reader contract.')
            else:
                data = read_file(path, artifact_limit(self.layout, self.state, path), protected=True, mode=record['mode'])
            if digest(data) != record['sha256']:
                raise Refusal('Managed installation input changed; preserve it and review recovery offline.')

        if str(membership_path(self.layout, self.state)) in self.state['artifacts']:
            generated_receipt(self.release, self.state, self.layout)

    def fresh_preflight(self, instance, port):
        layout = self.layout
        if getattr(self, 'initial_settings', None) is not None:
            from .settings import endpoint_inventory
            from .doctor import no_unit_overrides
            findings = endpoint_inventory(self.probe, {'settings':self.initial_settings})
            for key in ('root','config','state','backups','launcher'):
                path = getattr(layout,key)
                trusted_parents(path)
                if path.exists() or path.is_symlink():
                    findings.append(key+' requested destination is occupied: '+str(path))
            for name in UNIT_NAMES:
                try:
                    no_unit_overrides(layout,name)
                    if (layout.units/name).exists() or (layout.units/name).is_symlink():
                        findings.append('Managed unit destination is occupied: '+name)
                except Refusal as error:
                    findings.append(name+': '+str(error))
            self.admission_findings = findings
            for finding in findings:
                print('Install inventory: '+finding,file=sys.stderr)
            if layout.state.exists() or layout.state.is_symlink():
                raise Refusal('Control root is occupied; edit --config state path before Install. No adoption.')
            # Other conflicts gate their dependent effects, not safe preparation.
            return
        for path in (layout.root, layout.config, layout.state, layout.backups, layout.launcher):
            trusted_parents(path)
            if path.exists() or path.is_symlink():
                raise Refusal('Resource collision: an installation path already exists without this install-state. No adoption.')
        from .doctor import no_unit_overrides
        for name in UNIT_NAMES:
            no_unit_overrides(layout, name)
            for parent in (layout.units, Path('/run/systemd/system'), Path('/usr/lib/systemd/system')):
                if (parent / name).exists() or (parent / name).is_symlink():
                    raise Refusal('Resource collision: CraftCore service or drop-in already exists. No replacement.')
            if self.probe.run(['systemctl', 'show', name, '--property=LoadState', '--value']) != 'not-found':
                raise Refusal('Resource collision: a CraftCore unit is already loaded.')
        pg = postgres_module()
        try:
            for number in (port, 8000, 8001, 8080, 8081):
                pg.probe_port(number)
            docker = pg.Docker()
            docker.environment.update(ENV)
            pg.check_resources(dict(pg.identity(instance, 'installation', port), CRAFTCORE_PG_OWNER='preflight'),
                               docker.snapshot(), None, fresh=True)
        except pg.Refusal as error:
            raise Refusal(pg.safe_reason(error)) from None

    def install(self, archive, sums, instance, port, *, confirmed=False, accept_license=False, initial_settings=None, settings_path=None, package_inputs=None):
        if initial_settings is not None:
            from .settings import APPLICATION
            initial_settings = dict(initial_settings, application=initial_settings.get('application', dict(APPLICATION)))
        self.initial_settings = initial_settings
        self.settings_path = settings_path
        from .nul_journal import interlock
        interlock(self.layout, active=instance)  # Read-only refusal precedes license/provisioning/start/DDL.
        if not confirmed:
            raise Refusal('Install changes this host. Review INSTALL.md, then pass --yes explicitly.')
        if os.geteuid() != 0:
            raise Refusal('Insufficient privileges: install requires root.')
        pg = postgres_module()
        try:
            pg.identity(instance, 'installation', port)
        except pg.Refusal as error:
            raise Refusal(pg.safe_reason(error)) from None
        if initial_settings is None and port in {8000, 8001, 8080, 8081}:
            raise Refusal('PostgreSQL port collides with a reserved application port.')
        files, identity = package_inputs.source() if package_inputs else archive_input(archive, sums)
        self.package_inputs = package_inputs
        acceptance = accept_community_license(files, accepted=accept_license)
        if len(encoded(identity)) > SOURCE_INVENTORY_LIMIT:
            raise Refusal('Release inventory exceeds installation-state capacity.')
        # The bootstrap and A7 used to install must be the checksum-verified release's own tools.
        scripts = Path(__file__).resolve().parents[1]
        if any(ord(c) < 32 or ord(c) == 127 for c in str(scripts)):
            raise Refusal('Bootstrap tools require a printable canonical path before installation effects.')
        for path in ('scripts/craftcore', 'scripts/postgres/provision.py', 'scripts/postgres/uninstall.py',
                     *('scripts/craftcore_cli/' + p.name for p in (scripts / 'craftcore_cli').glob('*.py'))):
            if path not in files or read_file(scripts.parent / path) != files[path][1]:
                raise Refusal('Bootstrap tools differ from the verified release; use that release\'s own CLI.')
        if initial_settings is not None:
            from .release import validate_state_readers
            validate_state_readers(files,dict(schema=3,config_revision=1,toolchains={},settings=initial_settings,postgres_port=port),self.layout)
        prerequisites(self.probe)
        if package_inputs:
            package_inputs.validate_space(self.layout.root)
        for path in (self.layout.root.parent, self.layout.state.parent, self.layout.config.parent, self.layout.backups.parent):
            if shutil.disk_usage(path).free < 4 * 1024**3:
                raise Refusal('Insufficient free storage: require 4 GiB free as an installation safety floor; measured release requirements remain pending.')
        with lifecycle_lock():
            from .upgrade import operation_check
            operation_check(self.layout)
            if self.layout.state_file.exists() or self.layout.state_file.is_symlink():
                self.state = load_state(self.layout)
                expected = dict(identity, instance=instance)
                if initial_settings is None:
                    expected['postgres_port'] = port
                if any(self.state.get(key) != value for key, value in expected.items()):
                    raise Refusal('Install inputs changed; this command cannot upgrade, relocate or adopt an installation.')
                if initial_settings is not None:
                    if 'settings' not in self.state:
                        raise Refusal('Initial settings snapshot missing; no configuration adoption.')
                    from .settings import finalize, layout_for
                    self.layout = layout_for(self.state['settings'], self.layout)
                    if 'release' in self.state['completed']:
                        self.verify_source()
                    if self.state['phase'] == 'installed' and all(initial_settings[key] == self.state['settings'][key] for key in ('ports','paths')):
                        initial_settings = self.state['settings']
                    finalize(self, initial_settings)
                if self.state['phase'] == 'installed':
                    # No provisioning, rebuild or startup on a completed rerun.
                    from .doctor import doctor
                    return doctor(self.layout, self.probe)
                if 'license_acceptance' not in self.state:
                    self.state['license_acceptance'] = acceptance
                    save_state(self.layout, self.state)
                self.verify_artifacts()
                if 'release' in self.state['completed']:
                    self.verify_source()
            else:
                self.fresh_preflight(instance, port)
                if initial_settings is not None:
                    from .filesystem_identity import prospective
                    prospective([getattr(self.layout,k) for k in ('root','state','config','backups')
                                 if not (getattr(self.layout,k).exists() or getattr(self.layout,k).is_symlink())], self.probe)
                if initial_settings is not None:
                    # O_EXCL-equivalent directory admission, never adopt a race
                    # winner even if its owner/mode happens to match.
                    self.layout.state.mkdir(mode=0o700)
                    os.chown(self.layout.state,0,0,follow_symlinks=False)
                    self.layout.state.chmod(0o700)
                    sync_directory(self.layout.state.parent)
                else:
                    directory(self.layout.state, 0o700)
                self.state = dict(identity, schema=1, toolchains={}, instance=instance, postgres_port=port,
                                  phase='installing', completed=[], pending=None, artifacts={},
                                  license_acceptance=acceptance)
                if initial_settings is not None:
                    self.state.update(schema=3, config_revision=1, settings=initial_settings, settings_input=settings_path, directory_receipts={}, configuration_intent=None, admission_findings=getattr(self,'admission_findings',[]))
                if self.state['schema'] == 3:
                    from .filesystem_identity import observe_directories
                    st = self.layout.state.stat()
                    self.state['directory_receipts'][str(self.layout.state)] = [st.st_dev,st.st_ino]
                    self.state['directory_filesystem_identity'] = observe_directories([self.layout.state], self.probe)
                save_state(self.layout, self.state)
            if 'settings' in self.state:
                if 'services' in self.state['completed']:
                    self.reconcile_settings_manager()
                from .settings import endpoint_inventory
                self.state['endpoint_findings'] = endpoint_inventory(self.probe,self.state)
                save_state(self.layout,self.state)
                for finding in self.state['endpoint_findings']:
                    print(finding,file=sys.stderr)
            for step in STEPS:
                if step in self.state['completed']:
                    continue
                self.state['pending'] = step
                save_state(self.layout, self.state)
                try:
                    getattr(self, 'step_' + step.replace('-', '_'))(files)
                except Refusal:
                    if 'settings' in self.state:
                        print('Install incomplete at ' + step + '; completed: ' + ','.join(self.state['completed']), file=sys.stderr)
                        if package_inputs:
                            print('After resolving the cause, repeat the same verified package Install command. '
                                  'The installer retains completed steps and requires the same package identity.', file=sys.stderr)
                            raise
                        input_path = self.state.get('settings_input') or '/root/craftcore-'+instance+'-initial.json'
                        print('Edit mode-0600 initial settings input: '+input_path,file=sys.stderr)
                        command = ['/usr/bin/python3','-I','-B',str(scripts/'craftcore'),'--state-root',str(self.layout.state),
                                   'install','--archive',str(archive),'--sha256sums',str(sums),'--instance',instance,
                                   '--config',input_path,'--yes']
                        if accept_license:
                            command.append('--accept-license')
                        print('Resume: '+shlex.join(command),file=sys.stderr)
                        print('For a new input file, use the documented settings JSON or add --print-settings to the same release CLI invocation; no installed launcher/backend is required.',file=sys.stderr)
                    raise
                self.state['completed'].append(step)
                self.state['pending'] = None
                save_state(self.layout, self.state)
            self.state['phase'] = 'installed'
            self.state['schema_level'] = self.state['release']['schema_level']
            save_state(self.layout, self.state)
            if self.state.get('schema') == 3:
                from .admission import settle
                settle(self.layout)
            from .settings import url
            print('Core installed; web: ' + url(self.state, 'web') + ' . Use an SSH tunnel for remote access. '
                  'Provider login is manual; Remote MCP/HTTPS/toolchains are disabled. Run craftcore doctor.')
            return 0

    def claim_directory(self, path, mode):
        from .common import secure
        receipts = self.state['directory_receipts']
        if str(path) in receipts:
            if self.state.get('schema') == 3:
                self.verify_directory_receipts()
                secure(path, directory=True, mode=mode)
                return
            st = secure(path, directory=True, mode=mode)
            if [st.st_dev, st.st_ino] != receipts[str(path)]:
                raise Refusal('Owned destination identity changed; no adoption or permission repair.')
            return
        trusted_parents(path)
        if path == self.layout.root and any(not parent.stat().st_mode & 0o001 for parent in path.parents):
            raise Refusal('Application ancestors must permit nginx worker traversal; choose an unused accessible root before materialization. No ancestor permissions changed.')
        if path.exists() or path.is_symlink():
            raise Refusal('Requested destination is occupied: ' + str(path) + '; edit unused path in --config and Resume.')
        if self.state.get('schema') == 3:
            from .filesystem_identity import prospective
            prospective([path],self.probe)
        # Intent before mkdir; an interrupted claim without a receipt is unknown.
        self.state['directory_intent'] = str(path)
        save_state(self.layout, self.state)
        path.mkdir(mode=mode)
        os.chown(path,0,0,follow_symlinks=False)
        path.chmod(mode)
        sync_directory(path.parent)
        st = path.lstat()
        receipts[str(path)] = [st.st_dev, st.st_ino]
        if self.state.get('schema') == 3:
            from .filesystem_identity import observe_directories
            self.state['directory_filesystem_identity'] = observe_directories(receipts, self.probe)
        self.state['directory_intent'] = None
        save_state(self.layout, self.state)

    def reconcile_settings_manager(self):
        old = self.state.get('settings_reload_old')
        if old is None:
            return False
        from .doctor import services
        # New effective graph is positive settlement evidence, including after a
        # CLI interruption. Never replay an uncertain manager request otherwise.
        try:
            services(self.layout,self.state,self.probe,require_running=False)
        except Refusal:
            if self.state.get('settings_reload_attempted'):
                raise Refusal('Configuration manager reload outcome is unsettled; no blind retry. Inspect the effective own graph privately.') from None
            previous = dict(self.state,settings=old,postgres_port=old['ports']['postgres'])
            inputs = self.source_inputs()
            templates = {path.name:data for path,data,mode in self.service_artifacts(inputs) if path.parent == self.layout.units}
            known = self.state.get('settings_reload_old_units',list(UNIT_NAMES))
            templates.update({path.name:data for path,data,mode in self.service_artifacts(inputs,state=previous)
                              if path.parent == self.layout.units and path.name in known})
            services(self.layout,self.state,self.probe,require_running=False,manager_templates=templates)
            jobs = self.probe.run(['systemctl','list-jobs','--no-legend','--no-pager'])
            if any(name in jobs for name in UNIT_NAMES):
                raise Refusal('Own manager jobs remain; configuration reload is not authorized.')
            self.state['settings_reload_attempted'] = True
            save_state(self.layout,self.state)
            self.run(['systemctl','daemon-reload'])
            services(self.layout,self.state,self.probe,require_running=False)
        self.state['settings_reload_old'] = None
        self.state['settings_reload_old_units'] = []
        self.state['settings_reload_attempted'] = False
        save_state(self.layout,self.state)
        return True

    def source_inputs(self):
        self.verify_source()
        return {name: (record['mode'], read_file(self.release/name, 128*1024*1024, protected=True, mode=record['mode']))
                for name, record in self.state['files'].items()
                if name.startswith('templates/') or name == 'apps/server/app/installation_config.py'}

    def step_directories(self, files):
        if 'settings' in self.state:
            if self.state.get('directory_intent'):
                raise Refusal('Directory creation outcome is unsettled; inspect exact path privately before continuation.')
            errors = []
            for path, mode in ((self.layout.root, 0o755), (self.layout.config, 0o700), (self.layout.backups, 0o700)):
                try:
                    self.claim_directory(path, mode)
                except Refusal as error:
                    errors.append(str(error))
            self.state['path_findings'] = errors
            save_state(self.layout, self.state)
            # Backup storage can be corrected before services; release/builds do
            # not depend on it. Root/config conflicts block dependent preparation.
            for path in (self.layout.root, self.layout.config):
                if str(path) not in self.state['directory_receipts']:
                    raise Refusal(' ; '.join(errors))
            for path, mode in ((self.layout.root/'releases', 0o755), (self.release, 0o755),
                               (self.layout.config/'install-logs', 0o700)):
                self.claim_directory(path, mode)
            for name in (*DIRECTORIES, 'telegram-mtproto', 'upgrade', 'lifecycle'):
                self.claim_directory(self.layout.state/name, 0o700)
            self.state['mtproto_layout'] = 'persistent-v1'
            self.state['mtproto_retained_release'] = None
            save_state(self.layout, self.state)
            return
        for path, mode in ((self.layout.root, 0o755), (self.layout.root / 'releases', 0o755),
                           (self.release, 0o755), (self.layout.config, 0o700),
                           (self.layout.config / 'install-logs', 0o700), (self.layout.backups, 0o700)):
            directory(path, mode)
        for name in (*DIRECTORIES, 'telegram-mtproto', 'upgrade', 'lifecycle'):
            directory(self.layout.state / name, 0o700)
        self.state['mtproto_layout'] = 'persistent-v1'
        self.state['mtproto_retained_release'] = None
        save_state(self.layout, self.state)

    def step_release(self, files):
        from .package_io import ArchiveFiles
        for name in sorted(files):
            destination = self.release / name
            for parent in reversed(destination.relative_to(self.release).parents):
                directory(self.release / parent, 0o755)
            if isinstance(files, ArchiveFiles):
                files.copy(name, destination)
                sync_directory(destination.parent)
            else:
                mode, data = files[name]
                same_file(destination, data, mode)
        self.verify_source()

    def verify_source(self):
        from .package_io import file_hash
        for name, record in self.state['files'].items():
            path = self.release / name
            if file_hash(path, mode=record['mode']) != record['sha256']:
                raise Refusal('Immutable release source changed; refusing continuation.')

    def step_dependencies(self, files):
        self.verify_source()
        from .nul_profiles import begin_generated, finish_generated, checkpoint_generated
        if not begin_generated(self):
            return
        try:
            locks = python_dependency_locks(self.release)
            package_inputs = getattr(self, 'package_inputs', None)
            prepared = package_inputs is not None or '_prepared/frontend.tar' in files
            if prepared:
                from .package_runtime import prepared_locks
                locks = prepared_locks(self.release, locks, package_inputs)
            adapter = self.release / 'apps/mcp-adapter'
            for root in (self.release, adapter):
                self.run(['python3.12', '-m', 'venv', root / '.venv'])
            for root, name in ((self.release, 'backend.lock'), (adapter, 'mcp.lock')):
                interpreter = root / '.venv/bin/python'
                self.run([interpreter, '-m', 'pip', '--isolated', 'install', '--require-hashes',
                          '--no-index', '--no-deps', '--no-cache-dir', '--disable-pip-version-check',
                          '--only-binary=:all:', '-r', locks / 'build.lock'], timeout=900)
                self.run([interpreter, '-m', 'pip', '--isolated', 'install', '--require-hashes',
                          '--no-index', '--no-deps', '--no-cache-dir', '--disable-pip-version-check',
                          '--no-build-isolation', '--only-binary=:all:', '--no-binary=pyaes',
                          '-r', locks / name], timeout=900)
            # Local, release-verified source; dependencies were selected above.
            self.run([adapter / '.venv/bin/python', '-m', 'pip', '--isolated', 'install',
                      '--no-index', '--no-deps', '--no-cache-dir', '--disable-pip-version-check',
                      '--no-build-isolation', adapter], timeout=900)
            if package_inputs is not None:
                package_inputs.materialize_assets(self.release)
                directory(self.release/'node_modules', 0o755)
            elif prepared:
                from .package_runtime import assets
                assets(self.release,'frontend.tar','apps/web/dist-public')
                assets(self.release,'bridge.tar.gz','apps/codex-acp-bridge/node_modules')
                directory(self.release/'node_modules',0o755)
            else:
                for root in (self.release, self.release / 'apps/codex-acp-bridge'):
                    self.run(['npm', 'ci', '--ignore-scripts', '--no-audit', '--no-fund'], cwd=root,
                             env={'HOME': str(self.layout.state / 'home')}, timeout=900)
                self.run(['npm', 'run', 'build:web:public'], cwd=self.release,
                         env={'HOME': str(self.layout.state / 'home')}, timeout=900)
            for root in (self.release, adapter):
                self.probe.run([root / '.venv/bin/python', '-I', '-B', '-m', 'pip', 'check'])
            assets = self.release / 'apps/web/dist-public'
            if not (assets / 'index.html').is_file():
                raise Refusal('Public build has no index.html; inspect the dependency/build logs.')
            for asset in (assets, *assets.rglob('*')):
                if asset.is_symlink():
                    raise Refusal('Unexpected symlink in frontend assets.')
                asset.chmod(0o755 if asset.is_dir() else 0o644)
            self.verify_source()
            # Source caches must be attributable before activation too; never infer
            # ownership later merely from a .pyc filename or adjacent .py source.
            sources = [self.release / name for name in sorted(self.state['files']) if name.endswith('.py')]
            if sources:
                self.run(['python3.12', '-I', '-B', '-c',
                          'import py_compile,sys; [py_compile.compile(p,doraise=True) for p in sys.argv[1:]]',
                          *sources])
            self.verify_source()
            finish_generated(self)
        except BaseException:
            checkpoint_generated(self)
            raise

    def pg(self, action):
        # A7 owns all credential, Compose and Docker lifecycle semantics.
        try:
            self.run([self.release / '.venv/bin/python', '-B', self.release / 'scripts/postgres/provision.py',
                      '--directory', self.layout.config / 'postgres', '--instance', self.state['instance'],
                      '--profile', 'installation', '--port', str(self.state['postgres_port']), action], timeout=150)
        except Refusal as error:
            # Never echo raw stderr. Only an exact code-owned safe report can
            # cross the subprocess boundary, and never settle a live CLI group.
            if self.state.get('command_guard') is None and getattr(self,'command_log',None):
                try:
                    raw = read_file(self.command_log,65536,protected=True,mode=0o600).decode('utf-8')
                    prefix, suffix = 'PostgreSQL provisioning refused: ', ' No cleanup performed.'
                    pg = postgres_module()
                    reasons = [line[len(prefix):-len(suffix)] for line in raw.splitlines()
                               if line.startswith(prefix) and line.endswith(suffix)
                               and line[len(prefix):-len(suffix)] in pg.SAFE_REASONS]
                    if len(reasons) == 1:
                        raise Refusal('PostgreSQL '+action+' instance '+self.state['instance']+' host-port '+str(self.state['postgres_port'])+': '+reasons[0]+' '+str(error)) from None
                except (OSError,UnicodeError):
                    pass
            raise

    def step_postgres_config(self, files):
        self.pg('prepare')
        self.pg('config')
        postgres_values(self.layout, self.state['instance'], self.state['postgres_port'])

    def step_configuration(self, files):
        _, values = postgres_values(self.layout, self.state['instance'], self.state['postgres_port'])
        self.artifact(self.layout.config / 'backend.env', encode_environment(environment(self.layout, values)), 0o400)
        key_path = self.layout.config / 'credential_master_key'
        if key_path.exists() or key_path.is_symlink():
            key = vault_key(self.layout)
        else:
            key = base64.urlsafe_b64encode(os.urandom(32))
        self.artifact(key_path, key, 0o400)
        read_environment(self.layout, values)

    def step_postgres_ready(self, files):
        self.pg('up')
        _, values = postgres_values(self.layout, self.state['instance'], self.state['postgres_port'])
        db_probe(self.probe, self.release, values)

    def service_artifacts(self, files, *, state=None, layout=None):
        from .settings import render
        state, layout = state or self.state, layout or self.layout
        for name in UNIT_NAMES:
            data = files['templates/systemd/'+name][1]
            if 'settings' in state:
                data = render(data, layout, state)
                if name == 'craftcore-mcp-remote.service':
                    data = data.replace(b'UMask=0077', ('UMask=0077\nEnvironment=CRAFTCORE_MCP_REMOTE_PORT='+str(state['settings']['ports']['mcp'])).encode())
            else:
                data = data.replace(b'@INSTANCE@', state['instance'].encode()).replace(b'@PORT@', str(state['postgres_port']).encode())
            if state.get('admission'):
                from .admission import gated
                data = gated(data, layout, name, state['admission'])
            yield layout.units/name, data, 0o644
        nginx = ("user www-data;\npid /run/craftcore-web/nginx.pid;\nerror_log stderr warn;\nevents {}\n"
                 "http { include /etc/nginx/mime.types; access_log off;\n"
                 "client_body_temp_path /run/craftcore-web/client-body;\n"
                 "proxy_temp_path /run/craftcore-web/proxy;\n"
                 "include /opt/craftcore/current/templates/nginx/web.conf; }\n").encode()
        launcher = b'#!/bin/sh\nexec /usr/bin/python3 -I -B /opt/craftcore/current/scripts/craftcore "$@"\n'
        if 'settings' in state:
            nginx = render(nginx, layout, state).replace(str(layout.current/'templates/nginx/web.conf').encode(), str(layout.config/'web.conf').encode())
            launcher = render(launcher, layout, state).replace(b' "$@"', (' --state-root '+str(layout.state)+' "$@"').encode())
            for name in ('web', 'mcp'):
                yield layout.config/(name+'.conf'), render(files['templates/nginx/'+name+'.conf'][1], layout, state), 0o400
        yield layout.config/'nginx.conf', nginx, 0o400
        yield layout.launcher, launcher, 0o755

    def step_services(self, files):
        self.verify_source()
        if self.state.get('schema') == 3 and not self.state.get('admission'):
            from .admission import publish
            self.state['admission'] = publish(self.layout)
            payload = self.state['admission']
            self.state['artifacts'][payload['path']] = dict(sha256=payload['sha256'], mode=0o700)
            save_state(self.layout, self.state)
        from .doctor import service_publication
        manager_templates = None
        old = self.state.get('settings_reload_old')
        if old is not None:
            previous = dict(self.state, settings=old, postgres_port=old['ports']['postgres'])
            known = self.state.get('settings_reload_old_units', list(UNIT_NAMES))
            manager_templates = {path.name: data for path, data, mode in self.service_artifacts(files)
                                 if path.parent == self.layout.units}
            manager_templates.update({path.name: data for path, data, mode in self.service_artifacts(files, state=previous)
                                      if path.parent == self.layout.units and path.name in known})
        service_publication(self.layout, self.state, self.probe, manager_templates=manager_templates)
        if 'settings' in self.state:
            self.claim_directory(self.layout.backups, 0o700)
        if self.layout.current.is_symlink():
            if self.layout.current.readlink() != self.release:
                raise Refusal('current points elsewhere; install cannot switch an existing installation.')
        elif self.layout.current.exists():
            raise Refusal('current is not an installation symlink.')
        else:
            self.layout.current.symlink_to(self.release)
            sync_directory(self.layout.root)
        for path, data, mode in self.service_artifacts(files):
            if 'settings' in self.state and str(path) not in self.state['artifacts'] and (path.exists() or path.is_symlink()):
                raise Refusal('Generated destination is occupied: ' + str(path) + '; no adoption. Correct unused destination in --config.')
            self.artifact(path, data, mode)
        if self.reconcile_settings_manager():
            return
        from .doctor import services
        services(self.layout, self.state, self.probe, require_running=False, manager=False)
        self.run(['systemctl', 'daemon-reload'])

    def step_start(self, files):
        if 'settings' in self.state:
            pg = postgres_module()
            for key in ('backend', 'web'):
                try:
                    pg.probe_port(self.state['settings']['ports'][key])
                except pg.Refusal as error:
                    raise Refusal(key + ' selected loopback endpoint conflict: ' + pg.safe_reason(error)) from None
        # Validate again before first service effects; no restart or enabling MCP.
        self.verify_current()
        self.verify_source()
        self.verify_artifacts()
        _, values = postgres_values(self.layout, self.state['instance'], self.state['postgres_port'])
        read_environment(self.layout, values)
        vault_key(self.layout)
        from .doctor import services
        services(self.layout, self.state, self.probe, require_running=False)
        self.run(['systemctl', 'enable', 'craftcore-postgres.service',
                  'craftcore-backend.service', 'craftcore-web.service'])
        services(self.layout, self.state, self.probe, require_running=False)
        self.run(['systemctl', 'start', 'craftcore-web.service'])

    def step_health(self, files):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                health(url(self.state, 'backend', '/api/health'))
                health(url(self.state, 'web', '/'))
                break
            except (OSError, Refusal):
                time.sleep(1)
        else:
            raise Refusal('Core readiness deadline exceeded; preserve state and inspect service journals, then rerun identical inputs.')
        from .doctor import doctor
        if doctor(self.layout, self.probe, accepting=True, lifecycle_operation=self.state['instance'] if self.state.get('schema')==3 else None):
            raise Refusal('Post-install doctor failed; preserve state and inspect its failed checks before resuming.')
        if self.state.get('schema')==3:
            from .backup import Backup
            database=Backup(self.layout,self.probe).database(self.state,self.release,idle=False)
            self.state['database_structural_catalog']=database['structural_catalog']
            self.state['database_environment']=database['environment']
            save_state(self.layout,self.state)
