#!/usr/bin/env python3
"""A7 PostgreSQL configuration/provisioning boundary. No I/O on import.

Not an installation-state registry: .env.postgres is immutable instance-owned
configuration. The future installer owns install-state.json and lifecycle.
Docker metadata inspection never requests container environment variables.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import struct
import subprocess
import time
from urllib.parse import urlunsplit


class Refusal(RuntimeError):
    """Safe diagnostic; never include raw subprocess output or configuration."""


LABEL = 'io.craftcore.postgres.'
ENVIRONMENT = {'PATH': os.defpath, 'LANG': 'C.UTF-8'}


def identity(instance, profile, port):
    if not isinstance(instance, str) or not re.fullmatch(r'[a-z][a-z0-9-]{2,31}', instance):
        raise Refusal('Instance must match [a-z][a-z0-9-]{2,31}.')
    if profile not in {'installation', 'test'}:
        raise Refusal('An explicit installation or test profile is required.')
    if type(port) is not int or not 1024 <= port <= 65535 or (profile == 'test' and port == 5433):
        raise Refusal('Invalid port or known production test endpoint.')
    canonical = ('install-' if profile == 'installation' else 'test-') + instance
    project = 'craftcore-' + canonical
    return {
        'CRAFTCORE_INSTANCE': canonical,
        'CRAFTCORE_PG_PROFILE': profile,
        'POSTGRES_PORT': str(port),
        'POSTGRES_DB': 'craftcore_' + instance.replace('-', '_') if profile == 'installation' else 'postgres',
        'POSTGRES_USER': 'craftcore_owner' if profile == 'installation' else 'craftcore_test_admin',
        'CRAFTCORE_PG_PROJECT': project,
        'CRAFTCORE_PG_VOLUME': project + '-data',
        'CRAFTCORE_PG_NETWORK': project + '-network',
    }


def generate(expected):
    values = dict(expected, CRAFTCORE_PG_OWNER=secrets.token_hex(32), POSTGRES_PASSWORD=secrets.token_hex(32))
    if values['CRAFTCORE_PG_PROFILE'] == 'test':
        values.update(CRAFTCORE_TEST_PG_ROLE='craftcore_test_user',
                      CRAFTCORE_TEST_PG_DATABASE='craftcore_test_' + values['CRAFTCORE_INSTANCE'][5:].replace('-', '_'),
                      CRAFTCORE_TEST_PG_PASSWORD=secrets.token_hex(32))
    else:
        values.update(POSTGRES_BOOTSTRAP_USER='craftcore_bootstrap', POSTGRES_BOOTSTRAP_PASSWORD=secrets.token_hex(32),
                      CRAFTCORE_PG_INIT_SCRIPT=str(Path(__file__).with_name('init-installation.sh').resolve()))
    return values


def client_values(values):
    port = values['POSTGRES_PORT']
    if values['CRAFTCORE_PG_PROFILE'] == 'test':
        role, pw, db = (values[k] for k in ('CRAFTCORE_TEST_PG_ROLE', 'CRAFTCORE_TEST_PG_PASSWORD', 'CRAFTCORE_TEST_PG_DATABASE'))
        dsn = urlunsplit(('postgresql', f'{role}:{pw}@127.0.0.1:{port}', '/' + db, '', ''))
        return {'CRAFTCORE_TEST_DATABASE_URL': dsn, 'CRAFTCORE_TEST_DATABASE_NAME': db}
    host = '{POSTGRES_USER}:{POSTGRES_PASSWORD}@127.0.0.1:{POSTGRES_PORT}'.format(**values)
    return {'DATABASE_URL': urlunsplit(('postgresql', host, '/' + values['POSTGRES_DB'], '', ''))}


def encode(values):
    return ''.join(f'{key}={value}\n' for key, value in sorted(values.items())).encode('ascii')


def secure_directory(directory):
    if not directory.is_absolute() or '..' in directory.parts or directory != Path(os.path.abspath(directory)):
        raise Refusal('Configuration directory must be an explicit absolute canonical path.')
    for parent in reversed((directory, *directory.parents)):
        if parent == directory and not parent.exists():
            parent.mkdir(mode=0o700)
        st = parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid not in {0, os.geteuid()}:
            raise Refusal('Unsafe configuration directory ownership or symlink.')
        if st.st_mode & 0o022 and not (st.st_uid == 0 and st.st_mode & stat.S_ISVTX):
            raise Refusal('Writable configuration ancestor.')
    st = directory.lstat()
    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise Refusal('Instance configuration directory must be owned by the caller with mode 0700.')


def read_private(path, mode=0o400):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                    or stat.S_IMODE(st.st_mode) != mode or st.st_nlink != 1 or st.st_size > 16384):
                raise Refusal('Unsafe protected configuration file.')
            return stream.read(16385)
    except OSError:
        raise Refusal('Protected configuration is unavailable or unsafe.') from None


def write_private(path, data):
    # Same-directory atomic, no-overwrite publication. No credentials on argv.
    temporary = path.with_name('.' + path.name + '.' + secrets.token_hex(8) + '.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path, follow_symlinks=False)
    finally:
        temporary.unlink()
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


@contextmanager
def instance_lock(project):
    # Ubuntu/Linux host-local kernel lock, shared across configuration paths and
    # UIDs. No listener, filesystem registry, stale PID or persistent state.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as guard:
        try:
            guard.bind('\0craftcore-postgres.v1.' + project)
        except OSError:
            raise Refusal('Instance lifecycle lock busy or unavailable; refusing concurrent provisioning.') from None
        yield


@contextmanager
def locked(directory, project):
    with instance_lock(project):
        with directory_lock(directory):
            yield


@contextmanager
def directory_lock(directory):
    secure_directory(directory)
    fd = os.open(directory / '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != 0o600:
            raise Refusal('Unsafe configuration lock.')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal('Another operation owns this instance configuration.') from None
        if set(p.name for p in directory.iterdir()) - {'.lock', '.env.postgres', '.env.client'}:
            raise Refusal('Unknown or incomplete files in instance directory; manual inspection required.')
        yield
    finally:
        os.close(fd)


def load(directory, expected):
    raw = read_private(directory / '.env.postgres')
    try:
        lines = raw.decode('ascii').splitlines()
        values = dict(line.split('=', 1) for line in lines)
        generated_keys = {'CRAFTCORE_PG_OWNER', 'POSTGRES_PASSWORD'}
        if expected['CRAFTCORE_PG_PROFILE'] == 'installation' and 'POSTGRES_BOOTSTRAP_USER' in values:
            generated_keys |= {'POSTGRES_BOOTSTRAP_USER', 'POSTGRES_BOOTSTRAP_PASSWORD', 'CRAFTCORE_PG_INIT_SCRIPT'}
            if values['POSTGRES_BOOTSTRAP_USER'] != 'craftcore_bootstrap':
                raise ValueError()
            script = Path(values['CRAFTCORE_PG_INIT_SCRIPT'])
            validate_init_script(script)
            if script.read_bytes() != Path(__file__).with_name('init-installation.sh').read_bytes():
                raise ValueError()
        if expected['CRAFTCORE_PG_PROFILE'] == 'test':
            generated_keys |= {'CRAFTCORE_TEST_PG_ROLE', 'CRAFTCORE_TEST_PG_DATABASE', 'CRAFTCORE_TEST_PG_PASSWORD'}
        if len(values) != len(lines) or set(values) != set(expected) | generated_keys:
            raise ValueError()
        if any(values.get(k) != v for k, v in expected.items()):
            raise ValueError()
        for key in generated_keys & {'CRAFTCORE_PG_OWNER', 'POSTGRES_PASSWORD', 'CRAFTCORE_TEST_PG_PASSWORD', 'POSTGRES_BOOTSTRAP_PASSWORD'}:
            if not re.fullmatch('[0-9a-f]{64}', values[key]):
                raise ValueError()
        if expected['CRAFTCORE_PG_PROFILE'] == 'test':
            if values['CRAFTCORE_TEST_PG_ROLE'] != 'craftcore_test_user' or values['CRAFTCORE_TEST_PG_DATABASE'] != 'craftcore_test_' + expected['CRAFTCORE_INSTANCE'][5:].replace('-', '_'):
                raise ValueError()
        if raw != encode(values):
            raise ValueError()
        return values
    except (ValueError, UnicodeError):
        raise Refusal('Configuration identity or credentials invalid; automatic regeneration is forbidden.') from None


class Snapshot(dict):
    """Read-only snapshot with its local daemon observation capability."""
    def __init__(self, values, docker):
        super().__init__(values)
        self.docker = docker


class Docker:
    """Small bounded command boundary, not a Docker orchestration abstraction."""
    def __init__(self, timeout=15):
        self.timeout = timeout
        self.deadline = None
        self.environment = dict(ENVIRONMENT)

    def run(self, args):
        try:
            timeout = self.timeout if self.deadline is None else min(self.timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                raise Refusal('Docker readiness deadline exceeded.')
            result = subprocess.run(['docker', '--context', 'default', *args], capture_output=True, env=self.environment,
                                    cwd='/', timeout=timeout, check=False)
            if result.returncode or len(result.stdout) > 4 * 1024 * 1024:
                raise Refusal('Docker operation failed; no resource absence or readiness can be inferred.')
            return result.stdout.decode('utf-8')
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            raise Refusal('Docker unavailable, timed out or returned invalid output.') from None

    def snapshot(self):
        result = {}
        # index tolerates an absent optional Health key; all required lookups
        # remain strict. A present malformed Health object still fails inspect.
        formats = {
            'volume': '{"Name":{{json .Name}},"Labels":{{json .Labels}},"Driver":{{json .Driver}},"Options":{{json .Options}},"Mountpoint":{{json .Mountpoint}}}',
            'network': '{"Name":{{json .Name}},"Labels":{{json .Labels}},"Driver":{{json .Driver}},"Scope":{{json .Scope}}}',
            'container': '{"Name":{{json .Name}},"Labels":{{json .Config.Labels}},"Image":{{json .Config.Image}},"Mounts":{{json .Mounts}},"Networks":{{json .NetworkSettings.Networks}},"Ports":{{json .HostConfig.PortBindings}},"Restart":{{json .HostConfig.RestartPolicy.Name}},"State":{{json .State.Status}},"Cmd":{{json .Config.Cmd}},"Entrypoint":{{json .Config.Entrypoint}},"Memory":{{json .HostConfig.Memory}},"NanoCpus":{{json .HostConfig.NanoCpus}},"PidsLimit":{{json .HostConfig.PidsLimit}},"Privileged":{{json .HostConfig.Privileged}},"Health":{{if eq (index .State "Health") nil}}null{{else}}{{json .State.Health.Status}}{{end}}}',
        }
        for kind in formats:
            ids = self.run([kind, 'ls', '-aq' if kind == 'container' else '-q']).split()
            if len(ids) > 4096 or len(ids) != len(set(ids)):
                raise Refusal('Docker inventory exceeds the bounded inspection contract.')
            result[kind] = []
            for resource in ids:
                try:
                    item = json.loads(self.run([kind, 'inspect', '--format', formats[kind], resource]))
                    validate_metadata(kind, item)
                    result[kind].append(item)
                except (ValueError, TypeError):
                    raise Refusal('Docker metadata cannot establish resource ownership.') from None
        return Snapshot(result, self)


def validate_metadata(kind, item):
    """Validate shapes before ownership lookups; malformed is never absent.

    Only null (Docker's unset representation), not arbitrary falsey JSON,
    may stand for an empty labels/network/options map.
    """
    if (not isinstance(item, dict) or not isinstance(item.get('Name'), str)
            or not item['Name'] or not isinstance(item.get('Labels', {}), (dict, type(None)))):
        raise Refusal('Docker metadata cannot establish resource ownership.')
    labels = item.get('Labels') or {}
    if not all(isinstance(value, str) for value in labels.values()):
        raise Refusal('Docker labels cannot establish resource ownership.')
    if kind == 'volume' and not isinstance(item.get('Options'), (dict, type(None))):
        raise Refusal('Docker volume options metadata is invalid.')
    if kind == 'container':
        if (not isinstance(item.get('Mounts'), list)
                or not all(isinstance(m, dict) and isinstance(m.get('Type'), str)
                           and bool(m['Type']) for m in item['Mounts'])
                or not isinstance(item.get('Networks'), (dict, type(None)))
                or 'Health' not in item
                or item['Health'] not in (None, 'starting', 'healthy', 'unhealthy')):
            raise Refusal('Docker container metadata cannot establish resource ownership.')


def ownership(values):
    return {LABEL + 'instance': values['CRAFTCORE_INSTANCE'], LABEL + 'profile': values['CRAFTCORE_PG_PROFILE'],
            LABEL + 'owner': values['CRAFTCORE_PG_OWNER'], LABEL + 'contract': '1'}


def check_resources(values, snapshot, init_script, *, fresh=False, port_probe=None):
    expected_names = {'volume': values['CRAFTCORE_PG_VOLUME'], 'network': values['CRAFTCORE_PG_NETWORK'],
                      'container': values['CRAFTCORE_PG_PROJECT'] + '-postgres-1'}
    found = {}
    for kind, resources in snapshot.items():
        for item in resources:
            validate_metadata(kind, item)
            name = item['Name'].lstrip('/')
            labels = item.get('Labels') or {}
            related = (name == expected_names[kind] or labels.get('com.docker.compose.project') == values['CRAFTCORE_PG_PROJECT']
                       or labels.get(LABEL + 'instance') == values['CRAFTCORE_INSTANCE']
                       or labels.get(LABEL + 'owner') == values['CRAFTCORE_PG_OWNER'])
            if kind == 'container':
                related = related or any(m.get('Name') == expected_names['volume'] for m in item.get('Mounts', [])) or expected_names['network'] in (item.get('Networks') or {})
            if not related:
                continue
            if fresh or name != expected_names[kind] or kind in found:
                raise Refusal('Resource collision; no adoption or replacement is allowed.')
            required = dict(ownership(values), **{'com.docker.compose.project': values['CRAFTCORE_PG_PROJECT']})
            required['com.docker.compose.' + {'container': 'service', 'volume': 'volume', 'network': 'network'}[kind]] = {'container': 'postgres', 'volume': 'postgres-data', 'network': 'default'}[kind]
            if any(labels.get(k) != v for k, v in required.items()):
                raise Refusal('Foreign or unverifiable resource ownership; refusing continuation.')
            if kind == 'volume' and (item.get('Driver') != 'local' or item.get('Options')):
                raise Refusal('Only instance-owned local volumes without external driver options are allowed.')
            if kind == 'network' and (item.get('Driver') != 'bridge' or item.get('Scope') != 'local'):
                raise Refusal('Only instance-owned local bridge networks are allowed.')
            found[kind] = item
    container = found.get('container')
    if container:
        if not {'volume', 'network'} <= found.keys():
            raise Refusal('Container exists without its owned volume/network.')
        mounts = container.get('Mounts', [])
        expected_mounts = [('volume', values['CRAFTCORE_PG_VOLUME'], '/var/lib/postgresql/data', True)]
        if 'POSTGRES_BOOTSTRAP_USER' in values:
            expected_mounts.append(('bind', values['CRAFTCORE_PG_INIT_SCRIPT'], '/docker-entrypoint-initdb.d/10-init-installation.sh', False))
        if values['CRAFTCORE_PG_PROFILE'] == 'test':
            expected_mounts.append(('bind', str(init_script), '/docker-entrypoint-initdb.d/10-init-test-database.sh', False))
        for mount in mounts:
            source_key = 'Name' if mount['Type'] == 'volume' else 'Source'
            if (not isinstance(mount.get(source_key), str) or not mount[source_key]
                    or not isinstance(mount.get('Destination'), str) or not mount['Destination']
                    or type(mount.get('RW')) is not bool):
                raise Refusal('Owned container mount metadata is invalid.')
        actual_mounts = [(m.get('Type'), m.get('Name') if m.get('Type') == 'volume' else m.get('Source'), m.get('Destination'), m.get('RW')) for m in mounts]
        if (sorted(actual_mounts) != sorted(expected_mounts) or set(container.get('Networks') or {}) != {values['CRAFTCORE_PG_NETWORK']}
                or container.get('Ports') != {'5432/tcp': [{'HostIp': '127.0.0.1', 'HostPort': values['POSTGRES_PORT']}]}
                or container.get('Image') != 'postgres:16'
                or container.get('Restart') != ('no' if values['CRAFTCORE_PG_PROFILE'] == 'test' else 'unless-stopped')):
            raise Refusal('Owned container configuration differs; automatic recreation is forbidden.')
        # Compose leaves installation command/entrypoint unset: Docker inspect
        # reports the postgres:16 image defaults, not Compose's command:null.
        expected_command = (['postgres', '-c', 'shared_buffers=64MB', '-c', 'max_connections=50']
                            if values['CRAFTCORE_PG_PROFILE'] == 'test' else ['postgres'])
        if container.get('Cmd') != expected_command or container.get('Entrypoint') != ['docker-entrypoint.sh']:
            raise Refusal('Owned container command or entrypoint differs or is unverifiable; refusing continuation.')
        if values['CRAFTCORE_PG_PROFILE'] == 'test' and (container.get('Memory') != 536870912
                or container.get('NanoCpus') != 500000000 or container.get('PidsLimit') != 128
                or container.get('Cmd') != ['postgres', '-c', 'shared_buffers=64MB', '-c', 'max_connections=50']):
            raise Refusal('Test resource limits or server settings differ; refusing continuation.')
        if not isinstance(container.get('State'), str) or container['State'] not in {'created', 'running', 'exited'}:
            raise Refusal('Container is in an unsafe or transitional state.')
        health = container.get('Health')
        if ('Health' not in container or health not in (None, 'starting', 'healthy', 'unhealthy')
                or (container['State'] == 'running' and health is None)):
            raise Refusal('Owned container health metadata is missing or invalid.')
    if found.get('volume'):
        storage_consumers(values, snapshot, found['volume'].get('Mountpoint'))
    elif isinstance(snapshot, Snapshot):
        # Before the first volume creation, exclude exposure of its future local
        # storage too; a foreign bind of Docker's parent is already a consumer.
        root = json.loads(snapshot.docker.run(['info', '--format', '{{json .DockerRootDir}}']))
        prospective = mount_path(root)/'volumes'/values['CRAFTCORE_PG_VOLUME']/'_data'
        if prospective.parent.exists() or prospective.parent.is_symlink():
            raise Refusal('Unowned filesystem exists at prospective PostgreSQL storage; no adoption authorized.')
        table=mount_table(mountinfo_text())
        daemon_view([prospective],table,snapshot.docker)
        storage_consumers(values, snapshot, str(prospective), prospective=True)
    if not container or container['State'] != 'running':
        (port_probe or probe_port)(int(values['POSTGRES_PORT']))
    if not found:
        return 'first-time'
    if container and container['State'] == 'running' and container.get('Health') == 'healthy':
        return 'healthy'
    return 'safe-continuation'


def probe_port(port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(('127.0.0.1', port))
    except OSError:
        raise Refusal('Loopback endpoint is occupied; no host PostgreSQL adoption is allowed.') from None


def validate_init_script(init_script):
    """The rootful Docker daemon bind-mounts this public file, not its parents.

    postgres runs the init script after dropping root. Require read+execute
    for an unrelated UID; caller/root access alone is not evidence of that.
    Secrets and protected configuration never use this permission contract.
    """
    try:
        st = init_script.lstat()
        mode = stat.S_IMODE(st.st_mode)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid not in {0, os.geteuid()}
                or (mode & 0o555) != 0o555 or mode & 0o7022
                or 'system.posix_acl_access' in os.listxattr(init_script, follow_symlinks=False)
                or os.statvfs(init_script).f_flag & os.ST_NOEXEC):
            raise Refusal('Test init script must be a trusted regular file, readable/executable by the container UID, without special bits, group/other writes, ACL or noexec.')
    except OSError:
        raise Refusal('Test init script is unavailable or its access cannot be verified.') from None


def prepare(directory, expected, docker, init_script):
    if expected['CRAFTCORE_PG_PROFILE'] == 'test':
        validate_init_script(init_script)
    with locked(directory, expected['CRAFTCORE_PG_PROJECT']):
        if (directory / '.env.postgres').exists() or (directory / '.env.postgres').is_symlink():
            values = load(directory, expected)
            check_resources(values, docker.snapshot(), init_script)
        else:
            if (directory / '.env.client').exists() or (directory / '.env.client').is_symlink():
                raise Refusal('Orphan client configuration; credential regeneration forbidden.')
            values = generate(expected)
            check_resources(values, docker.snapshot(), init_script, fresh=True)
            write_private(directory / '.env.postgres', encode(values))
        client = directory / '.env.client'
        if client.exists() or client.is_symlink():
            if read_private(client) != encode(client_values(values)):
                raise Refusal('Client configuration differs; refusing to overwrite.')
        else:
            write_private(client, encode(client_values(values)))
        return values


def compose_args(directory, values, base, override):
    args = ['compose', '--project-directory', str(directory), '--env-file', str(directory / '.env.postgres'),
            '-p', values['CRAFTCORE_PG_PROJECT'], '-f', str(base)]
    if values['CRAFTCORE_PG_PROFILE'] == 'test':
        args += ['-f', str(override)]
    elif 'POSTGRES_BOOTSTRAP_USER' in values:
        args += ['-f', str(Path(__file__).with_name('installation.override.yml'))]
    return args


def init_mount_matches(mount, source, target):
    # compose-go serializes CreateHostPath=false with omitempty. Both forms
    # describe the same non-creating read-only bind; unknown options still fail.
    if not isinstance(mount, dict) or mount.get('read_only') is not True:
        return False
    bind = mount.get('bind')
    if not isinstance(bind, dict) or not (bind == {} or
            set(bind) == {'create_host_path'} and bind['create_host_path'] is False):
        return False
    return mount == {'type': 'bind', 'source': str(source), 'target': target,
                     'read_only': True, 'bind': bind}


def validate_compose(document, values, init_script):
    """Fail closed before Compose can act, including in a mapped public tree.

    In particular the legacy repository root Compose can never be used as a
    fallback that addresses its fixed production container or shared volume.
    """
    try:
        if (set(document) != {'name', 'services', 'volumes', 'networks'}
                or document['name'] != values['CRAFTCORE_PG_PROJECT']
                or set(document['services']) != {'postgres'}
                or set(document['volumes']) != {'postgres-data'} or set(document['networks']) != {'default'}):
            raise ValueError()
        volume, network = document['volumes']['postgres-data'], document['networks']['default']
        if (set(volume) - {'name', 'labels'} or set(network) - {'name', 'labels', 'ipam'}
                or volume['name'] != values['CRAFTCORE_PG_VOLUME'] or network['name'] != values['CRAFTCORE_PG_NETWORK']
                or volume['labels'] != ownership(values) or network['labels'] != ownership(values)
                or network.get('ipam', {}) not in ({}, {'config': []})):
            raise ValueError()
        service = document['services']['postgres']
        allowed = {'image', 'restart', 'labels', 'environment', 'ports', 'volumes', 'healthcheck', 'networks', 'entrypoint', 'command'}
        test = values['CRAFTCORE_PG_PROFILE'] == 'test'
        if test:
            allowed |= {'command', 'mem_limit', 'cpus', 'pids_limit', 'logging'}
        if (set(service) - allowed or service['image'] != 'postgres:16' or service.get('entrypoint') is not None
                or (not test and service.get('command') is not None)
                or service['restart'] != ('no' if test else 'unless-stopped') or service['labels'] != ownership(values)
                or set(service['networks']) != {'default'} or service['networks']['default'] not in (None, {})):
            raise ValueError()
        environment = {key: values[key] for key in ('POSTGRES_DB', 'POSTGRES_USER', 'POSTGRES_PASSWORD')}
        if test:
            environment.update({key: values[key] for key in ('CRAFTCORE_TEST_PG_ROLE', 'CRAFTCORE_TEST_PG_PASSWORD', 'CRAFTCORE_TEST_PG_DATABASE')})
        bootstrap = 'POSTGRES_BOOTSTRAP_USER' in values
        if bootstrap:
            environment.update(POSTGRES_USER=values['POSTGRES_BOOTSTRAP_USER'], POSTGRES_PASSWORD=values['POSTGRES_BOOTSTRAP_PASSWORD'],
                CRAFTCORE_APP_ROLE=values['POSTGRES_USER'], CRAFTCORE_APP_PASSWORD=values['POSTGRES_PASSWORD'])
        if service['environment'] != environment:
            raise ValueError()
        ports = service['ports']
        if len(ports) != 1 or ports[0] != {'host_ip': '127.0.0.1', 'published': values['POSTGRES_PORT'], 'target': 5432, 'protocol': 'tcp', 'mode': 'ingress'}:
            raise ValueError()
        mounts = service['volumes']
        if len(mounts) != (2 if test or bootstrap else 1):
            raise ValueError()
        data = next(m for m in mounts if m['target'] == '/var/lib/postgresql/data')
        if (set(data) - {'type', 'source', 'target', 'volume'} or data['type'] != 'volume' or data['source'] != 'postgres-data'
                or data.get('volume', {}) not in ({}, {'nocopy': False})):
            raise ValueError()
        role, db = ('CRAFTCORE_TEST_PG_ROLE', 'CRAFTCORE_TEST_PG_DATABASE') if test else ('POSTGRES_USER', 'POSTGRES_DB')
        if bootstrap:
            role = 'CRAFTCORE_APP_ROLE'
            script = next(m for m in mounts if m['target'] == '/docker-entrypoint-initdb.d/10-init-installation.sh')
            if not init_mount_matches(script, values['CRAFTCORE_PG_INIT_SCRIPT'], '/docker-entrypoint-initdb.d/10-init-installation.sh'):
                raise ValueError()
        health = dict(service['healthcheck'])
        if not isinstance(health.get('test'), list) or len(health['test']) != 2 or not isinstance(health['test'][1], str):
            raise ValueError()
        health['test'] = [health['test'][0], health['test'][1].replace('$$', '$')]
        if health != {'test': ['CMD-SHELL', f'pg_isready -h 127.0.0.1 -U ${{{role}}} -d ${{{db}}}'], 'interval': '5s', 'timeout': '5s', 'retries': 12}:
            raise ValueError()
        if test:
            validate_init_script(init_script)
            script = next(m for m in mounts if m['target'] == '/docker-entrypoint-initdb.d/10-init-test-database.sh')
            if (not init_mount_matches(script, init_script, '/docker-entrypoint-initdb.d/10-init-test-database.sh')
                    or str(service['mem_limit']) != '536870912' or service['cpus'] != 0.5 or service['pids_limit'] != 128
                    or service['command'] != ['postgres', '-c', 'shared_buffers=64MB', '-c', 'max_connections=50']
                    or service['logging'] != {'driver': 'json-file', 'options': {'max-size': '10m', 'max-file': '3'}}):
                raise ValueError()
    except (KeyError, TypeError, ValueError, StopIteration):
        raise Refusal('Effective Compose configuration violates the instance ownership/isolation contract.') from None


def validated_compose(docker, args, values, init_script):
    try:
        document = json.loads(docker.run(args + ['config', '--format', 'json']))
    except ValueError:
        raise Refusal('Compose returned invalid configuration.') from None
    validate_compose(document, values, init_script)


def wait_ready(values, docker, init_script, timeout=60):
    if not 1 <= timeout <= 120:
        raise Refusal('Readiness timeout must be between 1 and 120 seconds.')
    deadline = time.monotonic() + timeout
    previous_deadline = docker.deadline
    docker.deadline = deadline
    try:
        while time.monotonic() < deadline:
            if check_resources(values, docker.snapshot(), init_script) == 'healthy':
                return
            time.sleep(min(1, max(0, deadline - time.monotonic())))
    finally:
        docker.deadline = previous_deadline
    raise Refusal('Readiness deadline exceeded; resources and credentials are preserved.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--instance', required=True)
    parser.add_argument('--profile', required=True, choices=['installation', 'test'])
    parser.add_argument('--port', required=True, type=int)
    parser.add_argument('--timeout', type=int, default=60)
    parser.add_argument('action', choices=['prepare', 'preflight', 'config', 'up', 'wait', 'status'])
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[2]
    base = root / 'distribution/public/docker-compose.yml'
    if not base.is_file():
        base = root / 'docker-compose.yml'  # mapped public installation layout
    override = root / 'scripts/test-postgres/instance.override.yml'
    init_script = root / 'scripts/test-postgres/init-test-database.sh'
    docker = Docker()
    if args.profile == 'test':
        docker.environment['CRAFTCORE_TEST_INIT_SCRIPT'] = str(init_script)
    try:
        expected = identity(args.instance, args.profile, args.port)
        if not 1 <= args.timeout <= 120:
            raise Refusal('Readiness timeout must be between 1 and 120 seconds.')
        if args.profile == 'test':
            validate_init_script(init_script)
        if args.action == 'prepare':
            prepare(args.directory, expected, docker, init_script)
            print('Protected configuration prepared; PostgreSQL was not started.')
            return 0
        with locked(args.directory, expected['CRAFTCORE_PG_PROJECT']):
            values = load(args.directory, expected)
            if read_private(args.directory / '.env.client') != encode(client_values(values)):
                raise Refusal('Client configuration differs.')
            compose = compose_args(args.directory, values, base, override)
            if args.action in {'config', 'up'}:
                # Expanded Compose contains secrets: validate in memory, never print.
                validated_compose(docker, compose, values, init_script)
            if args.action == 'config':
                print('Compose configuration valid (credentials suppressed).')
                return 0
            state = check_resources(values, docker.snapshot(), init_script)
            if args.action == 'up' and state != 'healthy':
                docker.run(compose + ['up', '-d', '--no-recreate', '--no-build', '--pull', 'never', 'postgres'])
            if args.action in {'up', 'wait'}:
                wait_ready(values, docker, init_script, args.timeout)
                print('PostgreSQL container healthy; Test DB identity proof is still required before tests.')
            else:
                print(state)
        return 0
    except (Refusal, OSError) as error:
        # Raw OS/Docker exceptions may contain sensitive input; Refusal is safe.
        reason = safe_reason(error) if isinstance(error, Refusal) else 'Protected configuration operation failed.'
        print('PostgreSQL provisioning refused: ' + reason + ' No cleanup performed.', file=__import__('sys').stderr)
        return 1


def storage_consumers(values, snapshot, mountpoint, *, prospective=False):
    """Reject every foreign host-storage exposure, including stopped consumers.

    Names/labels and the container's networks are not a negative ownership proof.
    Docker Mounts.Source is interpreted only against the local, stable host mount
    namespace. Unresolvable paths/metadata are never evidence of disjointness.
    """
    own = values['CRAFTCORE_PG_PROJECT'] + '-postgres-1'
    sources = []
    for container in snapshot['container']:
        if container['Name'].lstrip('/') == own:
            continue  # check_resources independently proved its exact contract.
        for mount in container['Mounts']:
            kind = mount['Type']
            if kind == 'tmpfs':
                if mount.get('Source') not in (None, '') or not isinstance(mount.get('Destination'), str) or type(mount.get('RW')) is not bool:
                    raise Refusal('Inconsistent foreign tmpfs metadata.')
                continue
            if kind not in {'bind', 'volume'}:
                raise Refusal('Unknown foreign mount type; database storage exclusivity is unverified.')
            if (not isinstance(mount.get('Source'), str) or not mount['Source']
                    or not isinstance(mount.get('Destination'), str) or not mount['Destination'].startswith('/')
                    or type(mount.get('RW')) is not bool):
                raise Refusal('Incomplete foreign mount metadata; cannot exclude a PostgreSQL storage consumer.')
            sources.append(mount['Source'])
    if any(c.get('Privileged') is True or any(m.get('Source') in ('/var/run/docker.sock','/run/docker.sock') for m in c['Mounts']) for c in snapshot['container'] if c['Name'].lstrip('/') != own):
        print('Warning: foreign workload has elevated host authority; observed resource checks do not prevent future privileged writes.', file=__import__('sys').stderr)
    if not sources:
        return
    table_raw = mountinfo_text()
    table = mount_table(table_raw)
    volume = observed_source(mountpoint)[0] if prospective else storage_path(mountpoint)
    volume_identity = observed_source(mountpoint) if prospective else storage_inode(volume)
    volume_extents = storage_extents(volume, table)
    observed = []
    paths = [volume]
    for raw in sources:
        path, proof = observed_source(raw)
        observed.append((raw, path, proof))
        paths.append(path)
        if path_overlap(volume, path):
            raise Refusal('Foreign bind/volume consumer overlaps dedicated PostgreSQL storage; no removal authorized.')
        for device, root in storage_extents(path, table, namespace_objects=True):
            if any(device == other and path_overlap(root, target) for other, target in volume_extents):
                raise Refusal('Foreign mount alias/parent exposes PostgreSQL storage; no removal authorized.')
    if isinstance(snapshot, Snapshot):
        daemon_view([volume,*[Path(raw) for raw,path,proof in observed]], table, snapshot.docker)
    if ((observed_source(mountpoint) if prospective else storage_inode(volume)) != volume_identity or
            (observed_source(mountpoint)[0] if prospective else storage_path(mountpoint)) != volume or
            storage_proof(paths, mount_table(mountinfo_text()), protected_count=1) != storage_proof(paths, table, protected_count=1) or
            any(observed_source(raw) != (path, proof) for raw, path, proof in observed)):
        raise Refusal('Host mount/path evidence changed while inspecting storage consumers.')


def path_overlap(a, b):
    return a == b or a in b.parents or b in a.parents


def storage_path(raw):
    if (not isinstance(raw, str) or not raw.startswith('/')
            or any(ord(c) < 32 or ord(c) == 127 for c in raw)):
        raise Refusal('Missing or unsafe host storage path.')
    try:
        path = Path(raw).resolve(strict=True)
        before = path.stat()
        if stat.S_ISBLK(before.st_mode):
            raise Refusal('Raw block-device exposure cannot establish database storage isolation.')
        if Path(raw).resolve(strict=True) != path:
            raise Refusal('Host storage path changed during resolution.')
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_mode) != (after.st_dev, after.st_ino, after.st_mode):
            raise Refusal('Host storage inode changed during inspection.')
        return path
    except (OSError, RuntimeError):
        raise Refusal('Unresolved/inaccessible host mount source; no disjointness inferred.') from None


def storage_inode(path):
    try:
        value = path.stat()
        return value.st_dev, value.st_ino, value.st_mode
    except OSError:
        raise Refusal('Host storage identity became unavailable.') from None


def mountinfo_text():
    try:
        with Path('/proc/self/mountinfo').open('r',errors='surrogateescape') as stream:
            data = stream.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise Refusal('Host mount inventory exceeds bounds.')
        return data
    except OSError:
        raise Refusal('Host mount relationships are unavailable.') from None


class Mount(tuple):
    """Three-field extent compatibility plus kernel mapping provenance."""
    def __new__(cls, device, root, point, *, ident, parent, filesystem, options):
        value = super().__new__(cls, (device, root, point))
        value.ident, value.parent = ident, parent
        value.filesystem, value.options = filesystem, options
        return value


def mount_path(value):
    if re.search(r'\\(?!040|011|012|134)', value):
        raise Refusal('Ambiguous mountinfo path.')
    value = re.sub(r'\\(040|011|012|134)', lambda m: chr(int(m[1], 8)), value)
    if not value.startswith('/') or '..' in Path(value).parts:
        raise Refusal('Ambiguous mountinfo path.')
    return Path(os.path.normpath(value))


def mount_table(raw):
    result, ids = [], set()
    if len(raw) > 2 * 1024 * 1024:
        raise Refusal('Host mount inventory exceeds bounds.')
    for line in raw.splitlines():
        fields = line.split()
        try:
            separator = fields.index('-')
            if (separator < 6 or len(fields) != separator + 4 or not fields[0].isdigit()
                    or not fields[1].isdigit() or fields[0] in ids
                    or not re.fullmatch(r'[0-9]+:[0-9]+', fields[2])):
                raise ValueError()
            ids.add(fields[0])
            root = (Path(fields[3]) if fields[separator + 1] == 'nsfs'
                    and re.fullmatch(r'(?:net|mnt|pid|pid_for_children|user|uts|ipc|cgroup|time|time_for_children):\[[0-9]+\]', fields[3])
                    else mount_path(fields[3]))
            result.append(Mount(fields[2], root, mount_path(fields[4]), ident=fields[0],
                parent=fields[1], filesystem=fields[separator+1], options=fields[separator+3]))
        except (ValueError, IndexError):
            raise Refusal('Incomplete or ambiguous host mountinfo.') from None
    if not any(point == Path('/') for _, _, point in result):
        raise Refusal('Mount namespace root is unverified.')
    return result


def relevant_mounts(path, table):
    parents = [entry for entry in table if entry[2] == path or entry[2] in path.parents]
    if not parents:
        raise Refusal('Host path has no proven filesystem mapping.')
    depth = max(len(entry[2].parts) for entry in parents)
    selected = [entry for entry in parents if len(entry[2].parts) == depth]
    if len(selected) != 1:
        raise Refusal('Stacked mount identity is ambiguous for database storage.')
    nested = [entry for entry in table if path in entry[2].parents]
    if len({entry[2] for entry in nested}) != len(nested):
        raise Refusal('Ambiguous nested mount exposure.')
    return selected + nested


def storage_extents(path, table, _visited=(), *, backing_table=None, namespace_objects=False):
    if len(_visited) > 32 or path in _visited:
        raise Refusal('Relevant overlay mapping is cyclic or exceeds bounds.')
    result = []
    for entry in relevant_mounts(path, table):
        device, root, point = entry
        filesystem=getattr(entry,'filesystem',None)
        if filesystem is not None and filesystem not in {'ext2','ext3','ext4','xfs','btrfs','zfs','tmpfs','ramfs','devtmpfs','devpts','proc','sysfs','cgroup','cgroup2','nsfs','overlay','squashfs','erofs','hugetlbfs','mqueue','bpf','securityfs','debugfs','tracefs','pstore','efivarfs','configfs','fusectl'}:
            raise Refusal('Relevant filesystem projection is unsupported; no storage disjointness inferred.')
        if not root.is_absolute():
            # Only foreign-source proofs may represent an opaque namespace
            # object. Protected paths (and overlay backing paths) stay strict.
            # Retain its device/object identity for the repeated proof; this is
            # not a filesystem root or an alias into regular PGDATA storage.
            if (not namespace_objects or filesystem != 'nsfs'
                    or (point in path.parents)):
                raise Refusal('Namespace object overlaps protected storage mapping.')
            result.append((device, root))
            continue
        relative = path.relative_to(point) if point == path or point in path.parents else Path('.')
        projected = root / relative
        result.append((device, projected))
        if getattr(entry, 'filesystem', None) == 'overlay':
            options = {}
            for option in entry.options.split(','):
                key, _, value = option.partition('=')
                if key in options:
                    raise Refusal('Relevant overlay mapping is ambiguous.')
                options[key] = value
            layers = options.get('lowerdir', '').split(':')
            if options.get('upperdir'):
                layers.append(options['upperdir'])
            if not layers or len(layers) > 128 or any(not layer for layer in layers):
                raise Refusal('Relevant overlay backing paths are unavailable.')
            for layer in layers:
                backing = mount_path(layer) / projected.relative_to('/')
                # Backing paths must be visible in this namespace. A device
                # number different from PGDATA is never a disjointness proof.
                anchor = backing
                while not anchor.exists() and anchor != anchor.parent:
                    anchor = anchor.parent
                if not mount_path(layer).exists() or anchor.resolve() != anchor:
                    raise Refusal('Relevant overlay backing paths are unavailable.')
                result.extend(storage_extents(backing, backing_table if backing_table is not None else table, (*_visited, path)))
                if len(result) > 4096:
                    raise Refusal('Relevant overlay mapping exceeds bounds.')
    return sorted(set(result), key=lambda value: (value[0], str(value[1])))


def storage_proof(paths, table, *, backing_table=None, protected_count=None):
    """Only relevant graph/overlay mappings; unrelated mount churn is harmless."""
    result=[]
    for index, path in enumerate(paths):
        if protected_count is not None and index >= protected_count:
            extents = storage_extents(path, table, backing_table=backing_table, namespace_objects=True)
        else:
            extents=(storage_extents(path,table) if backing_table is None else
                     storage_extents(path,table,backing_table=backing_table))
        records=[([e[0],str(e[1]),str(e[2])],getattr(e,'ident',None),getattr(e,'parent',None),
                  getattr(e,'filesystem',None),getattr(e,'options',None)) for e in relevant_mounts(path,table)]
        result.append((str(path),[(device,str(root)) for device,root in extents],records))
    return result


def namespace_source(process, raw):
    """Resolve path/links under a daemon root using fd-relative O_PATH only."""
    if not isinstance(raw,str) or not raw.startswith('/') or len(raw) > 4096:
        raise Refusal('Relevant daemon source path is invalid.')
    pending = list(Path(raw).parts[1:])
    descriptors = [os.open(process/'root',os.O_PATH|os.O_DIRECTORY)]
    resolved, links = [], 0
    try:
        while pending:
            part = pending.pop(0)
            if part == '..':
                if resolved:
                    resolved.pop();os.close(descriptors.pop())
                continue
            if part in ('', '.'):
                continue
            try:
                child = os.open(part,os.O_PATH|os.O_NOFOLLOW,dir_fd=descriptors[-1])
            except FileNotFoundError:
                path = Path(os.path.normpath('/'+'/'.join([*resolved,part,*pending])))
                st = os.fstat(descriptors[-1])
                return path, ('/'+'/'.join(resolved),(st.st_dev,st.st_ino,st.st_mode),False)
            st = os.fstat(child)
            if stat.S_ISLNK(st.st_mode):
                os.close(child)
                links += 1
                if links > 40:
                    raise Refusal('Relevant daemon source alias resolution exceeds bounds.')
                target = os.readlink(part,dir_fd=descriptors[-1])
                if target.startswith('/'):
                    while len(descriptors)>1:os.close(descriptors.pop())
                    resolved=[]
                parts=Path(target).parts[1:] if target.startswith('/') else Path(target).parts
                pending=[*parts,*pending]
                continue
            descriptors.append(child);resolved.append(part)
            if pending and not stat.S_ISDIR(st.st_mode):
                raise Refusal('Relevant daemon source has a special/non-directory ancestor.')
        st=os.fstat(descriptors[-1])
        return Path('/'+'/'.join(resolved)),('/'+'/'.join(resolved),(st.st_dev,st.st_ino,st.st_mode),True)
    finally:
        for descriptor in reversed(descriptors):os.close(descriptor)


def systemd_docker_properties(unit, *keys):
    command = ['/usr/bin/systemctl', 'show', unit, *(f'--property={key}' for key in keys)]
    try:
        result = subprocess.run(command, env=ENVIRONMENT, capture_output=True, timeout=5, check=True)
    except (subprocess.SubprocessError, OSError):
        raise Refusal('Cannot verify the local Docker service and socket units.') from None
    if len(result.stdout) > 4096:
        raise Refusal('Invalid local Docker unit properties.')
    pairs = [line.split('=', 1) for line in result.stdout.decode().splitlines()]
    result = dict(pairs)
    if len(pairs) != len(keys) or set(result) != set(keys):
        raise Refusal('Invalid local Docker unit properties.')
    return result


def listener_descriptors(process, listeners):
    observed = set()
    for fd in (process/'fd').iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        if target in listeners:
            observed.add(target)
    return observed


def socket_activated_dockerd(endpoint):
    """Prove systemd's listening socket is held by the local rootful dockerd."""
    service = systemd_docker_properties('docker.service', 'MainPID', 'ActiveState', 'ControlGroup')
    activation = systemd_docker_properties('docker.socket', 'ActiveState', 'Listen', 'Triggers')
    pid = int(service['MainPID'])
    group = service['ControlGroup']
    if (pid <= 1 or service['ActiveState'] != 'active' or group != '/system.slice/docker.service'
            or activation['ActiveState'] != 'active' or activation['Triggers'] != 'docker.service'
            or activation['Listen'] not in {f'{name} (Stream)' for name in ('/run/docker.sock','/var/run/docker.sock')}):
        raise Refusal('Docker socket activation is outside the supported local service contract.')
    process = Path('/proc')/str(pid)
    program = Path('/usr/bin/dockerd')
    mode = program.stat()
    if (mode.st_uid or mode.st_mode & 0o022 or not stat.S_ISREG(mode.st_mode)
            or not (process/'exe').samefile(program) or process.stat().st_uid
            or not any(line.rsplit(':', 1)[-1] == group for line in (process/'cgroup').read_text().splitlines())):
        raise Refusal('Docker service process identity differs.')
    path = Path(endpoint).resolve(strict=True)
    info = path.lstat()
    if path != Path('/run/docker.sock') or info.st_uid or not stat.S_ISSOCK(info.st_mode):
        raise Refusal('Unexpected Docker socket location or ownership.')
    listeners = set()
    with Path('/proc/net/unix').open(encoding='ascii', errors='surrogateescape') as records:
        for record in records:
            fields = record.split(maxsplit=7)
            if (len(fields) == 8 and fields[7].strip() in ('/run/docker.sock', '/var/run/docker.sock')
                    and fields[3:6] == ['00010000', '0001', '01'] and fields[6].isdigit()):
                listeners.add('socket:['+fields[6]+']')
    # WSL may expose another distribution's /run/docker.sock in the kernel
    # table. The listener must be held by this PID 1 and this daemon, uniquely.
    manager = listener_descriptors(Path('/proc/1'), listeners)
    if len(manager) != 1 or listener_descriptors(process, listeners) & manager != manager:
        raise Refusal('The local Docker daemon does not hold a uniquely attributable socket from systemd.')
    return pid, next(iter(manager)), info.st_dev, info.st_ino


def daemon_view(paths, table, docker, *, protected_count=1):
    """Compare protected identity and actual relevant source relationships only."""
    try:
        endpoint=json.loads(docker.run(['context','inspect','default','--format','{{json .Endpoints.docker.Host}}']))
        if endpoint not in ('unix:///var/run/docker.sock','unix:///run/docker.sock'):
            raise Refusal('Only the local rootful Docker socket is supported for storage proofs.')
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as peer:
            peer.settimeout(3);peer.connect(endpoint.removeprefix('unix://'))
            pid, uid, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
            if uid != 0 or pid < 1:
                raise Refusal('Docker daemon identity is unavailable for storage proofs.')
            activation = socket_activated_dockerd(endpoint.removeprefix('unix://')) if pid == 1 else None
            process = Path('/proc')/str(activation[0] if activation is not None else pid)
            def identity():
                return (str((process/'ns/mnt').readlink()),(process/'stat').read_text().rpartition(')')[2].split()[19])
            before=identity();daemon=mount_table((process/'mountinfo').read_text(errors='surrogateescape'))
            observed=[namespace_source(process,str(path)) for path in paths]
            protected=[]
            for index,path in enumerate(paths[:protected_count]):
                resolved,proof=observed[index]
                if (storage_extents(resolved,daemon,backing_table=table) != storage_extents(path,table)
                        or observed_source(str(path))[1] != proof):
                    raise Refusal('Relevant caller/daemon mount mappings differ; no storage effects authorized.')
                protected.extend(storage_extents(resolved,daemon,backing_table=table))
            for resolved,proof in observed[protected_count:]:
                if any(path_overlap(resolved, value[0]) for value in observed[:protected_count]):
                    raise Refusal('Foreign daemon namespace source exposes protected storage.')
                extents=storage_extents(resolved,daemon,backing_table=table,namespace_objects=True)
                if any(d==other and path_overlap(a,b) for d,a in extents for other,b in protected):
                    raise Refusal('Foreign daemon namespace source exposes protected storage.')
            relevant=[value[0] for value in observed]
            if (identity()!=before or [namespace_source(process,str(path)) for path in paths]!=observed
                    or storage_proof(relevant,mount_table((process/'mountinfo').read_text(errors='surrogateescape')),backing_table=table,protected_count=protected_count) != storage_proof(relevant,daemon,backing_table=table,protected_count=protected_count)):
                raise Refusal('Relevant Docker namespace evidence changed during inspection.')
            if activation is not None and socket_activated_dockerd(endpoint.removeprefix('unix://')) != activation:
                raise Refusal('Docker socket or activation identity changed during inspection.')
    except (OSError,ValueError,IndexError,TypeError):
        raise Refusal('Relevant Docker namespace proof is unavailable; no storage effects authorized.') from None


def observed_source(raw):
    """Resolve even a missing stopped bind source, anchored in an existing parent."""
    if not isinstance(raw, str) or not raw.startswith('/') or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise Refusal('Missing or unsafe host storage path.')
    try:
        path = Path(raw).resolve(strict=False)
        anchor = path
        while not anchor.exists() and not anchor.is_symlink():
            anchor = anchor.parent
        anchor = storage_path(str(anchor))
        return path, (str(anchor), storage_inode(anchor), path.exists())
    except (OSError, RuntimeError):
        raise Refusal('Unresolved/inaccessible host mount source; no disjointness inferred.') from None


# Code-owned safe diagnostics: arbitrary exception text is never an output channel.
SAFE_REASONS = frozenset(('Ambiguous Purge volume.',
 'Ambiguous dedicated runtime identity.',
 'Ambiguous mountinfo path.',
 'Ambiguous nested mount exposure.',
 'An explicit installation or test profile is required.',
 'Another operation owns this instance configuration.',
 'Client configuration differs.',
 'Client configuration differs; refusing to overwrite.',
 'Compose returned invalid configuration.',
 'Configuration directory must be an explicit absolute canonical path.',
 'Configuration identity or credentials invalid; automatic regeneration is forbidden.',
 'Container exists without its owned volume/network.',
 'Container is in an unsafe or transitional state.',
 'Dedicated PostgreSQL storage version is unverified.',
 'Dedicated runtime reappeared after Uninstall; Purge cannot stop or remove it.',
 'Docker container metadata cannot establish resource ownership.',
 'Docker daemon identity is unavailable for storage proofs.',
 'Docker daemon/context changed during Purge inspection.',
 'Docker inventory changed during Purge inspection.',
 'Docker inventory exceeds the bounded inspection contract.',
 'Docker labels cannot establish resource ownership.',
 'Docker metadata cannot establish resource ownership.',
 'Docker operation failed; no resource absence or readiness can be inferred.',
 'Docker readiness deadline exceeded.',
 'Docker unavailable, timed out or returned invalid output.',
 'Docker volume options metadata is invalid.',
 'Duplicate Docker evidence key.',
 'Effective Compose configuration violates the instance ownership/isolation contract.',
 'Foreign bind/volume consumer overlaps dedicated PostgreSQL storage; no removal authorized.',
 'Foreign daemon namespace source exposes protected storage.',
 'Foreign mount alias/parent exposes PostgreSQL storage; no removal authorized.',
 'Foreign network attachment; no runtime removal.',
 'Foreign or unverifiable resource ownership; refusing continuation.',
 'Full immutable Docker resource ID is required.',
 'Host mount inventory exceeds bounds.',
 'Host mount relationships are unavailable.',
 'Host mount/path evidence changed while inspecting storage consumers.',
 'Host path has no proven filesystem mapping.',
 'Host storage identity became unavailable.',
 'Host storage inode changed during inspection.',
 'Host storage path changed during resolution.',
 'Incomplete foreign mount metadata; cannot exclude a PostgreSQL storage consumer.',
 'Incomplete or ambiguous host mountinfo.',
 'Inconsistent foreign tmpfs metadata.',
 'Instance configuration directory must be owned by the caller with mode 0700.',
 'Instance lifecycle lock busy or unavailable; refusing concurrent provisioning.',
 'Instance must match [a-z][a-z0-9-]{2,31}.',
 'Invalid port or known production test endpoint.',
 'Invalid uninstall Docker evidence.',
 'Loopback endpoint is occupied; no host PostgreSQL adoption is allowed.',
 'Missing or unsafe host storage path.',
 'Mount namespace root is unverified.',
 'Namespace object overlaps protected storage mapping.',
 'Native uninstall requires the dedicated installation profile.',
 'Only instance-owned local bridge networks are allowed.',
 'Only instance-owned local volumes without external driver options are allowed.',
 'Only the local rootful Docker socket is supported for storage proofs.',
 'Orphan client configuration; credential regeneration forbidden.',
 'Owned container command or entrypoint differs or is unverifiable; refusing continuation.',
 'Owned container configuration differs; automatic recreation is forbidden.',
 'Owned container health metadata is missing or invalid.',
 'Owned container mount metadata is invalid.',
 'Persistent PostgreSQL volume is unavailable; no removal.',
 'PostgreSQL ownership/daemon/config drift; stop without broad cleanup.',
 'PostgreSQL storage owner/layout proof failed.',
 'PostgreSQL storage ownership/layout changed during inspection.',
 'PostgreSQL volume mountpoint evidence disagrees.',
 'Protected configuration is unavailable or unsafe.',
 'Purge volume identity evidence disagrees.',
 'Raw block-device exposure cannot establish database storage isolation.',
 'Readiness deadline exceeded; resources and credentials are preserved.',
 'Readiness timeout must be between 1 and 120 seconds.',
 'Relevant Docker namespace evidence changed during inspection.',
 'Relevant Docker namespace proof is unavailable; no storage effects authorized.',
 'Relevant caller/daemon mount mappings differ; no storage effects authorized.',
 'Relevant daemon source alias resolution exceeds bounds.',
 'Relevant daemon source has a special/non-directory ancestor.',
 'Relevant daemon source path is invalid.',
 'Relevant filesystem projection is unsupported; no storage disjointness inferred.',
 'Relevant overlay backing paths are unavailable.',
 'Relevant overlay mapping exceeds bounds.',
 'Relevant overlay mapping is ambiguous.',
 'Relevant overlay mapping is cyclic or exceeds bounds.',
 'Resource collision; no adoption or replacement is allowed.',
 'Stacked mount identity is ambiguous for database storage.',
 'Test init script is unavailable or its access cannot be verified.',
 'Test init script must be a trusted regular file, readable/executable by the container UID, '
 'without special bits, group/other writes, ACL or noexec.',
 'Test resource limits or server settings differ; refusing continuation.',
 'Unapproved A7 removal operation.',
 'Uninstall Docker evidence exceeds bounds.',
 'Unknown foreign mount type; database storage exclusivity is unverified.',
 'Unknown or incomplete files in instance directory; manual inspection required.',
 'Unowned filesystem exists at prospective PostgreSQL storage; no adoption authorized.',
 'Unresolved/inaccessible host mount source; no disjointness inferred.',
 'Unsafe configuration directory ownership or symlink.',
 'Unsafe configuration lock.',
 'Unsafe protected configuration file.',
 'Unsupported dedicated PostgreSQL execution/security contract.',
 'Unverifiable dedicated network contract.',
 'Unverified Docker daemon/context; no switching or adoption.',
 'Unverified Purge Docker daemon/context.',
 'Unverified local volume storage ownership.',
 'Volume path/mount identity changed during inspection.',
 'Volume was replaced during Purge inspection.',
 'Writable configuration ancestor.'))


def safe_reason(error):
    reason = str(error)
    return reason if type(error) is Refusal and reason in SAFE_REASONS else 'PostgreSQL safety evidence unavailable; inspect protected inputs privately.'


if __name__ == '__main__':
    raise SystemExit(main())
