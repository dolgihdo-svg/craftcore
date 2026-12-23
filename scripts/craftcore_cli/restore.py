"""Deterministic Restore for a pristine, same-source schema 3 installation."""
import os
import re
from pathlib import Path
import stat
import uuid

from . import admission, backup_archive, backup_database as database, doctor
from .backup import APPS, Backup, storage_plan
from .common import CONTROL_STATE_LIMIT, Refusal, digest, encoded, parse_json, postgres_values, read_file, secure
from .install import directory, lifecycle_lock, load_state, new_file, sync_directory
from .package_io import check_space

AUTHORIZATION = 'clean-target-manual-recovery'
CLEAN_DIRS = {'platform': {'uploads', 'uploads/files'}, 'products': {'_default'},
              'home': set(), 'agent_state': set(), 'telegram_persistent': set()}


def destinations(layout, manifest, plan):
    targets = {}
    for label in plan['data_labels']:
        if label not in CLEAN_DIRS:
            raise Refusal('Automatic Restore currently supports the standard installation-local roots only.')
        path = Path(manifest['roots'][label])
        if path.parent != layout.state or path.resolve() != path:
            raise Refusal('Restore destination is outside the verified state layout.')
        targets[label] = path
    return targets


def clean_destinations(layout, state, manifest, plan):
    targets = destinations(layout, manifest, plan)
    for label, path in targets.items():
        info = secure(path, directory=True, mode=0o700)
        if state['directory_receipts'].get(str(path)) != [info.st_dev, info.st_ino]:
            # Stable receipts allow a device number change after reboot. Their
            # mount and inode identities are verified again by Backup.validate.
            if state['directory_receipts'].get(str(path), [None, None])[1] != info.st_ino:
                raise Refusal('Restore destination no longer matches its owned receipt.')
        for entry, name, st in backup_archive.entries(path):
            if name and (name not in CLEAN_DIRS[label] or not stat.S_ISDIR(st.st_mode)):
                raise Refusal('Restore target is populated; no existing data will be overwritten.')
    if (layout.state/'mcp/oauth-state.json').exists() or (layout.state/'mcp/oauth-state.json').is_symlink():
        raise Refusal('Existing OAuth grants are outside clean-target Restore.')
    return targets


def compare_database(observed, expected, *, empty=False):
    if (any(item['owner'] != expected['owner'] for item in expected['objects'])
            or observed['objects'] != [dict(item, owner=observed['owner']) for item in expected['objects']]
            or observed['structural_catalog'] != expected['structural_catalog']):
        raise Refusal('Restore database structure or ownership differs.')
    if empty:
        if (any(n for table, n in observed['row_counts'].items() if table not in ('platform_roles','mcp_configuration'))
                or observed['row_counts'].get('mcp_configuration') != 1 or observed['non_builtin_roles']):
            raise Refusal('Restore target database contains user data.')
    elif any(observed[key] != expected[key] for key in ('row_counts', 'vault', 'mcp_lineage', 'environment')):
        raise Refusal('Restored database or Vault differs from Backup evidence.')


def verify_files(manifest, targets):
    for label, root in targets.items():
        prefix = 'files/'+label
        expected = {name for name in manifest['files'] if name == prefix or name.startswith(prefix+'/')}
        seen = set()
        for path, relative, st in backup_archive.entries(root):
            name = prefix+('/'+relative if relative else '')
            saved = manifest['files'].get(name)
            if (saved is None or (stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid, st.st_mtime_ns)
                    != tuple(saved[k] for k in ('mode','uid','gid','mtime_ns'))
                    or backup_archive.metadata_xattrs(path) != saved['xattrs']):
                raise Refusal('Restored file metadata differs from verified Backup.')
            kind = saved['type']
            if kind == 'directory':
                matches = stat.S_ISDIR(st.st_mode)
            elif kind == 'symlink':
                matches = stat.S_ISLNK(st.st_mode) and os.readlink(path) == saved['link']
            else:
                primary = manifest['files'][saved['link']] if kind == 'hardlink' else saved
                matches = stat.S_ISREG(st.st_mode) and backup_archive.checksum(path) == primary['sha256']
                if matches and kind == 'hardlink':
                    parts = Path(saved['link']).parts
                    other = targets[parts[1]].joinpath(*parts[2:]).lstat()
                    matches = (other.st_dev, other.st_ino) == (st.st_dev, st.st_ino)
            if not matches:
                raise Refusal('Restored file content or link relationship differs from verified Backup.')
            seen.add(name)
        if seen != expected:
            raise Refusal('Restored file inventory differs from verified Backup.')


def restore(layout, archive, checksum, *, instance, confirmed, writers, sensitive, resume=None):
    if os.geteuid() != 0:
        raise Refusal('Restore requires root.')
    if not (confirmed and writers and sensitive):
        raise Refusal('Restore requires --yes, --writers-stopped and --acknowledge-sensitive for an unused target.')
    with lifecycle_lock():
        if resume is not None:
            return resume_restore(layout, archive, checksum, instance, resume)
        admission.require_settled(layout)
        worker = Backup(layout)
        state, release = worker.validate()
        if state['instance'] != instance or state['schema'] != 3 or not state.get('admission'):
            raise Refusal('Restore requires an explicitly selected, settled schema 3 target.')
        manifest, source, plan = database.restore_archive_plan(layout, archive, checksum)
        if plan['session_layout'] != 'persistent-v1':
            raise Refusal('Automatic Restore requires the supported persistent session layout.')
        expected = manifest['postgres']
        targets = clean_destinations(layout, state, manifest, plan)
        before = worker.database(state, release, idle=False)
        compare_database(before, expected, empty=True)
        if before['environment'] != expected['environment']:
            raise Refusal('Restore requires an unused target with the same PostgreSQL database environment.')
        states = worker.states()
        if states['craftcore-mcp-remote.service']['ActiveState'] != 'inactive':
            raise Refusal('Restore requires a clean target with Remote MCP disabled.')
        roots, _ = storage_plan(layout, release)
        worker.state = state
        worker._running_checks(state, release, roots, states)
        worker.storage_isolation(roots)
        stage = layout.backups/('restore-'+uuid.uuid4().hex)
        if any(path.parent.stat().st_dev != stage.parent.stat().st_dev for path in targets.values()):
            raise Refusal('Restore staging and managed data roots must share a filesystem.')
        needs = sum(item['size'] for item in manifest['files'].values())
        check_space(stage.parent, needs, files=len(manifest['files']))
        backup_archive.extract_private(archive, stage, checksum, preserve_metadata=True)
        database.restore_session_check(stage, plan)
        # Validate all publication paths and link graphs before authorizing effects.
        for path, entry in manifest['files'].items():
            label = Path(path).parts[1]
            if label in targets and entry['type'] == 'hardlink' and Path(entry['link']).parts[1] not in targets:
                raise Refusal('Restored files cannot link to Backup evidence outside the data roots.')
        if clean_destinations(layout,state,manifest,plan) != targets:
            raise Refusal('Restore destination layout changed during staging.')
        operation_id = database.begin_restore(layout, source, checksum, authorization=AUTHORIZATION,
                                              structural_catalog=expected['structural_catalog'], manifest=manifest)
        print('Restore operation: '+operation_id, flush=True)
        worker.stage = stage
        current = load_state(layout)
        new_file(stage/'starting-state.json', encoded(state), 0o600)
        initial = stage/'target-initial'
        directory(initial, 0o700)
        new_file(initial/'credential_master_key', read_file(layout.config/'credential_master_key', protected=True), 0o600)
        for name in APPS:
            if states[name]['ActiveState'] == 'active':
                doctor.services(layout,current,worker.probe,require_running=False)
                worker.run(['systemctl', 'stop', name], timeout=90)
        stopped = worker.states()
        if any(values['ActiveState'] != 'inactive' for values in stopped.values()):
            raise Refusal('Restore application writers are not stopped.')
        worker.processes(roots, stopped, release)
        stopped_database = worker.database(current, release, idle=True)
        compare_database(stopped_database, expected, empty=True)
        if stopped_database['environment'] != before['environment']:
            raise Refusal('PostgreSQL database environment changed during Restore preparation.')
        clean_destinations(layout,state,manifest,plan)
        key = read_file(stage/'files/config/credential_master_key', protected=True)
        if digest(key) != expected['vault']['key_sha256']:
            raise Refusal('Backup Vault key differs from the verified database evidence.')
        database.restore_configuration(layout, source, key, authorization=AUTHORIZATION)
        _, pg = postgres_values(layout,state['instance'],state['postgres_port'])
        docker = ['docker','--context','default','exec','-i',pg['CRAFTCORE_PG_PROJECT']+'-postgres-1']
        credentials = ['-w','-U',pg['POSTGRES_USER'],'-d',pg['POSTGRES_DB']]
        new_file(stage/'database-pending.json', encoded({'instance':instance,'backup_sha256':checksum}),0o600)
        worker.run([*docker, 'pg_restore', *credentials, '--clean','--if-exists','--no-owner','--no-acl',
                    '--exit-on-error','--single-transaction'], input_file=stage/'files/database')
        sql = stage/'restore-public-schema.sql'
        new_file(sql, b'BEGIN; ALTER SCHEMA public OWNER TO pg_database_owner;\n'
                 b'GRANT USAGE ON SCHEMA public TO PUBLIC;\nGRANT USAGE, CREATE ON SCHEMA public TO pg_database_owner; COMMIT;\n',0o600)
        worker.run([*docker,'psql','-X',*credentials,'-v','ON_ERROR_STOP=1'],input_file=sql)
        new_file(stage/'database-settled.json', encoded({'backup_sha256':checksum}),0o600)
        for label,path in targets.items():
            staged = stage/'files'/label
            secure(staged, directory=True, mode=0o700)
            new_file(stage/('publish-'+label+'.pending'),encoded({'path':str(path)}),0o600)
            os.rename(path, initial/label)
            os.rename(staged,path)
            sync_directory(path.parent)
            sync_directory(initial)
            new_file(stage/('publish-'+label+'.settled'), encoded({'path':str(path)}),0o600)
        database.refresh_restore_receipts(layout, authorization=AUTHORIZATION)
        return finish_restore(worker, release, manifest, targets, stage, attempt=stage)


def checkpoint_json(path, limit=CONTROL_STATE_LIMIT):
    return parse_json(read_file(path, limit, protected=True, mode=0o600))


def resume_restore(layout, archive, checksum, instance, operation_id):
    if not re.fullmatch('[0-9a-f]{32}', operation_id):
        raise Refusal('Restore Resume requires the recorded operation ID.')
    live = load_state(layout)
    intent = live.get('restore_intent') or {}
    if (intent.get('id') != operation_id or intent.get('phase') != 'verification'
            or intent.get('startup_may_have_occurred') or intent.get('command_pending') is not None
            or intent.get('backup_sha256') != checksum or live['instance'] != instance
            or intent.get('target_instance') != instance or intent.get('target_archive_sha256') != live['archive_sha256']):
        raise Refusal('Restore Resume requires the verified post-publication checkpoint before startup.')
    manifest, source, plan = database.restore_archive_plan(layout, archive, checksum)
    if (digest(encoded(source)) != intent['source_state_sha256'] or plan != intent['session_plan']
            or plan['session_layout'] != 'persistent-v1'):
        raise Refusal('Archive does not match the recorded Restore.')
    targets = destinations(layout, manifest, plan)
    matches = []
    for stage in layout.backups.glob('restore-*'):
        if not re.fullmatch('restore-[0-9a-f]{32}', stage.name):
            continue
        secure(stage, directory=True, mode=0o700)
        marker = stage/'database-settled.json'
        if marker.is_file() and checkpoint_json(marker, 1024) == {'backup_sha256': checksum}:
            matches.append(stage)
    if len(matches) != 1:
        raise Refusal('Restore database checkpoint is absent or ambiguous.')
    stage = matches[0]
    if (checkpoint_json(stage/'database-pending.json', 1024) != {'instance': instance, 'backup_sha256': checksum}
            or checkpoint_json(stage/'manifest.json', backup_archive.MAX_MANIFEST) != manifest
            or (stage/'completed.json').exists()):
        raise Refusal('Restore checkpoint or archive inventory differs.')
    starting = checkpoint_json(stage/'starting-state.json')
    if (starting['instance'] != instance or starting['release'] != live['release']
            or starting['archive_sha256'] != live['archive_sha256']
            or starting.get('package_sha256') != live.get('package_sha256')
            or starting['settings']['paths'] != live['settings']['paths'] or starting.get('restore_intent')):
        raise Refusal('Original clean target checkpoint differs.')
    for label, path in targets.items():
        value = {'path': str(path)}
        if (checkpoint_json(stage/('publish-'+label+'.pending'), 4096) != value
                or checkpoint_json(stage/('publish-'+label+'.settled'), 4096) != value
                or (stage/'files'/label).exists()):
            raise Refusal('Restore data publication effects are unsettled.')
        secure(stage/'target-initial'/label, directory=True, mode=0o700)
    worker = Backup(layout)
    from .common import release_path
    attempt = stage/('resume-'+uuid.uuid4().hex)
    directory(attempt, 0o700)
    new_file(attempt/'intent-before.json', encoded(intent), 0o600)
    return finish_restore(worker, release_path(layout, live), manifest, targets, stage, attempt=attempt)


def finish_restore(worker, release, manifest, targets, stage, *, attempt):
    layout = worker.layout
    live = load_state(layout)
    worker.stage = attempt
    worker.state = live
    verify_files(manifest, targets)
    states = worker.states()
    if any(values['ActiveState'] != 'inactive' for values in states.values()):
        raise Refusal('Restore verification requires stopped application writers.')
    roots, _ = storage_plan(layout, release)
    worker.processes(roots, states, release)
    worker.storage_isolation(roots)
    # Configuration publication can mark effective units dirty. For the
    # supported Restore the rendered unit bytes and previous directives agree.
    templates = {}
    for unit in APPS:
        path = layout.units/unit
        changes = {row['path']: row for row in live['restore_intent'].get('changes', ())}
        change = changes[str(path)]
        data = read_file(path, protected=True, mode=0o644)
        if digest(data) != change['old_sha256'] or change['old_sha256'] != change['desired_sha256']:
            raise Refusal('Restore requires unchanged service definitions before daemon-reload.')
        templates[unit] = data
    from .install import UNIT_NAMES
    for unit in UNIT_NAMES:
        path = layout.units/unit
        templates.setdefault(unit, read_file(path, protected=True, mode=0o644))
    doctor.services(layout, live, worker.probe, require_running=False, manager_templates=templates)
    worker.run(['systemctl', 'daemon-reload'], timeout=90)
    checked, verified_release = worker.validate(readonly_restore=True)
    if checked != live or verified_release != release:
        raise Refusal('Restore target changed during service reconciliation.')
    expected = manifest['postgres']
    observed = worker.database(live, release, idle=True)
    plan_path = stage/'lineage-planned.json'
    if plan_path.is_file():
        plan = checkpoint_json(plan_path, 1024)
        if set(plan) != {'original','replacement'} or plan['original'] != expected['mcp_lineage']:
            raise Refusal('Restore lineage checkpoint differs.')
    else:
        plan = {'original': expected['mcp_lineage'], 'replacement': str(uuid.uuid4())}
        compare_database(observed, expected)
        new_file(plan_path, encoded(plan), 0o600)
    source_lineage = plan['original']
    replacement = plan['replacement']
    parsed = uuid.UUID(replacement)
    if parsed.version != 4 or str(parsed) != replacement or source_lineage == replacement:
        raise Refusal('Restore lineage checkpoint is invalid.')
    if any(observed['lifecycle'].values()):
        raise Refusal('Restored lifecycle requires explicit reconciliation.')
    if observed['mcp_lineage'] == source_lineage:
        compare_database(observed, expected)
        helper = """import os, sys, traceback
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import psycopg
from craftcore_cli.backup_database import renew_lineage
from craftcore_cli.settings import runtime_layout
try:
    with psycopg.connect(os.environ['DATABASE_URL'], connect_timeout=5,
                         options='-c statement_timeout=60000 -c lock_timeout=3000') as connection:
        connection.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
        renew_lineage(connection,sys.argv[3],authorization='clean-target-manual-recovery',
                      layout=runtime_layout(Path(sys.argv[2])),replacement=sys.argv[4])
except Exception as error:
    print(type(error).__name__)
    for frame in traceback.extract_tb(error.__traceback__):
        print(Path(frame.filename).name, frame.name, frame.lineno)
    raise SystemExit(1) from None
"""
        pg, values = postgres_values(layout,live['instance'],live['postgres_port'])
        executor = Path(__file__).resolve().parents[1]
        worker.run([release/'.venv/bin/python','-I','-B','-c',helper,executor,layout.state,
                    source_lineage,replacement], output=attempt/'lineage-diagnostics.log',
                   timeout=90, env=pg.client_values(values))
    after = worker.database(live,release,idle=True)
    compare_database(after,dict(expected,mcp_lineage=replacement))
    database.start_restored(layout, authorization=AUTHORIZATION)
    new_file(stage/'completed.json',encoded({'instance':live['instance'],'backup_sha256':live['restore_intent']['backup_sha256']}),0o600)
    print('Restore completed with verified database, files, Vault and service health.')
    return 0
