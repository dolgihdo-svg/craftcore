"""Standalone stdlib APP start admission. Copied outside releases; never repairs."""
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import sys

APPS = ('craftcore-backend.service', 'craftcore-web.service', 'craftcore-mcp-remote.service')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate control key')
        result[key] = value
    return result


def read(path, limit=1024*1024, mode=None, *, checksum=False):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('aliased control path')
    for parent in path.parents:
        st = parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid or (st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX):
            raise ValueError('unsafe ancestor')
    fd = os.open(path, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        st = os.fstat(stream.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_gid or st.st_nlink != 1
                or st.st_mode & 0o022 or (not checksum and st.st_size > limit)
                or mode is not None and stat.S_IMODE(st.st_mode) != mode):
            raise ValueError('unsafe input')
        if checksum:
            return hashlib.file_digest(stream, 'sha256').hexdigest()
        raw = stream.read(limit+1)
        if len(raw) > limit:
            raise ValueError('oversized input')
        return raw


def document(path):
    return json.loads(read(path, mode=0o600), object_pairs_hook=unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite')))


def process_identity(pid, proc=Path('/proc')):
    # procfs reports size zero; these observations are bounded reads, not files.
    raw = (proc/str(pid)/'stat').read_text()[:65536]
    fields = raw.rsplit(')',1)[1].split()
    if fields[0] in ('Z','X'):
        raise ValueError('dead controller')
    return fields[19]


def verify_directories(state):
    stable = state.get('directory_filesystem_identity')
    for raw, identity in state.get('directory_receipts', {}).items():
        path = Path(raw)
        st = path.lstat()
        if path.resolve() != path or not stat.S_ISDIR(st.st_mode) or st.st_uid or st.st_ino != identity[1]:
            raise ValueError('directory identity differs')
        if stable is None:
            if st.st_dev != identity[0]:
                raise ValueError('unknown legacy filesystem')
            continue
        saved = stable['directories'][raw]
        if st.st_ino != saved['inode'] or st.st_uid != saved['uid'] or st.st_gid != saved['gid'] or stat.S_IMODE(st.st_mode) != saved['mode']:
            # inode is named st_ino by stat, checked separately below.
            raise ValueError('directory ownership differs')
        import subprocess
        result = subprocess.run(['/usr/bin/findmnt','--json','--target',raw,'--output','TARGET,FSTYPE,UUID,MAJ:MIN,FSROOT'],
                                env={'PATH':'/usr/sbin:/usr/bin:/sbin:/bin','LANG':'C.UTF-8'},
                                stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=5,check=True)
        rows = json.loads(result.stdout)['filesystems']
        if len(rows) != 1:
            raise ValueError('ambiguous filesystem')
        observed = rows[0]
        uuid = saved.get('uuid',stable.get('uuid'))
        mountpoint = saved.get('mountpoint',stable.get('mountpoint'))
        if (observed.get('fstype') != 'ext4' or observed.get('fsroot') != '/'
                or observed.get('uuid') != uuid or observed.get('target') != mountpoint
                or observed.get('maj:min') != f'{os.major(st.st_dev)}:{os.minor(st.st_dev)}'
                or 'relative' in saved and str(path.relative_to(mountpoint)) != saved['relative']):
            raise ValueError('filesystem mapping differs')
        mounts = Path('/proc/self/mountinfo').read_text().splitlines()
        for line in mounts:
            fields = line.split(' - ',1)[0].split()
            point = Path(fields[4].replace('\\040',' ').replace('\\011','\t').replace('\\134','\\'))
            if path == point or path in point.parents:
                if str(point) != mountpoint:
                    raise ValueError('nested or substituted mount')


def verify_payload(state_file, payload):
    base=Path(state_file).parent/'lifecycle/admission'/payload
    raw=read(base/'guard.py',2*1024*1024,0o700)
    if sha(raw)!=payload:raise ValueError('payload identity differs')
    header=raw.split(b'\n',1)[0]
    if not header.startswith(b'PG_INPUTS = '):raise ValueError('missing PG input manifest')
    inputs=json.loads(header[len(b'PG_INPUTS = '):],object_pairs_hook=unique)
    if set(inputs)!={'postgres/provision.py','postgres/init-installation.sh','postgres/installation.override.yml','postgres/catalog.py'}:
        raise ValueError('incomplete admission closure')
    for name,checksum in inputs.items():
        if sha(read(base/name,2*1024*1024,0o600))!=checksum:
            raise ValueError('admission PG input differs')
    for directory,expected in ((base,{'guard.py','postgres'}),(base/'postgres',{'provision.py','init-installation.sh','installation.override.yml','catalog.py'})):
        st=directory.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid or st.st_gid or stat.S_IMODE(st.st_mode)!=0o700
                or {p.name for p in directory.iterdir()}!=expected):raise ValueError('unsafe payload closure')
    return base


def postgres(state, paths, base):
    # Read-only A7 functions only. No main/prepare/locked/up, no app import.
    import importlib.util
    import subprocess
    spec=importlib.util.spec_from_file_location('craftcore_admission_postgres',base/'postgres/provision.py')
    pg=importlib.util.module_from_spec(spec);spec.loader.exec_module(pg)
    config=Path(paths['config'])/'postgres'
    values=pg.load(config,pg.identity(state['instance'],'installation',state['postgres_port']))
    if pg.read_private(config/'.env.client')!=pg.encode(pg.client_values(values)):
        raise ValueError('PG client authority differs')
    docker=pg.Docker()
    docker.environment.update(PATH='/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                              LANG='C.UTF-8',HOME='/nonexistent',DOCKER_CONFIG='/nonexistent',NO_PROXY='*')
    args=pg.compose_args(config,values,Path(paths['root'])/'current/docker-compose.yml',None)
    pg.validated_compose(docker,args,values,None)
    if pg.check_resources(values,docker.snapshot(),None,port_probe=lambda _:None)!='healthy':
        raise ValueError('own PG is unsafe or unhealthy')
    expected=state.get('database_structural_catalog')
    if state.get('phase')=='installed' and expected is None:
        raise ValueError('missing installed structural database authority')
    code=read(base/'postgres/catalog.py',2*1024*1024,0o600).decode('utf-8')+'\n'+"""import os,psycopg,json,sys
with psycopg.connect(os.environ['DATABASE_URL'],connect_timeout=5,options='-c default_transaction_read_only=on -c statement_timeout=5000') as c:
 assert c.execute('SELECT current_database(),current_user').fetchone()==(os.environ['POSTGRES_DB'],os.environ['POSTGRES_USER'])
 assert c.execute('SELECT rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls FROM pg_roles WHERE rolname=current_user').fetchone()==(False,False,False,False,False)
 assert not c.execute('SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=current_user)').fetchone()
 assert 160000<=c.execute("SELECT current_setting('server_version_num')::int").fetchone()[0]<170000
 observed=inspect_catalog(c)
 environment=observed.pop('database')
 assert len(environment)==1 and len(environment[0])==7
 row=environment[0]
 assert row[0]=='UTF8' and row[3]=='c' and row[4] is None and row[5]==row[6]
 expected=json.loads(sys.stdin.buffer.read(1048577))
 if expected['structural_catalog'] is not None:assert observed==expected['structural_catalog']
 if expected['environment'] is not None:assert environment==expected['environment']
"""
    env=dict(PATH='/usr/bin:/bin',LANG='C.UTF-8',HOME='/nonexistent',NO_PROXY='*',
             POSTGRES_DB=values['POSTGRES_DB'],POSTGRES_USER=values['POSTGRES_USER'],**pg.client_values(values))
    subprocess.run([str(Path(paths['root'])/'current/.venv/bin/python'),'-I','-B','-c',code],env=env,
                   cwd='/',input=json.dumps(dict(structural_catalog=expected,environment=state.get('database_environment'))).encode(),
                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=15,check=True)


def validate_control(state):
    steps=['directories','release','dependencies','postgres-config','configuration','postgres-ready','services','start','health']
    schema=state.get('schema')
    completed=state.get('completed')
    pending=state.get('pending')
    if (type(schema) is not int or schema not in (1,2,3) or state.get('toolchains')!={}
            or state.get('phase') not in ('installing','installed')
            or not isinstance(completed,list) or completed!=steps[:len(completed)] or len(completed)>len(steps)
            or pending is not None and (len(completed)==len(steps) or pending!=steps[len(completed)])
            or state['phase']=='installed' and (completed!=steps or pending is not None)
            or (schema in (2,3))!=('settings' in state)):
        raise ValueError('inconsistent lifecycle state')
    if schema==3:
        settings=state['settings']
        if (type(state.get('config_revision')) is not int or state['config_revision']<1
                or set(settings)!={'application','paths','ports'}
                or set(settings['application'])!={'chat_execution_timeout_seconds','telegram_target_chat_id','wordpress_base_url','wordpress_username'}):
            raise ValueError('inconsistent confirmed configuration')
    inventory=state.get('files')
    if (not isinstance(inventory,dict) or not inventory or not re.fullmatch('[0-9a-f]{64}',state.get('archive_sha256',''))
            or sha((json.dumps(inventory,sort_keys=True,separators=(',',':'))+'\n').encode())!=state.get('inputs_sha256')):
        raise ValueError('inconsistent source inventory')
    for record in inventory.values():
        if (set(record)!={'mode','sha256'} or type(record['mode']) is not int or record['mode'] not in (0o644,0o755)
                or not isinstance(record['sha256'],str) or not re.fullmatch('[0-9a-f]{64}',record['sha256'])):
            raise ValueError('inconsistent source reference')


def check(state_file, unit, payload, *, proc=Path('/proc')):
    if unit not in APPS:
        raise ValueError('unknown APP')
    state_file = Path(state_file)
    raw = read(state_file, 16 * 1024 * 1024, mode=0o600)
    state = json.loads(raw, object_pairs_hook=unique)
    validate_control(state)
    lifecycle=state_file.parent/'lifecycle'
    for child in lifecycle.iterdir():
        if child.name not in ('admission','tools','startup-intent.json'):
            # Public native adoption is unsupported. An uninstall/purge journal
            # cannot authorize an installed APP start, including partial stages.
            raise ValueError('NUL or unknown lifecycle operation blocks startup')
    verify_directories(state)
    settings = state.get('settings', {})
    paths = settings.get('paths', dict(root='/opt/craftcore', config='/etc/craftcore', state=str(state_file.parent), backups='/var/backups/craftcore'))
    if paths['state'] != str(state_file.parent):
        raise ValueError('control root mismatch')
    root = Path(paths['root'])
    version = state['release']['version']
    package = state.get('package_sha256')
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version) or (package is not None and not re.fullmatch('[0-9a-f]{64}', package)):
        raise ValueError('invalid managed release identity')
    release = root/'releases'/(version if package is None else version+'-'+package)
    current = root/'current'
    if not current.is_symlink() or current.readlink() != release or release.resolve() != release:
        raise ValueError('current tuple mismatch')
    operation_path = state_file.parent/'upgrade/operation.json'
    operation = document(operation_path) if operation_path.exists() else None
    admission = state.get('admission')
    overlay = {}
    if operation and operation.get('admission'):
        transition = operation['admission']
        if operation.get('stage') != 'completed' and all(state.get(key) == operation['source'].get(key) for key in ('release', 'archive_sha256', 'inputs_sha256', 'package_sha256')):
            if transition.get('effective_source_state_sha256', transition['source_state_sha256']) != sha(raw):
                raise ValueError('legacy state changed')
            admission = transition['payload']
            overlay = transition['units']
    if not admission or admission.get('sha256') != payload:
        raise ValueError('payload authority differs')
    payload_base=verify_payload(state_file,payload)
    pg_state=state
    if state.get('database_structural_catalog') is None and operation and operation.get('structural_catalog_sha256') is not None:
        if not isinstance(operation.get('id'),str) or not re.fullmatch('[0-9a-f]{32}',operation['id']):
            raise ValueError('invalid operation catalog reference')
        catalog_raw=read(state_file.parent/'upgrade'/operation['id']/'structural-catalog.json',mode=0o600)
        if sha(catalog_raw)!=operation['structural_catalog_sha256']:raise ValueError('operation catalog differs')
        pg_state=dict(state,database_structural_catalog=json.loads(catalog_raw,object_pairs_hook=unique),database_environment=operation.get('database_environment'))
    for name, record in state['files'].items():
        path = Path(name)
        if path.is_absolute() or '..' in path.parts or path.as_posix() != name:
            raise ValueError('source escape')
        if read(release/path, mode=record['mode'], checksum=True) != record['sha256']:
            raise ValueError('source drift')
    for name, record in state['artifacts'].items():
        if name in overlay:
            record = dict(record, sha256=overlay[name]['desired_sha256'])
        # Historical generated membership has the same 48 MiB reader contract.
        path = Path(name)
        receipt = (path.parent == Path(paths['config'])/'install-logs'
                   and re.fullmatch(r'generated-[0-9a-f]{64}(?:\.partial)?\.json',path.name)
                   and set(record)=={'mode','sha256'} and record['mode']==0o600
                   and isinstance(record['sha256'],str) and re.fullmatch('[0-9a-f]{64}',record['sha256']))
        if sha(read(path, 48*1024*1024 if receipt else 1024*1024, record['mode'])) != record['sha256']:
            raise ValueError('owned output drift')
    intent_path = state_file.parent/'lifecycle/startup-intent.json'
    intent = document(intent_path) if intent_path.exists() else None
    unsettled = (state.get('phase') != 'installed' or any(state.get(k) is not None for k in
        ('configuration_intent','restore_intent','directory_intent','settings_reload_old','command_guard'))
        or operation and operation.get('stage') != 'completed'
        or intent and intent.get('status') != 'completed')
    for partial in Path(paths['backups']).glob('*.partial'):
        unsettled = True
    if not unsettled:
        if operation and any(operation['target'].get(k) != state.get(k) for k in ('release','archive_sha256','inputs_sha256','package_sha256')):
            raise ValueError('settled operation tuple differs')
        postgres(pg_state,paths,payload_base)
        return True
    if (not intent or intent.get('status') != 'startup' or unit not in intent['units']
            or intent['state_sha256'] != sha(raw) or intent['current'] != str(release)
            or intent['payload_sha256'] != payload
            or intent['boot_id'] != (proc/'sys/kernel/random/boot_id').read_text().strip()
            or process_identity(intent['controller_pid'], proc) != intent['controller_start_ticks']):
        raise ValueError('no exact live startup permit')
    config_refs={raw:ref for raw,ref in state['artifacts'].items() if Path(paths['config']) in Path(raw).parents}
    config_hash=sha((json.dumps(config_refs,sort_keys=True,separators=(',',':'))+'\n').encode())
    if intent.get('configuration_sha256') != config_hash:
        raise ValueError('configuration permit differs')
    expected_previous='inactive' if intent['kind']=='install' else 'active'
    if set(intent.get('eligible_previous_states',{}))!=set(intent['units']) or any(value!=expected_previous for value in intent['eligible_previous_states'].values()):
        raise ValueError('startup previous states are not eligible')
    if operation and operation.get('admission') and operation['admission'].get('ready') is not True:
        raise ValueError('effective admission is not established')
    if operation and operation.get('stage') != 'completed' and (intent['operation_id'] != operation['id'] or operation['stage'] != 'startup_intent'):
        raise ValueError('operation not eligible for startup')
    if intent['kind'] not in ('install','upgrade','backup','configure','restore'):
        raise ValueError('unsupported startup controller')
    if intent['kind'] == 'configure':
        config = state.get('configuration_intent')
        if not config or config['id'] != intent['operation_id'] or config['phase'] != 'startup':
            raise ValueError('configuration startup is not eligible')
    if intent['kind'] == 'restore':
        restored = state.get('restore_intent')
        if not restored or restored['id'] != intent['operation_id'] or restored['phase'] != 'startup':
            raise ValueError('Restore startup is not eligible')
    if intent['kind'] == 'install' and (state['phase'] != 'installing' or intent['operation_id'] != state['instance']):
        raise ValueError('initial startup is not eligible')
    postgres(pg_state,paths,payload_base)
    return True


def main(argv=None):
    try:
        args = sys.argv[1:] if argv is None else argv
        if len(args) != 3:
            return 1
        check(Path(args[0]), args[1], args[2])
        return 0
    except Exception:
        print('CraftCore APP startup denied: inspect protected lifecycle evidence.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
