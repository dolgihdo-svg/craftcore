"""Offline SQL inspection: no app imports/initializers, no plaintext output.

Invoked by the verified release's Python behind the existing read-only Probe.
Mutations are bounded explicitly authorized clean-target Restore helpers:
configuration/key/receipts, initial DB environment and MCP lineage. No history edits.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import sys
import uuid


# Fixed Community schema for this release: main.startup() shared initializers;
# vault_secret_store.initialize() also calls initialize_mcp_profile(). All their
# owning modules are included by distribution/manifest.json. No optional public
# table creator exists in the current included initialization paths.
PUBLIC_TABLES = frozenset({
    'chats', 'messages', 'chat_runs', 'adr_review_evidence',
    'chat_run_provider_attempts', 'model_catalog_entries',
    'model_catalog_refresh_state', 'git_execution_history',
    'postgres_execution_history', 'wordpress_execution_history',
    'vault_secrets', 'mcp_configuration', 'workspace_prompts', 'platform_roles',
    'artifact_milestone_links', 'agent_interaction_session_history',
    'agent_interaction_decision_history', 'workspace_update_proposal_decisions',
    'pending_external_operations', 'terminal_execution_history',
})
PUBLIC_VAULT_TABLES = frozenset({'vault_secrets'})
# Created only by excluded private_integration.initialize_stores() and stores.
# Even empty private tables indicate an unsupported full/private installation.
PRIVATE_TABLES = frozenset({
    'credentials', 'independent_console_settings', 'build_jobs', 'targets',
    'environment_operation_history', 'devices', 'device_pairing_codes',
    'device_connection_challenges', 'device_workspace_bindings',
    'device_operations', 'device_operation_history', 'server_operations',
})


def validate_public_tables(names):
    """One schema boundary shared by SQL inspection and archive verification."""
    if names & PRIVATE_TABLES:
        raise ValueError('unsupported private tables')
    if not PUBLIC_TABLES <= names:
        raise ValueError('missing mandatory public tables')
    if names != PUBLIC_TABLES:
        raise ValueError('unknown application tables')


def inspect(connection, key, *, idle, identity=None):
    from psycopg import sql
    from cryptography.fernet import Fernet
    fernet = Fernet(key)
    version, database, owner = connection.execute(
        'SELECT current_setting(\'server_version_num\')::int,current_database(),current_user').fetchone()
    if identity is None:
        identity = (os.environ['POSTGRES_DB'], os.environ['POSTGRES_USER'])
    if not 160000 <= version < 170000 or (database, owner) != identity:
        raise ValueError('identity')
    if connection.execute('SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database()').fetchone()[0] != owner:
        raise ValueError('database owner')
    reader=globals().get('inspect_catalog')
    if reader is None:
        from craftcore_cli.upgrade_catalog import inspect_catalog as reader
    catalog=reader(connection)
    environment=catalog['database']
    if len(environment) != 1 or len(environment[0]) != 7:
        raise ValueError('database environment')
    encoding, collate, ctype, provider, icu, recorded, actual = environment[0]
    if (encoding != 'UTF8' or provider != 'c' or icu is not None or not collate or not ctype
            or recorded != actual):
        raise ValueError('database environment')
    structural={name:rows for name,rows in catalog.items() if name!='database'}
    # Only initial A7 application ownership; no custom ACLs/roles/extensions.
    if connection.execute("SELECT count(*) FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN ('public','information_schema')").fetchone()[0]:
        raise ValueError('schema')
    if connection.execute("SELECT count(*) FROM pg_extension WHERE extname <> 'plpgsql'").fetchone()[0]:
        raise ValueError('extension')
    if connection.execute("SELECT count(*) FROM pg_auth_members WHERE roleid=(SELECT oid FROM pg_roles WHERE rolname=current_user) OR member=(SELECT oid FROM pg_roles WHERE rolname=current_user)").fetchone()[0]:
        raise ValueError('role membership')
    if connection.execute("SELECT count(*) FROM pg_default_acl").fetchone()[0]:
        raise ValueError('default acl')
    if connection.execute("SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public'").fetchone()[0]:
        raise ValueError('custom routines')
    if connection.execute("SELECT count(*) FROM pg_database WHERE datname=current_database() AND datacl IS NOT NULL").fetchone()[0]:
        raise ValueError('database acl')
    if connection.execute("SELECT count(*) FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl,acldefault('n',n.nspowner))) a WHERE n.nspname='public' AND NOT ((a.grantee=0 AND a.privilege_type='USAGE' AND NOT a.is_grantable) OR a.grantee=n.nspowner)").fetchone()[0]:
        raise ValueError('schema acl')
    if connection.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='public'").fetchone()[0] != 'pg_database_owner':
        raise ValueError('schema owner')
    objects = connection.execute("SELECT c.relname,c.relkind,pg_get_userbyid(c.relowner),c.relacl,c.relrowsecurity,c.relforcerowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' ORDER BY c.relname").fetchall()
    if any(o[2] != owner or o[3] is not None or o[4] or o[5] or o[1] not in ('r','i','S','t') for o in objects):
        raise ValueError('unsupported ownership, ACL or object')
    # Column grants are not represented by relacl.
    if connection.execute("SELECT count(*) FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND a.attacl IS NOT NULL").fetchone()[0]:
        raise ValueError('column acl')
    names = {o[0] for o in objects if o[1] == 'r'}
    validate_public_tables(names)
    gates = {
        'runs': "SELECT count(*) FROM chat_runs WHERE status IS NULL OR status NOT IN ('completed','failed') OR terminal_reason IS NULL",
        'peo': "SELECT count(*) FROM pending_external_operations WHERE state IS NULL OR state NOT IN ('executed_ok','executed_error','executed_timeout','rejected','cancelled')",
        'notifications': "SELECT count(*) FROM chat_runs WHERE completion_notification_state IS NOT NULL AND completion_notification_state NOT IN ('sent','failed','unknown')",
        'connections': "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'",
        'prepared_transactions': "SELECT count(*) FROM pg_prepared_xacts WHERE database=current_database()",
        'provider_attempts': "SELECT count(*) FROM chat_run_provider_attempts WHERE provider_invoked AND completed_at IS NULL",
        'peo_unknown': "SELECT count(*) FROM pending_external_operations WHERE state='executed_timeout' OR (state IN ('executed_ok','executed_error') AND result IS NULL)",
        'subscriptions': "SELECT count(*) FROM pg_subscription WHERE subdbid=(SELECT oid FROM pg_database WHERE datname=current_database())",
    }
    if 'terminal_execution_history' in names:
        gates['terminal_cleanup']="SELECT count(*) FROM terminal_execution_history WHERE cleanup_confirmed IS FALSE OR final_group_alive IS TRUE OR termination_error_category IS NOT NULL"
    counts = {name: connection.execute(query).fetchone()[0] for name, query in gates.items()}
    for gate,count in counts.items():
        if count and (idle or gate!='connections'):
            raise ValueError('gate:'+gate)
    rows = {}
    for name in sorted(names):
        rows[name] = connection.execute(sql.SQL('SELECT count(*) FROM public.{}').format(sql.Identifier(name))).fetchone()[0]
    vault = {}
    for table in sorted(PUBLIC_VAULT_TABLES):
        n = 0
        # Server cursor bounds ciphertext memory to one record, no store import.
        with connection.cursor(name='backup_' + table) as cursor:
            cursor.itersize=1
            cursor.execute(sql.SQL('SELECT secret_ciphertext FROM public.{}').format(sql.Identifier(table)))
            for ciphertext, in cursor:
                bundle = json.loads(fernet.decrypt(bytes(ciphertext)))
                if not isinstance(bundle, dict):
                    raise ValueError('vault bundle')
                n += 1
        if n != rows[table]:
            raise ValueError('vault record count mismatch')
        vault[table] = n
    return dict(server_version_num=version, database=database, owner=owner, environment=environment,
        structural_catalog=structural,non_builtin_roles=connection.execute('SELECT count(*) FROM platform_roles WHERE NOT is_builtin').fetchone()[0],
        objects=[dict(name=o[0], kind=o[1], owner=o[2]) for o in objects],
        row_counts=rows, lifecycle=counts,mcp_lineage=connection.execute('SELECT lineage FROM mcp_configuration WHERE singleton=true').fetchone()[0],
        vault=dict(verified_records=vault, key_sha256=hashlib.sha256(key).hexdigest()))


def recovery_preflight(connection, *, layout=None):
    # Reuse the validated target layout and origin/A7/source/service checks;
    # never start the application to inspect or reconcile it.
    from craftcore_cli.backup import Backup, storage_plan
    from craftcore_cli.common import LAYOUT, postgres_values, vault_key
    operation=Backup(LAYOUT if layout is None else layout)
    state,release=operation.validate(readonly_restore=True)
    operation.state=state
    states=operation.states()
    if any(s['ActiveState']!='inactive' for s in states.values()):
        raise ValueError('applications must be stopped')
    roots,_=storage_plan(operation.layout,release)
    operation.processes(roots,states,release)
    _,values=postgres_values(operation.layout,state['instance'],state['postgres_port'])
    identity = (values['POSTGRES_DB'], values['POSTGRES_USER'])
    return inspect(connection, vault_key(operation.layout), idle=True, identity=identity)


def renew_lineage(connection, expected, *, authorization, layout=None, replacement=None):
    """One exact-profile transaction; no credential/client/history changes.

    Caller owns the SQL transaction/commit. Explicit clean-target authorization,
    stopped verified services, owned target DB and complete idle/Vault inspection
    are required before the only UPDATE. Reusing the source lineage fails closed.
    """
    if os.geteuid()!=0 or authorization!='clean-target-manual-recovery':
        raise ValueError('explicit root recovery authorization required')
    recovery_preflight(connection, layout=layout)
    row = connection.execute('SELECT lineage FROM mcp_configuration WHERE singleton=true FOR UPDATE').fetchone()
    if row != (expected,):
        raise ValueError('lineage changed')
    replacement = replacement or str(uuid.uuid4())
    parsed = uuid.UUID(replacement)
    if parsed.version != 4 or str(parsed) != replacement or replacement == expected:
        raise ValueError('invalid planned Restore lineage')
    connection.execute('UPDATE mcp_configuration SET lineage=%s,revision=revision+1 WHERE singleton=true', (replacement,))
    return replacement


def main():
    # CLI caller supplies validated A7 client values in env, never argv.
    import psycopg
    if os.geteuid() != 0:
        return 1
    try:
        with psycopg.connect(os.environ['DATABASE_URL'], connect_timeout=5,
            options='-c default_transaction_read_only=on -c statement_timeout=60000 -c lock_timeout=3000') as connection:
            connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            result = inspect(connection, Path(os.environ['CRAFTCORE_BACKUP_KEY_FILE']).read_bytes(), idle=os.environ.get('CRAFTCORE_BACKUP_IDLE') == '1')
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as error:
        # Only fixed codes cross the subprocess boundary; neither SQL errors,
        # Fernet exceptions nor ciphertext/plaintext are serialized.
        known={'gate:'+k for k in ('runs','peo','notifications','connections','prepared_transactions','subscriptions','provider_attempts','peo_unknown','build_jobs','terminal_cleanup')}
        known|={'unsupported private tables','missing mandatory public tables','unknown application tables'}
        reason=str(error) if type(error) is ValueError and str(error) in known else 'schema_or_vault_unverified'
        print(json.dumps({'refused':reason}))
        return 0


if __name__ == '__main__':
    raise SystemExit(main())


def restore_settings(state, layout):
    """Legacy schema1 has only the fixed public layout and original APP ports."""
    from craftcore_cli.common import LAYOUT
    from craftcore_cli.settings import selected, PATHS, validate
    if state['schema']==1:
        if layout!=LAYOUT or state.get('mtproto_layout') is not None:
            raise ValueError('unsupported schema1 Restore profile')
        return dict(ports=selected(state)['ports'],paths={k:str(getattr(layout,k)) for k in PATHS})
    return validate(state['settings'])


def restore_plan(layout, source, manifest):
    """Exact archived source to clean target; control/overlay are evidence only."""
    from craftcore_cli.common import release_path
    from craftcore_cli.install import load_state
    from craftcore_cli.common import encoded
    from craftcore_cli.backup_archive import manifest_check, session_layout_check
    manifest_check(manifest)
    target=load_state(layout)
    if (manifest['format_version']!=3 or source.get('phase')!='installed' or target.get('phase')!='installed'
            or source['instance']!=manifest['instance'] or source['schema']!=target['schema']
            or source['schema'] not in (1,2,3) or source['instance']==target['instance']
            or load_state(layout,prospective_bytes=encoded(source))!=source):
        raise ValueError('unsupported Restore source/target schema or identity')
    if source.get('package_sha256') != target.get('package_sha256'):
        raise ValueError('Restore requires the exact source package identity')
    for key,mkey in (('release','release'),('files','source_files'),('inputs_sha256','source_inventory_sha256'),('archive_sha256','source_archive_sha256')):
        if source[key]!=target[key] or source[key]!=manifest[mkey]:
            raise ValueError('Restore requires exact-source target')
    settings=restore_settings(source,layout)
    if settings!=restore_settings(target,layout):
        # Application values may differ on the unused fresh schema3 target.
        if any(settings[k]!=restore_settings(target,layout)[k] for k in ('paths','ports')):
            raise ValueError('Restore paths/ports differ')
    if any(settings['paths'][k]!=str(getattr(layout,k)) for k in settings['paths']):
        raise ValueError('unauthorized Restore target paths')
    legacy=source.get('mtproto_layout') is None
    if (legacy and (source['schema'] not in (1,2) or target.get('mtproto_layout') is not None or 'session_layout' in manifest)
            or not legacy and (source.get('mtproto_layout')!='persistent-v1' or target.get('mtproto_layout')!='persistent-v1'
                              or manifest.get('session_layout')!='persistent-v1')):
        raise ValueError('unsupported Restore session layout')
    session_labels={k for k in manifest['roots'] if k.startswith('telegram_')}
    destination=release_path(layout, source)/'apps/server/.telegram_mtproto_session' if legacy else layout.state/'telegram-mtproto'
    if legacy:
        if source.get('mtproto_retained_release') is not None or target.get('mtproto_retained_release') is not None:
            raise ValueError('conflicting legacy relocation evidence')
        if any(n=='apps/server/.telegram_mtproto_session' or n.startswith('apps/server/.telegram_mtproto_session/') for n in source['files']):
            raise ValueError('session data cannot be immutable source')
        if session_labels not in (set(),{'telegram_0'}):raise ValueError('unknown legacy session roots')
        if session_labels:
            view=dict(manifest,roots=dict(manifest['roots'],telegram_persistent=str(layout.state/'telegram-mtproto')),
                files={('files/telegram_persistent'+k[len('files/telegram_0'):]) if k=='files/telegram_0' or k.startswith('files/telegram_0/') else k:v for k,v in manifest['files'].items()})
            session_layout_check(view)  # Same strict SQLite family/owner/mode contract.
        if destination.exists() or destination.is_symlink():
            raise ValueError('legacy target session destination is occupied')
    elif session_labels!={'telegram_persistent'}:raise ValueError('unknown persistent session roots')
    expected=dict(config=layout.config,installation=layout.state_file,platform=layout.state/'platform',
        products=layout.state/'products',home=layout.state/'home',agent_state=layout.state/'agent-state')
    for key in session_labels:expected[key]=destination
    for key,path in expected.items():
        if manifest['roots'].get(key)!=str(path):raise ValueError('unauthorized archived target path')
    if 'independent_console' in manifest['roots'] and manifest['roots']['independent_console']!=str(layout.state/'independent-console'):
        raise ValueError('unauthorized console target path')
    for label,raw in manifest['roots'].items():
        if not label.startswith('workspace_'):continue
        path=Path(raw)
        mappings=[m for m in manifest['workspaces'] if m['member']=='files/'+label and m['path']==raw]
        protected=(layout.state,layout.root,layout.config,layout.backups,Path('/proc'),Path('/sys'),Path('/dev'),Path('/run'),Path('/etc'),Path('/usr'))
        if (len(mappings)!=1 or path.resolve()!=path or any(path==p or p in path.parents or path in p.parents for p in protected)):
            raise ValueError('unauthorized Workspace target path')
    labels={'platform','products','home','agent_state'}|session_labels
    labels|={k for k in manifest['roots'] if k.startswith('workspace_') or k=='independent_console'}
    if set(manifest['roots'])-labels-{'config','installation','database','database_toc','upgrade_evidence','lifecycle'}:
        raise ValueError('unknown Restore root')
    if not isinstance(manifest['postgres'].get('structural_catalog'),dict) or 'environment' not in manifest['postgres']:
        raise ValueError('new verified database evidence required')
    return dict(session_layout='legacy' if legacy else 'persistent-v1',session_labels=sorted(session_labels),
                session_target=str(destination),data_labels=sorted(labels),settings=settings)


def restore_archive_plan(layout, archive, checksum):
    """Read the hash-verified source state without replaying source authority."""
    import tarfile
    from craftcore_cli.backup_archive import verify_archive
    from craftcore_cli.common import parse_json, digest, CONTROL_STATE_LIMIT
    manifest=verify_archive(archive,checksum)
    raw = None
    with tarfile.open(archive, 'r|') as stream:
        for member in stream:
            if member.name == 'files/installation':
                if not member.isfile() or member.size > CONTROL_STATE_LIMIT:
                    raise ValueError('archived state exceeds reader bound')
                raw = stream.extractfile(member).read(CONTROL_STATE_LIMIT + 1)
                break
            stream.members.clear()
    if raw is None:
        raise ValueError('verified Backup lacks its installation state')
    if digest(raw)!=manifest['files']['files/installation']['sha256']:raise ValueError('archived source state changed')
    source=parse_json(raw)
    return manifest,source,restore_plan(layout,source,manifest)


def restore_session_check(stage, plan):
    """Stopped archive/session format validation, before any target mutations."""
    from craftcore_cli.mtproto import schema_fingerprint
    for label in plan['session_labels']:
        schema_fingerprint(Path(stage)/'files'/label,supported=True)


def historical_target_directories(layout, state, operation):
    """Positive historical Install domain proof, not directory-existence adoption."""
    import stat
    from craftcore_cli.install import Installer, DIRECTORIES
    from craftcore_cli.common import read_file, digest, secure, encoded, postgres_values, vault_key
    restore_settings(state,layout)  # Fixed schema1 layout only.
    if state['schema']!=1 or state.get('admission') is not None:
        raise ValueError('historical target preparation requires original schema1')
    installer=Installer(layout,operation.probe);installer.state=state
    files=installer.source_inputs()  # Actual immutable source membership.
    anchors={}
    for path,data,mode in installer.service_artifacts(files):
        record=state['artifacts'].get(str(path))
        if record!=dict(mode=mode,sha256=digest(data)) or read_file(path,protected=True,mode=mode)!=data:
            raise ValueError('historical target outputs lack source-derived ownership')
        anchors[str(path)]=record
    for path,mode in ((layout.config/'backend.env',0o400),(layout.config/'credential_master_key',0o400)):
        raw=read_file(path,protected=True,mode=mode)
        if state['artifacts'].get(str(path))!=dict(mode=mode,sha256=digest(raw)):
            raise ValueError('historical target credentials/configuration lack Install evidence')
        anchors[str(path)]=state['artifacts'][str(path)]
    # Backup.validate already enforces effective own units, generated env and
    # positive PG container/volume/network ownership. Bind the same PG authority.
    pg,values=postgres_values(layout,state['instance'],state['postgres_port'])
    for name in ('.env.postgres','.env.client'):
        path=layout.config/'postgres'/name
        anchors[str(path)]=dict(mode=0o400,sha256=digest(read_file(path,protected=True,mode=0o400)))
    vault_key(layout)
    lock=layout.config/'postgres/.lock'
    if lock.exists() or lock.is_symlink():secure(lock,mode=0o600)
    if ({p.name for p in layout.root.iterdir()}!={'current','releases'}
            or {p.name for p in (layout.root/'releases').iterdir()}!={state['release']['version']}):
        raise ValueError('historical target prefix contains foreign or prior-release resources')
    directories={layout.root:0o755,layout.root/'releases':0o755,
        installer.release:0o755,layout.state:0o700,layout.config:0o700,
        layout.config/'install-logs':0o700,layout.config/'postgres':0o700,layout.backups:0o700}
    directories.update({layout.state/name:0o700 for name in DIRECTORIES})
    for path,mode in directories.items():
        st=secure(path,directory=True,mode=mode)
        if st.st_gid or path.resolve()!=path:raise ValueError('historical directory owner/location differs')
    # Only the exclusive installation control/data domain is claimable. Fresh
    # Install may leave npm/pip cache in HOME; these are not provider logins.
    if {p.name for p in layout.state.iterdir()}-{'install-state.json',*(n.split('/')[0] for n in DIRECTORIES)}:
        raise ValueError('historical target contains foreign or new control paths')
    if {p.name for p in layout.config.iterdir()}-{'backend.env','credential_master_key','nginx.conf','postgres','install-logs'}:
        raise ValueError('historical configuration domain contains foreign resources')
    if {p.name for p in (layout.config/'postgres').iterdir()}-{'.env.postgres','.env.client','.lock'}:
        raise ValueError('historical PostgreSQL configuration contains foreign members')
    import re
    ident=state.get('restore_intent',{}).get('id')
    evidence={f'restore-target-{ident}-original.json',f'restore-target-{ident}-attestation.json'} if ident else set()
    for path in (layout.config/'install-logs').iterdir():
        if (not re.fullmatch(r'step-[0-9a-f]{16}\.log',path.name)
                and str(path) not in state['artifacts'] and path.name not in evidence):
            raise ValueError('historical Install evidence directory contains foreign members')
        secure(path,mode=0o600)
    allowed_dirs=set(DIRECTORIES)|{'products/_default'}
    for base in ('platform','products','agent-state','mcp','home'):
        for path in (layout.state/base).rglob('*'):
            rel=path.relative_to(layout.state).as_posix();st=path.lstat()
            cache=rel.startswith(('home/.npm/','home/.cache/pip/')) or rel in ('home/.npm','home/.cache','home/.cache/pip')
            if path.is_symlink() or st.st_uid or st.st_gid or st.st_mode&0o022:
                raise ValueError('foreign or unsafe target data member')
            if stat.S_ISDIR(st.st_mode) and (rel in allowed_dirs or cache):continue
            if stat.S_ISREG(st.st_mode) and st.st_nlink==1:
                if cache:continue
                if rel in ('platform/projects.json','platform/uploads/attachments.json'):
                    from craftcore_cli.common import parse_json
                    if parse_json(read_file(path,protected=True)) in ({},[],{'projects':[]}):continue
            raise ValueError('historical target contains user or foreign data')
    return directories,anchors


def authorize_historical_target(layout, state, path, operation):
    """Narrow target-only attestation: no change to legacy source authorize()."""
    from craftcore_cli.common import CONTROL_STATE_LIMIT
    from craftcore_cli.common import read_file, parse_json, digest
    from craftcore_cli.filesystem_identity import observe_directories
    intent=state['restore_intent'];prep=intent['target_preparation']
    import re
    expected=layout.config/'install-logs'/('restore-target-'+intent['id']+'-attestation.json')
    if (intent.get('phase')!='target_identity_pending' or prep.get('format')!='historical-schema1-restore-v1'
            or not re.fullmatch('[0-9a-f]{32}',intent['id']) or Path(path)!=expected
            or 'directory_receipts' in state or 'directory_filesystem_identity' in state):
        raise ValueError('historical target attestation is outside exact preparation')
    record=parse_json(read_file(path,protected=True,mode=0o600))
    original=layout.config/'install-logs'/('restore-target-'+intent['id']+'-original.json')
    if (set(record)!={'format','instance','backup_sha256','original_sha256','state_sha256','anchors','observation'}
            or record.get('format')!='craftcore-restore-target-identity-v1'
            or record['state_sha256']!=digest(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True,mode=0o600))
            or record['original_sha256']!=prep['original_sha256']
            or digest(read_file(original,protected=True,mode=0o600))!=prep['original_sha256']
            or record['instance']!=state['instance'] or record['backup_sha256']!=intent['backup_sha256']):
        raise ValueError('historical target attestation identity differs')
    directories,anchors=historical_target_directories(layout,state,operation)
    observed=observe_directories(directories,operation.probe)
    if (record['anchors']!=anchors or record['observation']!=observed
            or set(observed['directories'])!={str(p) for p in directories}):
        raise ValueError('historical target filesystem/ownership changed before authorization')
    return observed


def prepare_historical_target(layout, state, operation, original_raw):
    """Called after exact archive + unused target proof; caller holds lifecycle lock."""
    from craftcore_cli.common import CONTROL_STATE_LIMIT
    from craftcore_cli.common import digest, encoded, read_file, secure
    from craftcore_cli.install import save_state,new_file,sync_directory
    from craftcore_cli.filesystem_identity import observe_directories,verify
    directories,anchors=historical_target_directories(layout,state,operation)
    observation=observe_directories(directories,operation.probe)
    intent=state['restore_intent']
    intent.update(phase='target_identity_pending',target_preparation=dict(
        format='historical-schema1-restore-v1',original_sha256=digest(original_raw),directory_pending=None))
    save_state(layout,state)  # Before evidence or any new managed directory.
    prefix='restore-target-'+intent['id']
    original=layout.config/'install-logs'/(prefix+'-original.json')
    attestation=layout.config/'install-logs'/(prefix+'-attestation.json')
    new_file(original,original_raw,0o600)
    record=dict(format='craftcore-restore-target-identity-v1',instance=state['instance'],
        backup_sha256=intent['backup_sha256'],original_sha256=digest(original_raw),
        state_sha256=digest(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True,mode=0o600)),
        anchors=anchors,observation=observation)
    new_file(attestation,encoded(record),0o600)
    # Re-observe and recheck real historical ownership/identity before publication.
    observed=authorize_historical_target(layout,state,attestation,operation)
    state['directory_receipts']={p:[v['device'],v['inode']] for p,v in observed['directories'].items()}
    state['directory_filesystem_identity']=observed
    for path in (original,attestation):state['artifacts'][str(path)]=dict(mode=0o600,sha256=digest(read_file(path,protected=True,mode=0o600)))
    intent['phase']='target_directories_pending';save_state(layout,state)
    for path in (layout.state/'upgrade',layout.state/'lifecycle'):
        verify(state,probe=operation.probe)
        intent['target_preparation']['directory_pending']=str(path);save_state(layout,state)
        path.mkdir(mode=0o700)  # O_EXCL: never adopt a concurrent winner.
        sync_directory(path.parent);st=secure(path,directory=True,mode=0o700)
        state['directory_receipts'][str(path)]=[st.st_dev,st.st_ino]
        refreshed=observe_directories(state['directory_receipts'],operation.probe)
        if any(refreshed['directories'][p]!=v for p,v in observed['directories'].items()):
            raise ValueError('historical target changed during directory publication')
        parent=refreshed['directories'][str(layout.state)];child=refreshed['directories'][str(path)]
        if any(parent[k]!=child[k] for k in ('uuid','mountpoint')):raise ValueError('new target control filesystem differs')
        state['directory_filesystem_identity']=refreshed
        intent['target_preparation']['directory_pending']=None;save_state(layout,state)
    intent['phase']='pending';save_state(layout,state)
    return state


def begin_restore(layout, source_state, backup_sha256, *, authorization, filesystem_attestation=None, structural_catalog=None, manifest=None):
    """Record bounded manual Restore intent; caller holds the lifecycle lock."""
    from craftcore_cli.common import CONTROL_STATE_LIMIT
    from craftcore_cli.common import release_path
    if os.geteuid() != 0 or authorization != 'clean-target-manual-recovery':
        raise ValueError('explicit root recovery authorization required')
    from craftcore_cli.backup import Backup
    from craftcore_cli.common import digest, encoded
    from craftcore_cli.install import save_state
    from craftcore_cli.settings import validate
    from craftcore_cli import admission
    operation = Backup(layout, filesystem_attestation=filesystem_attestation)
    state, _ = operation.validate()
    from craftcore_cli.common import read_file
    original_raw=read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True,mode=0o600)
    from craftcore_cli.common import parse_json
    if parse_json(original_raw)!=state:raise ValueError('historical target changed during entry validation')
    historical=(state.get('schema')==1 and 'directory_receipts' not in state and 'directory_filesystem_identity' not in state)
    if state.get('schema') not in (1,2,3) or state.get('restore_intent') is not None:
        raise ValueError('settled supported target required')
    if state.get('schema')==1 and not historical:
        from craftcore_cli.install import DIRECTORIES
        required={str(p) for p in (layout.state,layout.root,layout.config,layout.backups,layout.root/'releases',
            release_path(layout, state),layout.config/'install-logs',layout.config/'postgres',
            *(layout.state/n for n in DIRECTORIES))}
        required|={str(layout.state/n) for n in ('upgrade','lifecycle') if (layout.state/n).exists()}
        if not required<=set(state.get('directory_receipts',{})):
            raise ValueError('incomplete prepared historical target receipts')
        if not state.get('directory_receipts') or not state.get('directory_filesystem_identity'):
            raise ValueError('unexpected partial historical target receipts')
        from craftcore_cli.filesystem_identity import verify
        verify(state,probe=operation.probe)
    if not historical and state.get('directory_filesystem_identity') is None:
        if filesystem_attestation is None:
            raise ValueError('exact legacy target filesystem attestation required')
        from craftcore_cli.filesystem_identity import authorize, upgrade_state
        proof=authorize(filesystem_attestation,layout,state)
        state=upgrade_state(state,proof)
    from craftcore_cli.install import load_state
    if load_state(layout,prospective_bytes=encoded(source_state))!=source_state:
        raise ValueError('invalid archived source state')
    plan=restore_plan(layout,source_state,manifest) if manifest is not None else None
    if state['schema']==1 or source_state.get('mtproto_layout') is None:
        if plan is None:raise ValueError('legacy Restore requires verified archive plan')
    source = restore_settings(source_state,layout)
    target_settings=restore_settings(state,layout)
    if (source['paths'] != target_settings['paths'] or source['ports'] != target_settings['ports']
            or source_state['release'] != state['release'] or source_state['inputs_sha256'] != state['inputs_sha256']
            or source_state['archive_sha256']!=state['archive_sha256'] or source_state['files']!=state['files']
            or len(backup_sha256) != 64 or any(c not in '0123456789abcdef' for c in backup_sha256)):
        raise ValueError('Restore source/layout identity')
    observed=operation.database(state,release_path(layout, state),idle=False)
    if (any(count for table,count in observed['row_counts'].items() if table not in ('platform_roles','mcp_configuration'))
            or observed.get('non_builtin_roles')!=0):
        raise ValueError('Restore target contains user data or operator roles')
    expected=state.get('database_structural_catalog',structural_catalog)
    if (expected is None or observed.get('structural_catalog')!=expected
            or structural_catalog is not None and observed.get('structural_catalog')!=structural_catalog):
        raise ValueError('Restore source and unused target structural schema differ')
    state['database_structural_catalog']=expected
    state['database_environment']=observed['environment']
    ident = uuid.uuid4().hex
    state['restore_intent'] = dict(format=1, id=ident, phase='pending', backup_sha256=backup_sha256,
        source_state_sha256=digest(encoded(source_state)), target_instance=state['instance'],
        target_archive_sha256=state['archive_sha256'], desired_settings=source,
        previous_services=operation.states(), session_plan=plan)
    if historical:
        state=prepare_historical_target(layout,state,operation,original_raw)
    if not state.get('admission'):
        # Target-only legacy admission: never copy source units/control state.
        from craftcore_cli.common import read_file
        from craftcore_cli.install import directory, new_file, sync_directory
        from craftcore_cli import doctor
        payload=admission.describe(layout)
        payload_sha=payload['sha256']
        changes=[]
        for name in ('craftcore-backend.service','craftcore-web.service','craftcore-mcp-remote.service'):
            path=layout.units/name
            old=read_file(path,protected=True,mode=0o644)
            if state['artifacts'].get(str(path),{}).get('sha256')!=digest(old):
                raise ValueError('legacy target unit ownership differs')
            desired=admission.gated(old,layout,name,payload)
            changes.append(dict(path=str(path),old=old.hex(),desired=desired.hex()))
        state['restore_intent'].update(phase='admission_pending',admission_changes=changes,admission_ready=False)
        save_state(layout,state)
        if admission.publish(layout)!=payload:raise ValueError('admission payload differs')
        future=dict(state,artifacts=dict(state['artifacts']),admission=payload)
        for change in changes:
            path=Path(change['path'])
            if read_file(path,protected=True,mode=0o644)!=bytes.fromhex(change['old']):
                raise ValueError('legacy target unit changed')
            temporary=path.with_name(path.name+'.restore-admission-next')
            new_file(temporary,bytes.fromhex(change['desired']),0o644)
            os.replace(temporary,path);sync_directory(path.parent)
            future['artifacts'][str(path)]=dict(mode=0o644,sha256=digest(bytes.fromhex(change['desired'])))
        future['artifacts'][payload['path']]=dict(mode=0o700,sha256=payload_sha)
        stage=layout.config/'install-logs'/('restore-admission-'+ident);directory(stage,0o700)
        operation.stage=stage
        state['restore_intent']['command_pending']=['systemctl','daemon-reload'];save_state(layout,state)
        operation.run(['systemctl','daemon-reload'],timeout=90)
        doctor.services(layout,future,operation.probe,require_running=False)
        future['restore_intent'].update(phase='pending',admission_ready=True,command_pending=None)
        state=future
    save_state(layout,state)
    admission.intent(layout,'restore',ident,(),startup=False)
    return ident


def restore_configuration(layout, source_state, source_key, *, authorization):
    """Render source non-secret settings using fresh target PG/control authority."""
    if os.geteuid() != 0 or authorization != 'clean-target-manual-recovery':
        raise ValueError('explicit root recovery authorization required')
    from craftcore_cli.backup import Backup, storage_plan
    from craftcore_cli.common import digest, encoded, environment, encode_environment, postgres_values, read_file
    from craftcore_cli.install import Installer, save_state, new_file, sync_directory
    operation = Backup(layout)
    state, release = operation.validate(readonly_restore=True);operation.state=state
    intent=state.get('restore_intent')
    if (not intent or intent['phase'] != 'pending' or intent['target_instance'] != state['instance']
            or intent['source_state_sha256'] != digest(encoded(source_state))):
        raise ValueError('Restore configuration intent differs')
    if any(v['ActiveState'] != 'inactive' for v in operation.states().values()):
        raise ValueError('applications must be stopped')
    roots,_=storage_plan(layout,release);operation.processes(roots,operation.states(),release)
    import base64
    if len(source_key) != 44 or len(base64.b64decode(source_key,altchars=b'-_',validate=True)) != 32:
        raise ValueError('source Vault key format')
    future=dict(state,artifacts=dict(state['artifacts']))
    if state['schema']!=1:
        future.update(settings=intent['desired_settings'],config_revision=state.get('config_revision',0)+1)
    installer=Installer(layout);installer.state=state
    outputs={str(p):(mode,data) for p,data,mode in installer.service_artifacts(installer.source_inputs(),state=future)}
    _,values=postgres_values(layout,state['instance'],state['postgres_port'])
    outputs[str(layout.config/'backend.env')]=(0o400,encode_environment(environment(layout,values,future)))
    outputs[str(layout.config/'credential_master_key')]=(0o400,source_key)
    changes=[]
    for raw,(mode,data) in outputs.items():
        old=read_file(Path(raw),protected=True,mode=mode)
        if digest(old) != state['artifacts'][raw]['sha256']:
            raise ValueError('target generated output changed')
        changes.append(dict(path=raw,mode=mode,old_sha256=digest(old),desired_sha256=digest(data)))
    intent.update(phase='configuration_pending',changes=changes)
    save_state(layout,state)
    for raw,(mode,data) in outputs.items():
        path=Path(raw)
        expected=next(c for c in changes if c['path']==raw)
        if digest(read_file(path,protected=True,mode=mode)) != expected['old_sha256']:
            raise ValueError('target changed before Restore publication')
        temporary=path.with_name(path.name+'.restore-next')
        new_file(temporary,data,mode);os.replace(temporary,path);sync_directory(path.parent)
        future['artifacts'][raw]=dict(mode=mode,sha256=digest(data))
    intent['phase']='files_pending'
    future['restore_intent']=intent
    save_state(layout,future)
    return future


def refresh_restore_receipts(layout, *, authorization):
    """Rebind only explicitly restored roots, preserving target control identity."""
    from craftcore_cli.common import release_path
    if os.geteuid() != 0 or authorization != 'clean-target-manual-recovery':
        raise ValueError('explicit root recovery authorization required')
    from craftcore_cli.install import load_state, save_state
    from craftcore_cli.filesystem_identity import observe_directories
    state=load_state(layout)
    intent=state.get('restore_intent')
    if not intent or intent['phase'] != 'files_pending':
        raise ValueError('Restore files are not eligible for receipt publication')
    allowed={layout.state/n for n in ('platform','products','home','agent-state','telegram-mtproto')}
    stable=state['directory_filesystem_identity']
    observed=observe_directories(state['directory_receipts'])
    for raw,saved in stable['directories'].items():
        path=Path(raw);current=observed['directories'][raw]
        affected=any(path==root or root in path.parents for root in allowed)
        if (current['uuid']!=saved.get('uuid',stable.get('uuid'))
                or current['mountpoint']!=saved.get('mountpoint',stable.get('mountpoint'))
                or 'relative' in saved and current['relative']!=saved['relative']):
            raise ValueError('target filesystem location changed during Restore')
        if not affected and any(current[k]!=saved[k] for k in saved if k!='device'):
            raise ValueError('unaffected target directory changed')
        if affected:
            state['directory_receipts'][raw]=[current['device'],current['inode']]
    plan=intent.get('session_plan')
    if plan and plan['session_layout']=='legacy' and plan['session_labels']:
        from craftcore_cli.mtproto import schema_fingerprint
        from craftcore_cli.common import secure
        path=Path(plan['session_target'])
        schema_fingerprint(path,supported=True)
        st=secure(path,directory=True,mode=0o700)
        state['directory_receipts'][str(path)]=[st.st_dev,st.st_ino]
        observed=observe_directories(state['directory_receipts'])
        # A new session directory must reside on the already proven release filesystem.
        parent=observed['directories'].get(str(path.parent))
        if parent is None:
            parent_path=release_path(layout, state)
            parent=observed['directories'][str(parent_path)]
        child=observed['directories'][str(path)]
        if any(child[k]!=parent[k] for k in ('uuid','mountpoint')):
            raise ValueError('restored legacy session filesystem differs')
    state['directory_filesystem_identity']=observed
    intent['phase']='verification'
    save_state(layout,state)
    return state


def start_restored(layout, *, authorization):
    """Only the live manual controller consumes the bounded Restore permit."""
    if os.geteuid() != 0 or authorization != 'clean-target-manual-recovery':
        raise ValueError('explicit root recovery authorization required')
    from craftcore_cli.backup import Backup, APPS
    from craftcore_cli.install import save_state, directory
    from craftcore_cli import admission, doctor
    from craftcore_cli.common import health, parse_json
    from craftcore_cli.settings import url
    import time
    operation=Backup(layout)
    state,release=operation.validate(readonly_restore=True)
    intent=state.get('restore_intent')
    if not intent or intent['phase']!='verification':
        raise ValueError('Restore verification is not complete')
    if any(v['ActiveState']!='inactive' for v in operation.states().values()):
        raise ValueError('applications must be stopped')
    operation.state=state
    operation.stage=layout.config/'install-logs'/('restore-'+intent['id'])
    directory(operation.stage,0o700)
    intent['phase']='reload_pending';save_state(layout,state)
    operation.run(['systemctl','daemon-reload'],timeout=90)
    doctor.services(layout,state,operation.probe,require_running=False)
    operation.database(state,release,idle=True)
    intent.update(phase='startup',startup_may_have_occurred=True);save_state(layout,state)
    units=[name for name in APPS if intent['previous_services'][name]['ActiveState']=='active']
    # Restored OAuth grants are deliberately never enabled before regrant.
    units=[name for name in units if name!='craftcore-mcp-remote.service']
    admission.intent(layout,'restore',intent['id'],units,startup=True)
    for name in reversed(APPS):
        if name in units:operation.run(['systemctl','start',name],timeout=90)
    deadline=time.monotonic()+60
    while time.monotonic()<deadline:
        try:
            if parse_json(health(url(state,'backend','/api/health'))).get('status')=='ok' and health(url(state,'web','/')):break
        except (OSError,RuntimeError):pass
        time.sleep(1)
    else:raise ValueError('Restore health deadline exceeded')
    if doctor.doctor(layout,operation.probe,lifecycle_operation=intent['id']):raise ValueError('Restore Doctor failed')
    state['restore_intent']=None;save_state(layout,state);admission.settle(layout)


def check_restore_environment(layout, source_environment):
    """Read-only source-compatible PG16 libc availability before Restore effects."""
    import psycopg
    from craftcore_cli.upgrade_compatibility import validate_database_environment
    from craftcore_cli.common import postgres_values
    from craftcore_cli.install import load_state
    validate_database_environment(source_environment)
    state=load_state(layout)
    pg,values=postgres_values(layout,state['instance'],state['postgres_port'])
    row=source_environment[0]
    with psycopg.connect(pg.client_values(values)['DATABASE_URL'],connect_timeout=5,
            options='-c default_transaction_read_only=on -c statement_timeout=10000') as connection:
        identity=connection.execute("SELECT current_setting('server_version_num')::int,current_database(),current_user").fetchone()
        if (identity[0] not in range(160000,170000) or identity[1:] != (values['POSTGRES_DB'],values['POSTGRES_USER'])):
            raise ValueError('unsupported target PostgreSQL')
        available=connection.execute("SELECT collcollate,collctype,collversion,pg_collation_actual_version(oid) FROM pg_collation WHERE collprovider='c'").fetchall()
    def normalized(value):return value.lower().replace('-','') if isinstance(value,str) else value
    # Locale aliases exposed by the PG image may spell UTF-8 as utf8.
    if not any(normalized(a)==normalized(row[1]) and normalized(b)==normalized(row[2])
               and recorded==actual==row[5] for a,b,recorded,actual in available):
        raise ValueError('source-compatible libc locale/version unavailable on target')
    return source_environment


def prepare_restore_environment(layout, source_environment, *, authorization):
    """Initial application DB creation on an explicitly authorized unused target.

    This helper is never called by Upgrade. No source roles, credentials, PGDATA,
    cluster globals, SQL or init args are imported from the archive.
    """
    if os.geteuid()!=0 or authorization!='clean-target-manual-recovery':
        raise ValueError('explicit root recovery authorization required')
    import psycopg
    from psycopg import sql
    from craftcore_cli.common import postgres_values
    from craftcore_cli.install import load_state, save_state
    from craftcore_cli.backup import Backup
    check_restore_environment(layout,source_environment)
    operation=Backup(layout);state,release=operation.validate(readonly_restore=True)
    intent=state.get('restore_intent')
    if not intent or intent['phase'] not in ('pending','files_pending'):
        raise ValueError('Restore database creation is not eligible')
    if any(v['ActiveState']!='inactive' for v in operation.states().values()):
        raise ValueError('applications must be stopped')
    pg,values=postgres_values(layout,state['instance'],state['postgres_port'])
    with psycopg.connect(pg.client_values(values)['DATABASE_URL'],connect_timeout=5,
            options='-c default_transaction_read_only=on -c statement_timeout=10000') as connection:
        observed=recovery_preflight(connection,layout=layout)
        if any(count for table,count in observed['row_counts'].items() if table not in ('platform_roles','mcp_configuration')):
            raise ValueError('target contains user data')
        if connection.execute('SELECT count(*) FROM platform_roles WHERE NOT is_builtin').fetchone()[0]:
            raise ValueError('target contains operator roles')
    if observed['environment']==source_environment:
        return  # Retain the fresh DB when no environment transition is needed.
    previous_phase=intent['phase']
    intent.update(phase='database_creation_pending',source_environment=source_environment)
    save_state(layout,state)
    with psycopg.connect(host='127.0.0.1',port=state['postgres_port'],dbname='postgres',
            user=values['POSTGRES_BOOTSTRAP_USER'],password=values['POSTGRES_BOOTSTRAP_PASSWORD'],
            connect_timeout=5,autocommit=True,options='-c statement_timeout=10000 -c lock_timeout=3000') as connection:
        if connection.execute('SELECT count(*) FROM pg_stat_activity WHERE datname=%s',(values['POSTGRES_DB'],)).fetchone()[0]:
            raise ValueError('target DB has clients; no forced disconnect')
        connection.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(values['POSTGRES_DB'])))
        source=source_environment[0]
        connection.execute(sql.SQL('CREATE DATABASE {} OWNER {} TEMPLATE template0 ENCODING {} LOCALE_PROVIDER libc LC_COLLATE {} LC_CTYPE {}').format(
            sql.Identifier(values['POSTGRES_DB']),sql.Identifier(values['POSTGRES_USER']),
            sql.Literal('UTF8'),sql.Literal(source[1]),sql.Literal(source[2])))
    with psycopg.connect(pg.client_values(values)['DATABASE_URL'],connect_timeout=5,
            options='-c default_transaction_read_only=on -c statement_timeout=10000') as connection:
        rows=[list(row) for row in connection.execute('SELECT pg_encoding_to_char(encoding),datcollate,datctype,datlocprovider,daticulocale,datcollversion,pg_database_collation_actual_version(oid) FROM pg_database WHERE datname=current_database()').fetchall()]
        if rows!=source_environment:raise ValueError('created DB environment differs from source')
    state['database_environment']=source_environment
    intent['phase']=previous_phase
    save_state(layout,state)
