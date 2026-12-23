"""Small stdlib boundaries shared by install and non-mutating diagnostics."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import urllib.request
from dataclasses import dataclass

sys.dont_write_bytecode = True
CONTROL_STATE_LIMIT = 16 * 1024 * 1024
SOURCE_INVENTORY_LIMIT = 8 * 1024 * 1024
SYSTEM_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
ENV = dict(PATH=SYSTEM_PATH, LANG='C.UTF-8', HOME='/nonexistent',
           PYTHONDONTWRITEBYTECODE='1', DOCKER_CONFIG='/nonexistent',
           NO_PROXY='*', npm_config_update_notifier='false')


class Refusal(RuntimeError):
    """Only static, secret-safe diagnostics may be placed in this exception."""


@dataclass(frozen=True)
class Layout:
    root: Path = Path('/opt/craftcore')
    config: Path = Path('/etc/craftcore')
    state: Path = Path('/var/lib/craftcore')
    backups: Path = Path('/var/backups/craftcore')
    units: Path = Path('/etc/systemd/system')
    launcher: Path = Path('/usr/local/bin/craftcore')

    @property
    def state_file(self):
        return self.state / 'install-state.json'

    @property
    def current(self):
        return self.root / 'current'


def release_path(layout, state):
    version = state['release']['version']
    package = state.get('package_sha256')
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        raise Refusal('Invalid managed release version.')
    if package is not None and (not isinstance(package, str) or not re.fullmatch('[0-9a-f]{64}', package)):
        raise Refusal('Invalid managed release package identity.')
    name = version if package is None else version+'-'+package
    return layout.root/'releases'/name


LAYOUT = Layout()  # Fixed public layout, not a multi-instance/root override API.


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Refusal('Duplicate JSON key; repair the input offline.')
        result[key] = value
    return result


def parse_json(data):
    try:
        return json.loads(data, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(Refusal('Non-finite JSON value.')))
    except (ValueError, UnicodeError, RecursionError):
        raise Refusal('Invalid JSON; repair the input offline.') from None


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def trusted_parents(path):
    if not path.is_absolute() or '..' in path.parts:
        raise Refusal('An absolute canonical path is required.')
    for parent in path.parents:
        st = parent.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or
                (st.st_mode & 0o022 and not (st.st_mode & stat.S_ISVTX))):
            raise Refusal('Unsafe path ancestor; no adoption or permission repair performed.')


def secure(path, *, directory=False, mode=None):
    trusted_parents(path)
    st = path.lstat()
    kind = stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)
    if (not kind or st.st_uid != 0 or st.st_mode & 0o022 or
            (not directory and st.st_nlink != 1) or
            (mode is not None and stat.S_IMODE(st.st_mode) != mode)):
        raise Refusal('Unsafe ownership, type or permissions; inspect the installation offline.')
    return st


def read_file(path, limit=1024 * 1024, *, protected=False, mode=None):
    # File bytes and identity come from one no-follow descriptor.
    before = secure(path, mode=mode) if protected else None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        st = os.fstat(stream.fileno())
        if before is not None and (st.st_dev, st.st_ino, st.st_mode, st.st_uid) != (before.st_dev, before.st_ino, before.st_mode, before.st_uid):
            raise Refusal('Protected input identity changed while opening it.')
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
            raise Refusal('Input must be a bounded regular file without links.')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise Refusal('Input exceeds its size limit.')
        return data


def postgres_module():
    # Bootstrap places scripts/ on sys.path; postgres is its public namespace
    # package. This never imports application stores or private distribution code.
    from postgres import provision
    return provision


def postgres_values(layout, instance, port):
    pg = postgres_module()
    try:
        secure(layout.config / 'postgres', directory=True, mode=0o700)
        values = pg.load(layout.config / 'postgres', pg.identity(instance, 'installation', port))
        if pg.read_private(layout.config / 'postgres/.env.client') != pg.encode(pg.client_values(values)):
            raise Refusal('PostgreSQL client configuration differs; do not regenerate credentials.')
        return pg, values
    except pg.Refusal as error:
        raise Refusal(pg.safe_reason(error)) from None


def environment(layout, values, state=None):
    pg = postgres_module()
    application_values = {key:value for key,value in values.items() if not key.startswith('POSTGRES_BOOTSTRAP_')}
    result = dict(application_values, **pg.client_values(values), HOME=str(layout.state / 'home'), PATH=SYSTEM_PATH,
                CRAFTCORE_CREDENTIAL_MODE='production',
                COMPOSE_PROJECT_NAME=values['CRAFTCORE_PG_PROJECT'],
                COMPOSE_FILE=str(layout.current / 'docker-compose.yml'),
                CRAFTCORE_INSTALL_STATE_FILE=str(layout.state_file),
                CRAFTCORE_SYSTEMD_UNIT_PREFIX='craftcore-',
                CRAFTCORE_PRODUCT_ROOT=str(layout.state / 'products'),
                CRAFTCORE_AGENT_STATE_ROOT=str(layout.state / 'agent-state'),
                ADC_PROJECTS_FILE=str(layout.state / 'platform/projects.json'),
                ADC_UPLOADS_DIR=str(layout.state / 'platform/uploads'))
    if state is None and layout.state_file.exists():
        state = parse_json(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600))
    if state and 'settings' in state:
        from .settings import selected, url
        result.update(CRAFTCORE_BACKEND_URL=url(state, 'backend'),
                      CRAFTCORE_MCP_REMOTE_PORT=str(selected(state)['ports']['mcp']))
    if state and state.get('schema') == 3:
        from .settings import validate_application
        application = validate_application(state['settings']['application'])
        for key, name in (('chat_execution_timeout_seconds', 'CHAT_EXECUTION_TIMEOUT_SECONDS'),
                          ('telegram_target_chat_id', 'TELEGRAM_TARGET_CHAT_ID'),
                          ('wordpress_base_url', 'WORDPRESS_BASE_URL'),
                          ('wordpress_username', 'WORDPRESS_USERNAME')):
            result[name] = '' if application[key] is None else str(application[key])
    return result


def encode_environment(values):
    # A bounded single-line systemd EnvironmentFile subset, never shell syntax.
    lines = []
    for key, value in sorted(values.items()):
        if not re.fullmatch('[A-Z][A-Z0-9_]*', key) or not isinstance(value, str) or any(c in value for c in '\r\n\x00'):
            raise Refusal('Invalid generated environment value.')
        if re.fullmatch(r'[^\s\\\"\']*', value):
            rendered = value
        else:
            rendered = '\"' + value.replace('\\', '\\\\').replace('\"', '\\\"') + '\"'
        lines.append(key + '=' + rendered + '\n')
    return ''.join(lines).encode('utf-8')


def decode_environment_value(value):
    if value.startswith('\"'):
        if len(value) < 2 or not value.endswith('\"'):
            raise ValueError()
        result, i = '', 1
        while i < len(value)-1:
            char = value[i]
            if char == '\\':
                i += 1
                if i >= len(value)-1 or value[i] not in ('\\', '\"'):
                    raise ValueError()
                char = value[i]
            elif char == '\"':
                raise ValueError()
            result += char
            i += 1
        return result
    if any(c in value for c in '\r\n\x00\'\"\\') or value != value.strip():
        raise ValueError()
    return value


def read_environment(layout, values):
    raw = read_file(layout.config / 'backend.env', protected=True, mode=0o400)
    state = parse_json(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600)) if layout.state_file.exists() else None
    try:
        lines = raw.decode('utf-8').splitlines()
        actual = {}
        for line in lines:
            if not line or line.startswith('#'):
                continue
            key, value = line.split('=', 1)
            if key in actual or not re.fullmatch('[A-Z][A-Z0-9_]*', key):
                raise ValueError()
            # Installer emits this deliberately narrow EnvironmentFile subset.
            # Unknown systemd quoting/expansion is never guessed by doctor.
            actual[key] = decode_environment_value(value)
        required = environment(layout, values, state)
        if state and state.get('schema') == 3 and actual != required:
            raise ValueError()
        if any(actual.get(key) != value for key, value in required.items()):
            raise ValueError()
        if 'CRAFTCORE_CREDENTIAL_MASTER_KEY' in actual or 'CREDENTIALS_DIRECTORY' in actual:
            raise ValueError()
        application_keys = {'CHAT_EXECUTION_TIMEOUT_SECONDS','TELEGRAM_TARGET_CHAT_ID','WORDPRESS_BASE_URL','WORDPRESS_USERNAME'} if state and state.get('schema') == 3 else set()
        if any('change-me' in value.lower() for key,value in actual.items() if key not in application_keys):
            raise ValueError()
        return actual
    except (ValueError, UnicodeError):
        raise Refusal('Effective backend.env differs from the installation contract; inspect it privately.') from None


def vault_key(layout):
    raw = read_file(layout.config / 'credential_master_key', 128, protected=True, mode=0o400)
    try:
        if len(raw) != 44 or len(base64.b64decode(raw, altchars=b'-_', validate=True)) != 32:
            raise ValueError()
    except ValueError:
        raise Refusal('Vault key is invalid; restore the original key, never regenerate it.') from None
    return raw


MANAGED_UNITS = ('craftcore-postgres.service', 'craftcore-backend.service',
                 'craftcore-mcp-remote.service', 'craftcore-web.service')
SERVICE_ARRAYS = dict(EnvironmentFiles='a(sb)', LoadCredential='a(ss)',
                     **{k: 'a(sasbttttuii)' for k in
                        ('ExecStart', 'ExecStartPre', 'ExecStop', 'ExecStopPost', 'ExecReload')})


def unit_object(name):
    # systemd's D-Bus path escaping; only fixed managed unit names are accepted.
    if name not in MANAGED_UNITS:
        raise Refusal('Unit metadata scope is not managed by this installer.')
    return '/org/freedesktop/systemd1/unit/' + ''.join(
        c if c.isascii() and c.isalnum() else '_' + format(ord(c), '02x') for c in name)


def unit_metadata(name):
    """Keep collectible inactive-unit metadata alive on one bus connection.

    LoadUnit/RefUnit do not start/enable services or enqueue jobs. Closing this
    connection releases its references, including on parser/validation failure.
    No configurable method, unit scope, service mutation or secret read here.
    """
    from contextlib import contextmanager
    @contextmanager
    def held():
        import ctypes as c
        path = unit_object(name)
        bus = c.c_void_p()
        lib = None
        try:
            lib = c.CDLL('libsystemd.so.0')
            lib.sd_bus_open_system.argtypes = [c.POINTER(c.c_void_p)]
            lib.sd_bus_open_system.restype = c.c_int
            lib.sd_bus_set_method_call_timeout.argtypes = [c.c_void_p, c.c_uint64]
            lib.sd_bus_set_method_call_timeout.restype = c.c_int
            lib.sd_bus_call_method.argtypes = [c.c_void_p, c.c_char_p, c.c_char_p,
                c.c_char_p, c.c_char_p, c.c_void_p, c.POINTER(c.c_void_p), c.c_char_p]
            lib.sd_bus_call_method.restype = c.c_int
            lib.sd_bus_message_read_basic.argtypes = [c.c_void_p, c.c_char, c.c_void_p]
            lib.sd_bus_message_read_basic.restype = c.c_int
            lib.sd_bus_message_unref.argtypes = [c.c_void_p]
            lib.sd_bus_message_unref.restype = c.c_void_p
            lib.sd_bus_flush_close_unref.argtypes = [c.c_void_p]
            lib.sd_bus_flush_close_unref.restype = c.c_void_p
            if lib.sd_bus_open_system(c.byref(bus)) < 0:
                raise Refusal('Systemd metadata connection unavailable.')
            if lib.sd_bus_set_method_call_timeout(bus, 15_000_000) < 0:
                raise Refusal('Systemd metadata timeout could not be bounded.')
            for method in (b'LoadUnit', b'RefUnit'):
                reply = c.c_void_p()
                try:
                    rc = lib.sd_bus_call_method(bus, b'org.freedesktop.systemd1',
                        b'/org/freedesktop/systemd1', b'org.freedesktop.systemd1.Manager',
                        method, None, c.byref(reply), b's', c.c_char_p(name.encode()))
                    if rc < 0:
                        raise Refusal('Systemd managed-unit metadata reference failed.')
                    if method == b'LoadUnit':
                        value = c.c_char_p()
                        if (lib.sd_bus_message_read_basic(reply, b'o', c.byref(value)) <= 0
                                or value.value != path.encode()):
                            raise Refusal('Unexpected managed-unit metadata identity.')
                finally:
                    if reply:
                        lib.sd_bus_message_unref(reply)
        except (OSError, AttributeError):
            if bus and lib is not None:
                lib.sd_bus_flush_close_unref(bus)
                bus = c.c_void_p()
            raise Refusal('Systemd metadata capability unavailable; no service operation authorized.') from None
        except BaseException:
            if bus:
                lib.sd_bus_flush_close_unref(bus)
            raise
        try:
            yield path
        finally:
            lib.sd_bus_flush_close_unref(bus)
    return held()


def service_properties(probe, name, properties, path):
    """Strict show parsing plus authoritative typed array evidence.

    Missing text is not an empty property. Only typed empty-array proof can
    supply an omitted array; credentials always use structured metadata.
    """
    if path != unit_object(name):
        raise Refusal('Managed-unit metadata identity differs.')
    raw = probe.run(['systemctl', 'show', name, *('--property=' + k for k in properties)])
    values = {}
    for line in raw.splitlines():
        if '=' not in line:
            raise Refusal('Malformed effective service evidence.')
        key, value = line.split('=', 1)
        if key not in properties:
            raise Refusal('Unexpected effective service property.')
        if key in values:
            if key != 'ExecStartPre' or not value or not values[key]:
                raise Refusal('Ambiguous effective service properties.')
            values[key] += ' ' + value  # Ordered array rows, never last-value wins.
        else:
            values[key] = value
    for key in properties:
        if key in values and key != 'LoadCredential':
            continue
        if key not in SERVICE_ARRAYS:
            raise Refusal('Incomplete effective service evidence; no service mutation authorized.')
        proof = parse_json(probe.run(['busctl', '--system', '--json=short', 'get-property',
            'org.freedesktop.systemd1', path, 'org.freedesktop.systemd1.Service', key]).encode())
        if (not isinstance(proof, dict) or set(proof) != {'type', 'data'}
                or proof['type'] != SERVICE_ARRAYS[key] or not isinstance(proof['data'], list)):
            raise Refusal('Invalid typed systemd property evidence.')
        if key != 'LoadCredential':
            if proof['data'] != []:
                raise Refusal('Omitted systemd property has nonempty typed evidence.')
            values[key] = ''
            continue
        pairs = proof['data']
        if any(not isinstance(pair, list) or len(pair) != 2
               or any(not isinstance(v, str) or not v or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in v)
                      for v in pair)
               or ':' in pair[0] or not pair[1].startswith('/') for pair in pairs):
            raise Refusal('Invalid structured credential metadata.')
        if len({pair[0] for pair in pairs}) != len(pairs):
            raise Refusal('Duplicate credential metadata.')
        values[key] = ' '.join(pair[0] + ':' + pair[1] for pair in pairs)
    return values


class Probe:
    """Read-only command sites only; no shell, ambient credentials or logs."""
    def hold_unit(self, name):
        return unit_metadata(name)

    def run(self, argv, *, env=None, timeout=15, cwd=Path('/')):
        try:
            command = list(map(str, argv))
            # System-manager peer credential lookup can fail in a private PID
            # namespace. Only these read-only metadata queries retain host
            # PID visibility; filesystem/capability/user isolation is unchanged.
            unit = r'(?:[A-Za-z0-9_.@-]|\\x[0-9A-Fa-f]{2})+\.(?:service|mount|slice)'
            manager_query = (
                command[:2] == ['systemctl', 'show'] and len(command) > 2
                and any(re.fullmatch(r'--property=[A-Za-z][A-Za-z0-9]*', a) for a in command[2:])
                and all(a == '--value' or re.fullmatch(r'--property=[A-Za-z][A-Za-z0-9]*', a)
                        or a == '--timestamp=unix' and '--property=ExecMainStartTimestamp' in command
                        or re.fullmatch(unit, a) for a in command[2:])
            ) or (len(command) == 4 and command[:3] == ['systemd-analyze', '--no-pager', 'dump']
                  and command[3] in {'craftcore-backend.service', 'craftcore-postgres.service',
                                     'craftcore-web.service', 'craftcore-mcp-remote.service'})
            manager_query = manager_query or (
                len(command) == 8 and command[:5] == ['busctl', '--system', '--json=short',
                    'get-property', 'org.freedesktop.systemd1']
                and command[5] in {unit_object(n) for n in MANAGED_UNITS}
                and command[6] == 'org.freedesktop.systemd1.Service'
                and command[7] in SERVICE_ARRAYS)
            manager_query = manager_query or command in (
                ['systemctl', 'list-units', '--type=scope', '--all', '--plain',
                 '--no-legend', '--no-pager', 'craftcore-indep-*.scope'],
                ['systemctl', 'list-jobs', '--no-legend', '--no-pager'])
            if command[0] != 'bwrap':
                # Diagnostic children cannot write persistent host files, even on
                # an unexpected dependency/import path. /tmp is namespace-local.
                command = ['bwrap', '--die-with-parent', *([] if manager_query else ['--unshare-pid']), '--unshare-ipc',
                           '--unshare-uts', '--unshare-user', '--disable-userns', '--cap-drop', 'ALL', '--ro-bind', '/', '/', '--proc', '/proc',
                           '--dev', '/dev', '--tmpfs', '/tmp', '--remount-ro', '/', '--', *command]
            result = subprocess.run(command, cwd=cwd, env=dict(ENV, **(env or {})),
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
            if result.returncode or len(result.stdout) + len(result.stderr) > 1024 * 1024:
                raise Refusal('Capability probe failed; inspect prerequisites or permissions privately.')
            return result.stdout.decode('utf-8').strip()
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise Refusal('Capability probe unavailable or timed out; check prerequisites and permissions.') from None


def namespace_probe(probe):
    # New namespace scratch only; the entire visible host filesystem is RO.
    probe.run(['bwrap', '--unshare-all', '--unshare-user', '--disable-userns', '--die-with-parent',
               '--ro-bind', '/usr', '/usr', '--symlink', 'usr/bin', '/bin',
               '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib64', '/lib64',
               '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp',
               '--cap-drop', 'ALL', '--remount-ro', '/', '/usr/bin/true'])


def prerequisites(probe):
    info = platform.freedesktop_os_release()
    if info.get('ID') != 'ubuntu' or info.get('VERSION_ID') != '24.04' or platform.machine() != 'x86_64':
        raise Refusal('Unsupported platform; Ubuntu 24.04 x86_64 is required.')
    for command in ('python3.12', 'node', 'npm', 'docker', 'nginx', 'git', 'systemctl', 'bwrap', 'ss', 'findmnt'):
        if not shutil.which(command, path=SYSTEM_PATH):
            raise Refusal('Missing prerequisite: ' + command + '; provision it explicitly. Node/Docker sources require owner approval.')
    try:
        probe.run(['python3.12', '-I', '-B', '-c', 'import sys,venv,ensurepip; assert sys.version_info[:2]==(3,12)'])
    except Refusal:
        raise Refusal('Python 3.12 venv/ensurepip prerequisite failed; explicitly provision python3.12-venv on Ubuntu 24.04 and retry. No package was installed.') from None
    if not probe.run(['node', '--version']).startswith('v22.'):
        raise Refusal('Unsupported Node.js version; provision Node.js 22 explicitly.')
    if not probe.run(['npm', '--version']).startswith('10.'):
        raise Refusal('Unsupported npm version; npm 10 is required.')
    probe.run(['git', '--version'])
    probe.run(['nginx', '-v'])
    probe.run(['docker', '--context', 'default', 'version', '--format', '{{.Server.Version}}'])
    probe.run(['docker', '--context', 'default', 'compose', 'version'])
    probe.run(['docker', '--context', 'default', 'image', 'inspect', 'postgres:16', '--format', '{{.Id}}'])
    version = probe.run(['systemctl', 'show', '--property=Version', '--value'])
    if not re.match(r'[0-9]+', version) or int(re.match(r'[0-9]+', version)[0]) != 255:
        raise Refusal('Unsupported or unavailable systemd; systemd 255 is required.')
    import pwd
    pwd.getpwnam('www-data')
    secure(Path('/etc/nginx/mime.types'))
    secure(Path('/usr/sbin/nginx'))
    namespace_probe(probe)


def db_probe(probe, release, values):
    # No application import, store construction, DDL or initialization.
    source = ("import os,psycopg; "
              "c=psycopg.connect(os.environ['DATABASE_URL'],connect_timeout=5,"
              "options='-c default_transaction_read_only=on -c statement_timeout=5000'); "
              "r=c.execute('SELECT current_database(),current_user').fetchone(); "
              "assert r==(os.environ['POSTGRES_DB'],os.environ['POSTGRES_USER']); "
              "v=c.execute(\"SELECT current_setting('server_version_num')::int,pg_encoding_to_char(encoding),datlocprovider,daticulocale,datcollversion,pg_database_collation_actual_version(oid) FROM pg_database WHERE datname=current_database()\").fetchone(); "
              "assert 160000<=v[0]<170000 and v[1:4]==('UTF8','c',None) and v[4]==v[5]; "
              "p=c.execute('SELECT rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls FROM pg_roles WHERE rolname=current_user').fetchone(); "
              "assert p==(False,False,False,False,False); "
              "assert not c.execute('SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=current_user)').fetchone(); c.close()")
    pg = postgres_module()
    probe.run([release / '.venv/bin/python', '-I', '-B', '-c', source],
              env=dict(pg.client_values(values), POSTGRES_DB=values['POSTGRES_DB'], POSTGRES_USER=values['POSTGRES_USER']))


def health(url):
    # No proxy, redirects, credentials or response logging.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(url, timeout=3) as response:
        if response.status != 200:
            raise Refusal('Loopback health failed; inspect installation services.')
        return response.read(65537)
