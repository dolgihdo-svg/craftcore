"""Native release switch and reconciliation of a published pre-start checkpoint."""
from __future__ import annotations
from .common import CONTROL_STATE_LIMIT, SOURCE_INVENTORY_LIMIT
from .common import release_path
from .settings import url
from collections.abc import Mapping
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import stat
import time
import uuid

from .common import (LAYOUT, Refusal, Probe, digest, encoded, parse_json, read_file,
                     secure, prerequisites, postgres_values, health)
from .install import (Installer, lifecycle_lock, load_state, save_state, new_file,
                      directory, sync_directory)
from .release import archive_input
from . import doctor, upgrade_compatibility as compat
from .backup import Backup, APPS, storage_plan
from .backup_archive import inventory, verify_archive, entries, checksum
from .mtproto import layout_check, relocate
from .upgrade_artifacts import snapshot as runtime_snapshot

# Fingerprint of the earlier resume/run/new_file implementation. This
# recovery applies only to its proven O_EXCL collision before Popen.
OLD_COMMAND_SEQUENCE = 'c469f8b65ffdf7c176824f541671a99acd06e7e112a051f8e13efe830b57ba72'

RECOVERY = ('Keep application services stopped; preserve current, install-state, '
            'private upgrade/Backup evidence and manager jobs. Do not retry or clear guards. '
            'If reverse compatibility cannot be proven, use same-source clean-target '
            'manual recovery from the verified pre-upgrade Backup (docs/backup-restore.md).')


def publish_json(path, value):
    temporary = path.with_name(path.name+'.next')
    new_file(temporary, encoded(value), 0o600)
    os.replace(temporary, path)
    sync_directory(path.parent)


def read_operation(layout):
    root = layout.state/'upgrade'
    if not root.exists() and not root.is_symlink():
        return None
    secure(root, directory=True, mode=0o700)
    if (root/'operation.json.next').exists():
        raise Refusal('Interrupted operation publication. '+RECOVERY)
    path = root/'operation.json'
    if not path.exists():
        if not any(root.iterdir()):
            return None  # empty installer-owned protected evidence root
        raise Refusal('Upgrade evidence exists without operation identity. '+RECOVERY)
    record = parse_json(read_file(path, 65536, protected=True, mode=0o600))
    try:
        if (type(record['format']) is not int or record['format'] != 1 or record['kind'] not in ('upgrade', 'rollback')
                or not __import__('re').fullmatch('[0-9a-f]{32}', record['id'])
                or record['stage'] not in {'admission_pending', 'admission_ready', 'backup_pending', 'services_stopped', 'preparation_pending', 'prepared',
                    'switch_pending', 'switched', 'startup_intent', 'verification', 'completed', 'failed_uncertain'}
                or type(record['switch_attempted']) is not bool or type(record['startup_may_have_occurred']) is not bool):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise Refusal('Unsupported or damaged Upgrade/Rollback record. '+RECOVERY) from None
    return record


def operation_check(layout, *, active=None, uninstall_inventory=False):
    from .nul_journal import interlock
    interlock(layout, active=active)  # U1: no incompatible lifecycle over partial/preserved uninstall.
    record = read_operation(layout)
    if record and record.get('command_guard') is not None and record['id'] != active:
        raise Refusal('Unknown lifecycle command outcome. '+RECOVERY)
    if record and record['stage'] != 'completed' and record['id'] != active:
        raise Refusal('Incomplete/uncertain Upgrade or Rollback; automatic continuation is prohibited. '+RECOVERY)
    if record and record['stage'] == 'completed':
        state = load_state(layout)
        if compat.identity(state) != record['target']:
            raise Refusal('Completed operation and active install-state disagree. '+RECOVERY)
        evidence_id = record.get('compatibility_operation', record['id'])
        if not __import__('re').fullmatch('[0-9a-f]{32}', evidence_id):
            raise Refusal('Invalid release evidence reference.')
        raw = read_file(layout.state/'upgrade'/evidence_id/'compatibility.json',protected=True,mode=0o600)
        if digest(raw) != record['compatibility_sha256']:
            raise Refusal('Recorded compatibility evidence is missing or inconsistent. '+RECOVERY)
        evidence_root=layout.state/'upgrade'/evidence_id
        source=parse_json(read_file(evidence_root/'source-state.json', CONTROL_STATE_LIMIT, protected=True,mode=0o600))
        target=parse_json(read_file(evidence_root/'target-identity.json', CONTROL_STATE_LIMIT, protected=True,mode=0o600))
        compat.load(evidence_root/'compatibility.json',evidence_root/'SHA256SUMS',source,target)
        runtime_file='target-runtime.json' if record['kind']=='upgrade' else 'source-runtime.json'
        expected_runtime=parse_json(read_file(evidence_root/runtime_file,32*1024*1024,protected=True,mode=0o600))
        active_release=release_path(layout, state)
        # Ordinary selective uninstall validates live entries independently; a
        # harmless extra/modified member must not become an Upgrade-wide gate.
        if not uninstall_inventory and runtime_snapshot(active_release)!=expected_runtime:
            raise Refusal('Active runtime artifacts differ from verified prepared release evidence. '+RECOVERY)
    if (layout.root/'current.upgrade-next').exists() or (layout.root/'current.upgrade-next').is_symlink():
        raise Refusal('Interrupted current publication. '+RECOVERY)
    return record


def verify_link(layout, expected):
    secure(layout.root, directory=True, mode=0o755)
    secure(layout.root/'releases', directory=True, mode=0o755)
    secure(expected, directory=True, mode=0o755)
    st = layout.current.lstat()
    if (not stat.S_ISLNK(st.st_mode) or st.st_uid != 0 or st.st_gid != 0
            or layout.current.readlink() != expected or expected.parent != layout.root/'releases'
            or expected.resolve() != expected):
        raise Refusal('Managed current ownership, exact target or path boundary differs. '+RECOVERY)
    return (st.st_dev, st.st_ino, st.st_ctime_ns)


def switch_current(layout, source, target):
    before = verify_link(layout, source)
    secure(target, directory=True, mode=0o755)
    if target.parent != layout.root/'releases' or target.resolve() != target:
        raise Refusal('Candidate release path escapes managed releases.')
    temporary = layout.root/'current.upgrade-next'
    temporary.symlink_to(target)  # existing temporary means refusal, never unlink it
    sync_directory(layout.root)
    if verify_link(layout, source) != before:
        raise Refusal('Managed current changed during switch preparation. '+RECOVERY)
    os.replace(temporary, layout.current)
    sync_directory(layout.root)
    verify_link(layout, target)


class InstalledSource(Mapping):
    def __init__(self, release, inventory):
        self.release = release
        self.inventory = inventory

    def __iter__(self):
        return iter(self.inventory)

    def __len__(self):
        return len(self.inventory)

    def __contains__(self, name):
        return name in self.inventory

    def __getitem__(self, name):
        from .package_io import MAX_INLINE
        record = self.inventory[name]
        data = read_file(self.release/name, MAX_INLINE, protected=True, mode=record['mode'])
        if digest(data) != record['sha256']:
            raise Refusal('Preserved release source inventory differs.')
        return record['mode'], data


def source_files(release, state, layout=LAYOUT):
    from .package_io import file_hash
    secure(release, directory=True, mode=0o755)
    for name, record in state['files'].items():
        if file_hash(release/name, mode=record['mode']) != record['sha256']:
            raise Refusal('Preserved release source inventory differs.')
    from . import nul_profiles, nul_files as fs
    members = nul_profiles.generated_receipt(release, state, layout)
    build_roots = ('apps/mcp-adapter/build', 'apps/mcp-adapter/craftcore_mcp_adapter.egg-info')
    def generated(path):
        name = path.relative_to(release).as_posix()
        if not any(name == root or name.startswith(root + '/') for root in build_roots):
            raise Refusal('Uninventoried release source file; exact source evidence cannot be established.')
        record = fs.inspect(path)
        if (record['type'] not in {'file', 'directory'} or name not in members
                or fs.semantic({name: record})[name] != members[name]):
            raise Refusal('Generated build entry differs from authenticated membership evidence.')
        nul_profiles.owned_record(release, name, record, 0)
    ignored = {release/name for name in ('.venv','apps/mcp-adapter/.venv','node_modules',
        'apps/codex-acp-bridge/node_modules','apps/web/dist-public','.build-home','apps/server/.telegram_mtproto_session')}
    for parent, directories, names in os.walk(release, followlinks=False):
        base=Path(parent)
        for name in list(directories):
            path=base/name
            relative = path.relative_to(release).as_posix()
            in_build = any(relative == root or relative.startswith(root + '/') for root in build_roots)
            if path in ignored or (name=='__pycache__' and not in_build):
                if path.is_symlink():
                    raise Refusal('Unexpected generated-source directory link.')
                directories.remove(name)
        for name in names:
            path=base/name
            if path.relative_to(release).as_posix() not in state['files']:
                generated(path)
        for name in directories:
            path = base / name
            relative = path.relative_to(release).as_posix()
            if any(relative == root or relative.startswith(root + '/') for root in build_roots):
                generated(path)
        if any((base/name).is_symlink() for name in directories):
            raise Refusal('Unexpected source directory symlink.')
    for name in members:
        if any(name == root or name.startswith(root + '/') for root in build_roots):
            if not (release / name).exists():
                raise Refusal('Generated build membership item is missing.')
    return InstalledSource(release, state['files'])


def catalog(probe, release, layout, state):
    # Execute the source-verified CURRENT helper, never candidate app/import/init.
    pg, values = postgres_values(layout, state['instance'], state['postgres_port'])
    helper = read_file(Path(__file__).with_name('upgrade_catalog.py')).decode('utf-8')
    script = helper + "\nimport json,os,psycopg\n" + (
        "with psycopg.connect(os.environ['DATABASE_URL'],connect_timeout=5,"
        "options='-c default_transaction_read_only=on -c statement_timeout=10000') as c:\n"
        "    c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')\n"
        "    print(json.dumps(inspect_catalog(c)))\n")
    return parse_json(probe.run([release/'.venv/bin/python', '-I', '-B', '-c', script],
                               env=pg.client_values(values), timeout=30))



class Upgrade:
    def __init__(self, layout=LAYOUT, probe=None, *, filesystem_attestation=None, package=None, package_inputs=None, acknowledge_device_change=False):
        self.layout, self.probe = layout, probe or Probe()
        self.worker = Backup(layout, self.probe, filesystem_attestation=filesystem_attestation)
        self.package = package
        self.package_inputs = package_inputs
        self.worker.automatic_filesystem = package is not None
        self.worker.acknowledge_device_change = acknowledge_device_change
        self.record = None
        self.root = layout.state/'upgrade'
        self.work = None

    def stage(self, name, **values):
        self.record.update(values, stage=name)
        if len(encoded(self.record)) > 60000:
            raise Refusal('Operation record exceeds its bounded reader capacity. '+RECOVERY)
        publish_json(self.root/'operation.json', self.record)
        # A snapshot next to immutable input evidence survives later operations.
        publish_json(self.work/'operation.json', self.record)

    def quiescent(self, state, release):
        validated, actual_release = self.worker.validate()
        if validated != state or actual_release != release:
            raise Refusal('Installation identity/configuration changed inside maintenance. '+RECOVERY)
        states = self.worker.states()
        if any(s['ActiveState'] != 'inactive' for s in states.values()):
            raise Refusal('Application writers are not verified stopped. '+RECOVERY)
        self.worker.state = state
        roots, _ = storage_plan(self.layout, release)
        for side in ('source','target'):
            path=release_path(self.layout, self.record[side])
            if path.exists() or path.is_symlink():
                secure(path,directory=True,mode=0o755)
                roots['release_'+side]=path
        self.worker.processes(roots, states, release)
        data = self.worker.database(state, release, idle=True)
        doctor.services(self.layout, state, self.probe, require_running=False)
        doctor.postgres_check(self.layout, state, self.probe)
        return data

    def observations(self, state, release, declaration, *, side, stopped=False):
        p = declaration['prerequisites']
        actual_layout, session_root = layout_check(self.layout, state, release)
        from .mtproto import schema_fingerprint
        v2 = declaration['format'] in ('craftcore-pair-v2', 'craftcore-transition-v1', 'craftcore-transition-v2')
        # Definitive immutable SQLite reads require stopped writers. Live
        # admission verifies paths/sidecars; the stopped boundary verifies format.
        session_schema = schema_fingerprint(session_root, supported=v2) if session_root.exists() and (stopped or not v2) else None
        if session_schema is not None:
            for key in ('source_dependencies','target_dependencies'):
                versions = {r['name'].lower():r['version'] for r in p[key]['backend']}
                if versions.get('telethon') != '1.44.0':
                    raise Refusal('Configured session requires the verified Telethon 1.44.0 contract on both sides.')
        if v2 and stopped:
            compat.validate_session_fingerprint(session_schema, p['session_contract'])
        if not v2 and session_schema != p['session_schema_sha256']:
            raise Refusal('Observed SQLite session format differs from independent file-contract evidence.')
        oauth = self.layout.state/'mcp/oauth-state.json'
        if oauth.exists():
            secure(oauth, mode=0o600)
            tokens = parse_json(read_file(oauth,16*1024*1024,protected=True,mode=0o600))
            if (not isinstance(tokens,list) or len(tokens)!=2 or tokens[0]!='craftcore-oauth-state-v2'
                    or not isinstance(tokens[1],dict) or set(tokens[1])!={'access','refresh'}
                    or any(not isinstance(v,dict) for v in tokens[1].values())):
                raise Refusal('Observed OAuth token-file format is outside exact-pair supported persistence.')
        if actual_layout != p[side+'_layout']:
            raise Refusal('Installed MTProto layout differs from verified prerequisites.')
        if v2:
            compat.validate_runtime(compat.observe_runtime(self.probe), p['runtime'])
        elif compat.observe_runtime(self.probe) != p['runtime']:
            raise Refusal('Runtime versions differ from independently verified prerequisites.')
        if compat.observe_dependencies(self.probe, release) != p[side+'_dependencies']:
            raise Refusal('Resolved dependencies differ from exact-pair evidence.')
        observed_catalog = catalog(self.probe, release, self.layout, state)
        if v2:
            environment = compat.validate_database_environment(observed_catalog['database'])
            observed_catalog = {key:value for key,value in observed_catalog.items() if key != 'database'}
            if getattr(self, 'database_environment', environment) != environment:
                raise Refusal('Installed PostgreSQL environment changed during Upgrade.')
            self.database_environment = environment
            expected_catalog = p['structural_catalog']
        else:
            expected_catalog = p['catalog']
        if observed_catalog != expected_catalog:
            raise Refusal('Database catalog drift or unsupported schema modification; no migrations are executed.')

    def capacity(self, files, declaration, release):
        roots, _ = storage_plan(self.layout, release)
        backup_bytes = self.worker.capacity_bytes(roots, release)
        measured = declaration['prerequisites']['capacity_bytes']
        release_bytes = (self.package_inputs.required_space() if self.package_inputs
                         else sum(len(b) for _, b in files.values()) * 4)
        if self.package_inputs:
            self.package_inputs.validate_space(self.layout.root)
        needs = [(self.layout.root, max(measured['release'], release_bytes)),
                 (self.layout.state, measured['state']),
                 (self.layout.backups, max(measured['backup'], backup_bytes))]
        # Sum requirements when destinations share a filesystem.
        by_device = {}
        for path, amount in needs:
            dev = path.stat().st_dev
            previous = by_device.get(dev, (path, 0))
            by_device[dev] = (path, previous[1]+amount)
        if any(shutil.disk_usage(path).free < amount for path, amount in by_device.values()):
            raise Refusal('Insufficient measured capacity for release/build, Backup dump/archive and retained evidence.')

    def preflight(self, archive, sums, compatibility):
        from .admission import require_settled
        require_settled(self.layout)
        operation_check(self.layout)
        self.state, release = self.worker.validate()
        self.worker.state = self.state
        if self.state.get('directory_filesystem_identity') is None and self.worker.filesystem_proof is None:
            raise Refusal('Legacy Upgrade requires exact supported filesystem attestation before stop; unknown identities are not adopted.')
        verify_link(self.layout, release)
        files, target = self.package_inputs.source() if self.package_inputs else archive_input(archive, sums, prepared=self.package is not None)
        if len(encoded(target)) > SOURCE_INVENTORY_LIMIT:
            raise Refusal('Release inventory exceeds install-state reader capacity.')
        current_files = source_files(release, self.state, self.layout)
        if self.package is not None:
            from .deterministic import declaration as software_contract
            declaration,raw,attachments=software_contract(self,current_files,files,target)
        else:
            declaration,raw,attachments=compat.load(compatibility,sums,self.state,target)
            if declaration['format']!='craftcore-pair-v2':
                raise Refusal('Historical input requires pair-v2; use the complete package for ordinary Upgrade.')
        compat.service_contract(current_files, files)
        from .settings import selected, APPLICATION
        preview_settings=dict(selected(self.state))
        preview_settings['application']=preview_settings.get('application',dict(APPLICATION))
        from .admission import describe
        preview_payload=describe(self.layout)
        preview=dict(self.state,**target,schema=3,config_revision=self.state.get('config_revision',1),settings=preview_settings,
                     admission=preview_payload)
        renderer=Installer(self.layout,self.probe);renderer.state=preview
        preview_outputs={str(path):(mode,data) for path,data,mode in renderer.service_artifacts(files)}
        doctor.prospective_units(self.layout,preview,preview_outputs)
        if self.state['schema']==1:
            for name in ('web.conf','mcp.conf'):
                path=self.layout.config/name
                if path.exists() or path.is_symlink():
                    raise Refusal('Legacy target generated destination is occupied; no adoption before stop.')
        from .release import validate_state_readers
        validate_state_readers(files,preview,self.layout)
        # Candidate lifecycle/state readers must have the same code-owned
        # contract as the caller, preventing a switch to older readers.
        for module in Path(__file__).parent.glob('*.py'):
            name = 'scripts/craftcore_cli/'+module.name
            if name not in files or files[name][1] != read_file(module):
                raise Refusal('Unsupported candidate lifecycle reader contract.')
            if 'reverse' in declaration['directions'] and current_files.get(name) != files[name]:
                raise Refusal('Previous CLI lacks the exact supported reverse lifecycle/state contract.')
        scripts=Path(__file__).resolve().parents[1]
        for name in ('provision.py','uninstall.py','init-installation.sh','installation.override.yml'):
            key='scripts/postgres/'+name
            if key not in files or read_file(scripts/'postgres'/name,2*1024*1024)!=files[key][1]:
                raise Refusal('Target PostgreSQL helper inputs differ from the executing bootstrap.')
        prerequisites(self.probe)
        self.observations(self.state, release, declaration, side='source')
        self.capacity(files, declaration, release)
        if doctor.doctor(self.layout, self.probe):
            raise Refusal('Current read-only Doctor failed; use separate recovery before upgrade.')
        previous = self.worker.states()
        if any(previous[n]['ActiveState'] != 'active' for n in ('craftcore-backend.service','craftcore-web.service')):
            raise Refusal('Upgrade requires a healthy, previously active core; use a separate recovery procedure.')
        doctor.runtime_configuration(self.layout, self.state, self.probe)
        if parse_json(health(url(self.state, 'backend', '/api/health'))).get('status') != 'ok':
            raise Refusal('Current core health is not verified; use separate recovery.')
        self.worker.database(self.state, release, idle=False)
        self.worker.processes(storage_plan(self.layout, release)[0], previous, release)
        print('Upgrade '+self.state['release']['version']+' -> '+target['release']['version']+
              '; one maintenance window includes verified unencrypted sensitive Backup and isolated build. '
              'Reverse is '+('eligible only after fresh proofs.' if 'reverse' in declaration['directions'] else 'NOT supported; manual clean-target recovery only.'))
        # JSON escaping prevents terminal-control sequences in publisher notes.
        print(encoded({'release_notes': declaration['release_notes']}).decode().strip())
        return release, files, target, declaration, raw, attachments

    def begin(self, kind, source, target, compatibility_hash):
        directory(self.root, 0o700)
        opid = uuid.uuid4().hex
        self.work = self.root/opid
        directory(self.work, 0o700)
        structural=getattr(self,'structural_catalog',None)
        structural_sha=None
        if structural is not None:
            raw_catalog=encoded(structural)
            new_file(self.work/'structural-catalog.json',raw_catalog,0o600)
            structural_sha=digest(raw_catalog)
        self.record = dict(format=1, id=opid, kind=kind, stage='backup_pending',
            created_utc=datetime.now(timezone.utc).isoformat(), source=compat.identity(source),
            target=compat.identity(target), previous=compat.identity(source),
            compatibility_sha256=compatibility_hash, backup=None, previous_services=None,
            command_guard=None, switch_attempted=False, switched=False,
            startup_may_have_occurred=False, database_environment=getattr(self,'database_environment',None),
            structural_catalog_sha256=structural_sha, recovery=RECOVERY)
        self.worker.operation_id = opid
        self.stage('backup_pending')
        source_raw=read_file(self.layout.state_file, CONTROL_STATE_LIMIT, protected=True,mode=0o600)
        if parse_json(source_raw)!=source:
            raise Refusal('Source state changed before original byte snapshot.')
        new_file(self.work/'source-state.json', source_raw, 0o600)
        new_file(self.work/'target-identity.json', encoded(target), 0o600)

    def early_admission(self, source):
        from . import admission
        payload = admission.describe(self.layout)
        changes = {}
        for name in APPS:
            path = self.layout.units/name
            raw = read_file(path, protected=True, mode=0o644)
            if source['artifacts'].get(str(path), {}).get('sha256') != digest(raw):
                raise Refusal('Legacy admission requires positively owned exact APP units.')
            # Existing guarded releases already use the supported installed payload.
            desired = raw if source.get('admission') else admission.gated(raw, self.layout, name, payload)
            changes[str(path)] = dict(old_sha256=digest(raw), desired_sha256=digest(desired),
                                      old=raw.hex(), desired=desired.hex())
        transition = dict(source_state_sha256=digest(read_file(self.layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600)),
                          payload=source.get('admission', payload), units=changes, published=[], publishing=None, ready=False)
        self.stage('admission_pending', admission=transition)
        self.worker.stage = self.work
        if not source.get('admission'):
            if admission.publish(self.layout) != payload:
                raise Refusal('Copied admission identity differs from verified target.')
        for raw, change in changes.items():
            transition['publishing'] = raw
            self.stage('admission_pending',admission=transition)
            path = Path(raw)
            if digest(read_file(path, protected=True, mode=0o644)) != change['old_sha256']:
                raise Refusal('Owned APP unit changed before admission publication.')
            if change['old_sha256'] != change['desired_sha256']:
                temporary = path.with_name(path.name+'.admission-next')
                new_file(temporary, bytes.fromhex(change['desired']), 0o644)
                os.replace(temporary, path)
                sync_directory(path.parent)
            if digest(read_file(path,protected=True,mode=0o644)) != change['desired_sha256']:
                raise Refusal('Admission unit publication is unverified.')
            transition['published'].append(raw)
            transition['publishing'] = None
            self.stage('admission_pending',admission=transition)
        self.effect(['systemctl','daemon-reload'])
        doctor.services(self.layout, source, self.probe, require_running=False)
        transition['ready'] = True
        self.stage('admission_ready', admission=transition)

    def target_outputs(self, state, files):
        from .common import environment, encode_environment
        from .admission import publish
        from .settings import APPLICATION, selected
        legacy_initial = state['schema']==1
        settings = dict(selected(state))
        settings['application'] = settings.get('application', dict(APPLICATION))
        if state.get('directory_filesystem_identity') is None:
            raise Refusal('Legacy filesystem identity requires explicit exact attestation before schema3 activation.')
        from .filesystem_identity import observe_directories, verify
        verify(state, probe=self.probe)
        receipts = dict(state.get('directory_receipts', {}))
        destination = release_path(self.layout, state)
        st = secure(destination, directory=True, mode=0o755)
        receipts[str(destination)] = [st.st_dev,st.st_ino]
        state.update(directory_receipts=receipts, directory_filesystem_identity=observe_directories(receipts, self.probe))
        state.update(schema=3, settings=settings, config_revision=state.get('config_revision',1),
                     admission=publish(self.layout))
        payload = state['admission']
        state['artifacts'][payload['path']] = dict(sha256=payload['sha256'], mode=0o700)
        worker = Installer(self.layout, self.probe)
        worker.state = state
        outputs = {str(path):(mode,data) for path,data,mode in worker.service_artifacts(files)}
        _, values = postgres_values(self.layout, state['instance'], state['postgres_port'])
        outputs[str(self.layout.config/'backend.env')] = (0o400, encode_environment(environment(self.layout, values, state)))
        for raw,(mode,data) in outputs.items():
            if raw not in state['artifacts']:
                path=Path(raw)
                if (not legacy_initial or path not in (self.layout.config/'web.conf',self.layout.config/'mcp.conf')
                        or path.exists() or path.is_symlink()):
                    raise Refusal('Target generated output is outside the positively owned or exact absent legacy set.')
            state['artifacts'][raw] = dict(mode=mode, sha256=digest(data))
        return outputs

    def publish_outputs(self, source, state, outputs):
        from .admission import overlay
        expected = overlay(self.layout, source)['artifacts']
        changes = []
        for raw,(mode,data) in outputs.items():
            path = Path(raw)
            if raw not in expected:
                if (source['schema']!=1 or path not in (self.layout.config/'web.conf',self.layout.config/'mcp.conf')
                        or path.exists() or path.is_symlink()):
                    raise Refusal('New target output is outside the exact absent legacy set.')
                old=None
            else:
                old = read_file(path, protected=True, mode=mode)
                if digest(old) != expected[raw]['sha256']:
                    raise Refusal('Source output changed before target publication.')
            changes.append(dict(path=raw, mode=mode, old=old.hex() if old is not None else None, desired=data.hex()))
        new_file(self.work/'target-configuration-intent.json', encoded(changes), 0o600)
        self.stage('prepared', target_configuration_sha256=digest(encoded(changes)))
        before = self.persistence_markers(source, release_path(self.layout, source))
        if before != self.record['persistence_markers']:
            raise Refusal('Persistence changed before target output publication.')
        expected_config = {rel:checksum(path) for path,rel,st in entries(self.layout.config) if stat.S_ISREG(st.st_mode)}
        published=[]
        for change in changes:
            self.stage('prepared',output_pending=change['path'],outputs_published=published)
            path = Path(change['path'])
            old, desired = bytes.fromhex(change['old']) if change['old'] is not None else None, bytes.fromhex(change['desired'])
            if self.layout.config in path.parents:
                expected_config[path.relative_to(self.layout.config).as_posix()] = digest(desired)
            if (old is None and (path.exists() or path.is_symlink())
                    or old is not None and read_file(path, protected=True, mode=change['mode']) != old):
                raise Refusal('Owned or exact absent output changed during target publication.')
            if old != desired:
                temporary = path.with_name(path.name+'.upgrade-next')
                new_file(temporary, desired, change['mode'])
                if old is None:
                    os.link(temporary,path,follow_symlinks=False)  # Atomic no-overwrite publication.
                    temporary.unlink()
                else:
                    os.replace(temporary, path)
                sync_directory(path.parent)
            if read_file(path,protected=True,mode=change['mode']) != desired:
                raise Refusal('Target output publication is unverified.')
            published.append(change['path'])
            self.stage('prepared',output_pending=None,outputs_published=published)
        # This is the first point at which a loaded target graph can exist.
        self.effect(['systemctl','daemon-reload'])
        doctor.services(self.layout, state, self.probe, require_running=False)
        after = self.persistence_markers(source, release_path(self.layout, source))
        if after['configuration_sha256'] != digest(encoded(expected_config)):
            raise Refusal('Unexpected config change outside exact target outputs.')
        if any(before[key] != after[key] for key in before if key != 'configuration_sha256'):
            raise Refusal('Persistent authority changed during generated-output publication.')
        # Every config output change above had exact old/desired accounting.
        self.record['persistence_markers'] = after
        self.stage('prepared')

    def prospective(self, state, destination, outputs):
        # The real target state reader and artifact/source readers run on an
        # explicit view. Live current/state are never swapped for preflight.
        checked = load_state(self.layout, prospective_bytes=encoded(state))
        worker = Installer(self.layout, self.probe)
        worker.state = checked
        if worker.release != destination:
            raise Refusal('Prospective release identity differs.')
        worker.verify_source()
        from .release import metadata, validate_state_readers
        if checked.get('schema') == 3:
            reader='apps/server/app/installation_config.py'
            validate_state_readers({reader:(checked['files'][reader]['mode'],read_file(destination/reader,protected=True))},checked,self.layout)
        from .release import metadata
        if metadata(read_file(destination/'VERSION',protected=True),read_file(destination/'release.json',protected=True)) != checked['release']:
            raise Refusal('Prospective release metadata differs from its composed identity.')
        worker.verify_artifacts(prospective_outputs=outputs)
        if outputs:
            doctor.prospective_units(self.layout,checked,outputs)
        doctor.dependency_check(destination, self.probe)
        from .nul_profiles import generated_receipt
        generated_receipt(destination, checked, self.layout)
        return checked

    def prepare(self, files, target):
        destination = release_path(self.layout, target)
        if destination.exists() or destination.is_symlink():
            raise Refusal('Candidate release directory already exists; no adoption or overwrite. '+RECOVERY)
        directory(destination, 0o755)
        installer = Installer(self.layout, self.probe)
        installer.package_inputs = self.package_inputs
        installer.state = dict(target, artifacts=dict(self.state.get('artifacts', {})))
        installer.step_release(files)
        from .nul_profiles import begin_generated
        installer._generated_upgrade = True  # Existing governed preparation boundary; not a caller/state flag.
        begin_generated(installer)  # Fresh target, before even build HOME exists.
        scratch = destination/'.build-home'
        directory(scratch, 0o700)
        def build(argv, *, env=None, cwd=Path('/'), timeout=120):
            command = ['bwrap', '--die-with-parent', '--unshare-pid', '--unshare-ipc', '--unshare-uts',
                       '--unshare-user', '--disable-userns', '--cap-drop', 'ALL', '--ro-bind', '/', '/',
                       '--bind', str(destination), str(destination), '--proc', '/proc', '--dev', '/dev',
                       '--tmpfs', '/tmp', '--tmpfs', '/run', '--tmpfs', '/root', '--tmpfs', '/home',
                       '--tmpfs', str(self.layout.config), '--tmpfs', str(self.layout.state),
                       '--tmpfs', str(self.layout.backups), '--setenv', 'HOME', str(scratch),
                       '--setenv', 'TMPDIR', '/tmp', '--chdir', str(cwd), '--', *map(str, argv)]
            self.effect(command, timeout=timeout)
        installer.run = build
        installer.step_dependencies(files)
        target['artifacts'] = installer.state['artifacts']
        doctor.dependency_check(destination, self.probe)
        installer.verify_source()
        return destination

    def effect(self, argv, *, timeout=90):
        # Backup's durable command guard + bounded group cleanup is reused for
        # every manager/build command. Manager completion is separately checked.
        self.stage(self.record['stage'], command_guard={'status': 'unsettled'})
        self.worker.run(argv, timeout=timeout)
        self.stage(self.record['stage'], command_guard=None)

    def account_generated_receipt(self, source, release, target):
        # The only authorized configuration addition during preparation is the
        # exact new build receipt. Every previous config byte remains protected.
        from .nul_profiles import generated_receipt, membership_path
        generated_receipt(release_path(self.layout, target), target, self.layout)
        path = membership_path(self.layout, target)
        reference = target.get('artifacts', {}).get(str(path))
        if reference is None:
            raise Refusal('Prepared build lacks its protected membership reference. '+RECOVERY)
        config = {rel:checksum(p) for p,rel,st in entries(self.layout.config) if stat.S_ISREG(st.st_mode)}
        complete = digest(encoded(config))
        if config.pop(path.relative_to(self.layout.config).as_posix(), None) != reference['sha256']:
            raise Refusal('Prepared membership publication is unverified. '+RECOVERY)
        before = self.record['persistence_markers']
        if digest(encoded(config)) != before['configuration_sha256']:
            raise Refusal('Previous configuration bytes changed during preparation. '+RECOVERY)
        after = self.persistence_markers(source, release)
        if after != dict(before, configuration_sha256=complete):
            raise Refusal('Persistence changed while accounting for build evidence. '+RECOVERY)
        self.record['persistence_markers'] = after

    def persistence_markers(self, state, release):
        # Hash in memory/private state only: no key/token/config values in logs.
        config = {rel:checksum(path) for path,rel,st in entries(self.layout.config) if stat.S_ISREG(st.st_mode)}
        oauth_state_path = self.layout.state/'mcp/oauth-state.json'
        if oauth_state_path.exists():
            secure(oauth_state_path,mode=0o600)
        return dict(configuration_sha256=digest(encoded(config)),
                    oauth_sha256=checksum(oauth_state_path) if oauth_state_path.exists() else None,
                    mcp_lineage=self.worker.database(state,release,idle=False)['mcp_lineage'])

    def start_verify(self, state, release, declaration, previous):
        self.quiescent(state, release)
        self.observations(state, release, declaration, side='target' if self.record['kind']=='upgrade' else 'source', stopped=True)
        self.stage('startup_intent', startup_may_have_occurred=True)
        if state.get('admission'):
            from .admission import intent
            intent(self.layout, 'upgrade', self.record['id'], [n for n in APPS if previous[n]['ActiveState']=='active'], startup=True)
        for name in reversed(APPS):
            if previous[name]['ActiveState'] == 'active':
                doctor.services(self.layout, state, self.probe, require_running=False)
                self.effect(['systemctl', 'start', name])
                if self.worker.states()[name]['ActiveState'] != 'active':
                    raise Refusal('Service startup is unverified. '+RECOVERY)
        self.stage('verification')
        deadline = time.monotonic()+60
        while time.monotonic() < deadline:
            try:
                if parse_json(health(url(self.state, 'backend', '/api/health'))).get('status') != 'ok' or not health(url(self.state, 'web', '/')):
                    raise Refusal('Health response mismatch.')
                break
            except (OSError, Refusal):
                time.sleep(1)
        else:
            raise Refusal('Bounded health verification failed. '+RECOVERY)
        if doctor.doctor(self.layout, self.probe, lifecycle_operation=self.record['id']):
            raise Refusal('Read-only Doctor failed after startup. '+RECOVERY)
        if self.persistence_markers(state,release) != self.record['persistence_markers']:
            raise Refusal('Configuration/A7/Vault/OAuth lineage or token bytes changed during transition. '+RECOVERY)
        # Fresh catalog and safety checks after possible startup writes; do not
        # mistake a successful HTTP response for persistence compatibility.
        self.observations(state, release, declaration, side='target' if self.record['kind']=='upgrade' else 'source')
        self.worker.database(state, release, idle=False)
        for name in APPS:
            if self.worker.states()[name]['ActiveState'] != previous[name]['ActiveState']:
                raise Refusal('Managed service state drift; disabled services must stay inactive. '+RECOVERY)

    def upgrade(self, archive, sums, compatibility, *, confirmed=False, maintenance=False, sensitive=False, writers=False):
        if os.geteuid() != 0:
            raise Refusal('Upgrade requires root; no implicit sudo.')
        self.preflight(archive, sums, compatibility)
        if not confirmed:
            print('Read-only preflight only. Confirm with --yes --stop-services --acknowledge-sensitive --writers-stopped.')
            return 0
        if not (maintenance and sensitive and writers):
            raise Refusal('Upgrade requires --stop-services --acknowledge-sensitive --writers-stopped.')
        with lifecycle_lock():
            release, files, target, declaration, raw, attachments = self.preflight(archive, sums, compatibility)
            source = dict(self.state)
            self.worker.session_contract_v2 = declaration['format'] in ('craftcore-pair-v2', 'craftcore-transition-v1', 'craftcore-transition-v2')
            if self.worker.session_contract_v2:
                self.structural_catalog=declaration['prerequisites']['structural_catalog']
            self.begin('upgrade', source, target, digest(raw))
            print('Upgrade operation: '+self.record['id'], flush=True)
            try:
                new_file(self.work/'source-runtime.json', encoded(runtime_snapshot(release)), 0o600)
                new_file(self.work/'compatibility.json', raw, 0o600)
                for name, data in attachments.items():
                    new_file(self.work/name, data, 0o600)
                new_file(self.work/'SHA256SUMS', ('\n'.join([digest(raw)+'  compatibility.json',
                    *(digest(data)+'  '+name for name, data in attachments.items())])+'\n').encode(), 0o600)
                if self.worker.filesystem_proof is not None:
                    new_file(self.work/'legacy-filesystem-observation.json',encoded(self.worker.filesystem_proof),0o600)
                if declaration['format'] in ('craftcore-pair-v2', 'craftcore-transition-v1', 'craftcore-transition-v2'):
                    self.early_admission(source)
                self.record['persistence_markers'] = self.persistence_markers(source,release)
                self.record['previous_services'] = self.worker.states()
                self.stage('backup_pending')
                backup = self.worker._backup_locked(leave_stopped=True)
                self.stage('services_stopped', backup={k: backup[k] for k in ('backup_id','path','sha256','verified','evidence')})
                if backup['release'] != source['release'] or backup['inputs_sha256'] != source['inputs_sha256']:
                    raise Refusal('Backup handoff identity differs.')
                verify_archive(Path(backup['path']), backup['sha256'])
                self.quiescent(source, release)
                self.observations(source, release, declaration, side='source', stopped=True)
                self.stage('preparation_pending')
                destination = self.prepare(files, target)
                self.account_generated_receipt(source, release, target)
                if compat.observe_dependencies(self.probe, destination) != declaration['prerequisites']['target_dependencies']:
                    raise Refusal('Prepared candidate resolved dependencies differ from exact-pair evidence.')
                new_file(self.work/'target-runtime.json', encoded(runtime_snapshot(destination)), 0o600)
                self.stage('prepared')
                self.quiescent(source, release)
                relocation = relocate(self.layout, source, release, backup=backup, stopped=True)
                if relocation is not None:
                    source = dict(source, mtproto_layout='persistent-v1')
                    save_state(self.layout, source)
                    if self.record.get('admission'):
                        self.record['admission']['effective_source_state_sha256'] = digest(read_file(self.layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600))
                        self.stage(self.record['stage'])
                self.quiescent(source, release)
                from .filesystem_identity import upgrade_state
                target_source = upgrade_state(source, self.worker.filesystem_proof, self.probe)
                next_state = dict(target_source, **target, schema_level=target['release']['schema_level'], mtproto_layout='persistent-v1')
                if declaration['format'] in ('craftcore-pair-v2', 'craftcore-transition-v1', 'craftcore-transition-v2'):
                    next_state['database_structural_catalog']=declaration['prerequisites']['structural_catalog']
                    next_state['database_environment']=self.database_environment
                outputs = self.target_outputs(next_state, files) if declaration['format'] in ('craftcore-pair-v2', 'craftcore-transition-v1', 'craftcore-transition-v2') else {}
                self.prospective(next_state, destination, outputs)
                if outputs:
                    self.publish_outputs(source, next_state, outputs)
                # Source-state inventory stays only in a private evidence file.
                new_file(self.work/'target-state.json', encoded(next_state), 0o600)
                self.stage('switch_pending', switch_attempted=True)
                switch_current(self.layout, release, destination)
                self.stage('switched', switched=True)
                save_state(self.layout, next_state)
                self.worker.state = next_state
                self.start_verify(next_state, destination, declaration, backup['previous_services'])
                self.stage('completed')
                if next_state.get('admission'):
                    from .admission import settle
                    settle(self.layout)
                publish_json(self.root/'previous.json', {'format': 1, 'operation_id': self.record['id']})
                print('Upgrade verified; pre-upgrade Backup and previous release retained. Runtime release acceptance remains separate.')
                return 0
            except BaseException as error:
                reason=str(error) if isinstance(error,Refusal) else 'Unexpected executor failure; inspect protected diagnostics.'
                import traceback
                new_file(self.work/'failure.log',traceback.format_exc().encode(),0o600)
                self.stage('failed_uncertain',failed_stage=self.record['stage'],failure_reason=reason)
                raise Refusal('Upgrade failed: '+reason+' '+RECOVERY) from None

    def reconciled_command_collision(self, record, active, destination):
        from .admission_guard import process_identity
        from .package_io import file_hash
        prior_attempt = record.get('resume_attempt', '')
        if (record['stage'] != 'failed_uncertain' or record.get('failed_stage') != 'startup_intent'
                or record.get('command_guard') != {'status': 'unsettled'}
                or record.get('startup_may_have_occurred') is not True
                or not __import__('re').fullmatch('[0-9a-f]{32}', prior_attempt)):
            raise Refusal('No supported startup command collision to reconcile. '+RECOVERY)
        before_path = self.work/('resume-'+prior_attempt+'-before.json')
        before = parse_json(read_file(before_path, 65536, protected=True, mode=0o600))
        if (before['stage'] != 'switched' or before.get('command_guard') is not None
                or before.get('startup_may_have_occurred') is not False
                or record != dict(before, stage='failed_uncertain', failed_stage='startup_intent',
                                  startup_may_have_occurred=True, command_guard={'status': 'unsettled'},
                                  resume_attempt=prior_attempt)):
            raise Refusal('Protected startup attempt does not match the supported failure. '+RECOVERY)
        checksums = []
        for name in ('upgrade.py', 'backup.py', 'install.py'):
            member = 'scripts/craftcore_cli/'+name
            checksum = file_hash(destination/member)
            if checksum != active['files'][member]['sha256']:
                raise Refusal('Recorded operator code changed. '+RECOVERY)
            checksums.append(checksum)
        if digest(encoded(checksums)) != OLD_COMMAND_SEQUENCE:
            raise Refusal('Recorded executor is outside the known guard-collision contract. '+RECOVERY)
        boundary = secure(before_path, mode=0o600).st_mtime_ns
        if {path.name for path in self.work.glob('command-*')} != {'command-1','command-1.settled'}:
            raise Refusal('Original command journal does not prove a collision. '+RECOVERY)
        for name, value in (('command-1',b'unsettled\n'),('command-1.settled',b'completed\n')):
            guard = self.work/name
            if (secure(guard, mode=0o600).st_mtime_ns >= boundary
                    or read_file(guard, 128, protected=True, mode=0o600) != value):
                raise Refusal('Original command reservation is not older than the failed attempt. '+RECOVERY)
        intent_path = self.layout.state/'lifecycle/startup-intent.json'
        intent = parse_json(read_file(intent_path, protected=True, mode=0o600))
        if (intent['operation_id'] != record['id'] or intent['kind'] != 'upgrade' or intent['status'] != 'startup'
                or intent['boot_id'] != Path('/proc/sys/kernel/random/boot_id').read_text().strip()
                or intent['current'] != str(destination)
                or intent['state_sha256'] != digest(read_file(self.layout.state_file, CONTROL_STATE_LIMIT,
                                                              protected=True, mode=0o600))
                or intent['payload_sha256'] != active['admission']['sha256']
                or secure(intent_path, mode=0o600).st_mtime_ns <= boundary):
            raise Refusal('Original startup permit cannot be reconciled. '+RECOVERY)
        try:
            controller = process_identity(intent['controller_pid'])
        except (FileNotFoundError, ProcessLookupError):
            controller = None
        if controller == intent['controller_start_ticks']:
            raise Refusal('Original startup controller is still active. '+RECOVERY)
        previous = record['previous_services']
        if intent['eligible_previous_states'] != {unit:'active' for unit in APPS if previous[unit]['ActiveState']=='active'}:
            raise Refusal('Original startup unit authority differs. '+RECOVERY)
        for name, status in self.worker.states().items():
            if status['ActiveState'] != 'inactive' or status['MainPID'] != '0' or status['Job'] not in ('', '0'):
                raise Refusal('App service started or still has an unsettled manager job. '+RECOVERY)
            stamp = self.probe.run(['systemctl', 'show', name, '--property=ExecMainStartTimestamp',
                                    '--value', '--timestamp=unix'])
            if stamp and (not stamp.startswith('@') or not stamp[1:].isdigit()
                          or int(stamp[1:]) >= boundary // 10**9):
                raise Refusal('Application startup may have occurred after the failed Resume. '+RECOVERY)
        return {'contract': 'resume-command-reservation-v1', 'previous_attempt': prior_attempt,
                'previous_executor': record['target']['package_sha256'],
                'corrected_executor': self.package['sha256'], 'verified_result': 'no_start_command_issued'}

    def resume(self, operation_id, *, confirmed=False, maintenance=False, sensitive=False, writers=False,
               corrected_executor=False):
        """Resume the recorded package after publication, before the first APP start."""
        import re
        if (os.geteuid() != 0 or self.package_inputs is None or not self.package
                or not re.fullmatch('[0-9a-f]{32}', operation_id)):
            raise Refusal('Resume requires root, the verified complete package, and a valid operation ID.')
        if not (confirmed and maintenance and sensitive and writers):
            raise Refusal('Resume requires the same explicit maintenance confirmations as Upgrade.')
        with lifecycle_lock():
            record = read_operation(self.layout)
            if (not record or record['id'] != operation_id or record['kind'] != 'upgrade'
                    or not record.get('switched') or not record.get('switch_attempted')):
                raise Refusal('Resume requires the recorded target publication checkpoint. '+RECOVERY)
            if not corrected_executor and (
                    record['stage'] != 'switched' and not (
                        record['stage'] == 'failed_uncertain' and record.get('failed_stage') == 'switched')
                    or record['startup_may_have_occurred'] or record.get('command_guard') is not None):
                raise Refusal('Resume supports only the recorded pre-start checkpoint with no unsettled effects. '+RECOVERY)
            self.work = self.root/operation_id
            secure(self.work, directory=True, mode=0o700)
            original = read_file(self.work/'operation.json', protected=True, mode=0o600)
            if parse_json(original) != record:
                raise Refusal('Operation record copies disagree; no Resume.')
            source = parse_json(read_file(self.work/'source-state.json', CONTROL_STATE_LIMIT, protected=True, mode=0o600))
            target = parse_json(read_file(self.work/'target-identity.json', CONTROL_STATE_LIMIT, protected=True, mode=0o600))
            _, package_target = self.package_inputs.source()
            raw = read_file(self.work/'compatibility.json', protected=True, mode=0o600)
            declaration, _, _ = compat.load(self.work/'compatibility.json', self.work/'SHA256SUMS', source, target)
            original_build = declaration.get('build') or {}
            if (compat.identity(source) != record['source'] or compat.identity(target) != record['target']
                    or digest(raw) != record['compatibility_sha256']
                    or original_build.get('sha256') != record['target'].get('package_sha256')
                    or original_build.get('instance') != self.package['instance']
                    or original_build.get('kind') != self.package['kind']):
                raise Refusal('Original package identity does not match the recorded operation.')
            if corrected_executor:
                if original_build['sha256'] == self.package['sha256']:
                    raise Refusal('A corrected executor requires a different verified package.')
            elif compat.identity(package_target) != record['target'] or original_build != self.package:
                raise Refusal('Package or executor identity does not match the recorded operation.')
            active = load_state(self.layout)
            if (compat.identity(active) != record['target'] or active['instance'] != self.package['instance']
                    or read_file(self.layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600) !=
                        read_file(self.work/'target-state.json', CONTROL_STATE_LIMIT, protected=True, mode=0o600)):
                raise Refusal('Live target state was not fully published or differs from the protected checkpoint.')
            destination = release_path(self.layout, active)
            verify_link(self.layout, destination)
            expected_runtime = parse_json(read_file(self.work/'target-runtime.json', 32*1024*1024,
                                                    protected=True, mode=0o600))
            if runtime_snapshot(destination) != expected_runtime:
                raise Refusal('Prepared runtime no longer matches the recorded Upgrade output.')
            backup = record.get('backup') or {}
            backup_path = Path(backup.get('path', '/'))
            if not backup.get('verified') or backup_path.parent != self.layout.backups:
                raise Refusal('Resume requires the verified pre-change Backup.')
            verified = verify_archive(backup_path, backup['sha256'])
            if (verified['source_archive_sha256'] != source['archive_sha256']
                    or verified['source_inventory_sha256'] != source['inputs_sha256']):
                raise Refusal('Verified Backup is bound to another source.')
            self.record = record
            self.worker.operation_id = operation_id
            self.worker.state = self.state = active
            reconciliation = self.reconciled_command_collision(record, active, destination) if corrected_executor else None
            self.database_environment = record['database_environment']
            if self.persistence_markers(active,destination) != record['persistence_markers']:
                raise Refusal('Source persistence no longer matches the recorded checkpoint.')
            self.quiescent(active,destination)
            attempt = uuid.uuid4().hex
            attempt_dir = self.work/('resume-'+attempt)
            directory(attempt_dir, 0o700)
            new_file(attempt_dir/'operation-before.json', original, 0o600)
            if reconciliation is not None:
                new_file(attempt_dir/'reconciliation.json', encoded(reconciliation), 0o600)
            self.worker.stage = attempt_dir
            self.stage('switched', resume_attempt=attempt, command_guard=None, startup_may_have_occurred=False)
            try:
                self.start_verify(active, destination, declaration, record['previous_services'])
                self.stage('completed')
                from .admission import settle
                settle(self.layout)
                publish_json(self.root/'previous.json', {'format': 1, 'operation_id': operation_id})
            except BaseException:
                self.stage('failed_uncertain', failed_stage=self.record['stage'])
                raise Refusal('Resume failed; original evidence was retained. '+RECOVERY) from None
        print('Upgrade verified after Resume. Original attempt history retained.')
        return 0

    def rollback(self, *, confirmed=False, maintenance=False, writers=False):
        if os.geteuid() != 0:
            raise Refusal('Rollback requires root; no implicit sudo.')
        operation_check(self.layout)
        reference = parse_json(read_file(self.root/'previous.json', protected=True, mode=0o600))
        if set(reference) != {'format','operation_id'} or reference['format'] != 1 or not __import__('re').fullmatch('[0-9a-f]{32}', reference['operation_id']):
            raise Refusal('Recorded previous-release identity is invalid.')
        prior = self.root/reference['operation_id']
        record = parse_json(read_file(prior/'operation.json', protected=True, mode=0o600))
        if record.get('stage') != 'completed' or record.get('kind') != 'upgrade':
            raise Refusal('No completed verified previous release is eligible. '+RECOVERY)
        state, release = self.worker.validate()
        old = parse_json(read_file(prior/'source-state.json', CONTROL_STATE_LIMIT, protected=True, mode=0o600))
        old_release = release_path(self.layout, old)
        source_files(old_release, old, self.layout)
        if runtime_snapshot(old_release) != parse_json(read_file(prior/'source-runtime.json',32*1024*1024,protected=True,mode=0o600)):
            raise Refusal('Preserved previous runtime artifacts differ from recorded evidence.')
        if runtime_snapshot(release) != parse_json(read_file(prior/'target-runtime.json',32*1024*1024,protected=True,mode=0o600)):
            raise Refusal('Current runtime artifacts differ from prepared candidate evidence.')
        if compat.identity(state) != record['target']:
            raise Refusal('Current release differs from recorded upgrade; arbitrary version rollback is prohibited.')
        declaration, raw, _ = compat.load(prior/'compatibility.json', prior/'SHA256SUMS', old, state)
        if digest(raw) != record['compatibility_sha256'] or 'reverse' not in declaration['directions'] or old.get('mtproto_layout') != 'persistent-v1':
            raise Refusal('No exact reverse proof or previous release is legacy-only; use manual clean-target recovery.')
        compat.service_contract(source_files(release, state, self.layout), source_files(old_release, old, self.layout))
        self.worker.state = state
        self.observations(state, release, declaration, side='target')
        self.worker.database(state, release, idle=False)
        previous = self.worker.states()
        self.worker._running_checks(state, release, storage_plan(self.layout, release)[0], previous)
        print('Rollback to recorded '+old['release']['version']+' only; PostgreSQL, Workspaces, OAuth and session bytes are not restored.')
        if not confirmed:
            print('Read-only preflight only; explicit maintenance/writer confirmation is required.')
            return 0
        if not (maintenance and writers):
            raise Refusal('Rollback requires --yes --stop-services --writers-stopped.')
        with lifecycle_lock():
            # Recheck all mutable gates inside the same lifecycle boundary.
            operation_check(self.layout)
            if self.worker.validate()[0] != state:
                raise Refusal('Installation changed since rollback preflight.')
            self.observations(state, release, declaration, side='target')
            previous = self.worker.states()
            if any(previous[n]['ActiveState'] != 'active' for n in ('craftcore-backend.service','craftcore-web.service')):
                raise Refusal('Unhealthy/stopped source needs separately reviewed recovery; health failure alone cannot authorize rollback.')
            self.worker._running_checks(state, release, storage_plan(self.layout, release)[0], previous)
            self.begin('rollback', state, old, digest(raw))
            try:
                self.worker.stage = self.work
                self.record['persistence_markers'] = self.persistence_markers(state,release)
                self.record['previous_services'] = previous
                self.record['backup'] = record['backup']
                self.record['compatibility_operation'] = reference['operation_id']
                self.stage('services_stopped')
                self.worker.database(state, release, idle=False)
                for name in APPS:
                    doctor.services(self.layout, state, self.probe, require_running=False)
                    if previous[name]['ActiveState'] == 'active':
                        self.effect(['systemctl','stop',name])
                self.quiescent(state, release)
                self.observations(state, release, declaration, side='target')
                source_files(old_release, old, self.layout)
                if runtime_snapshot(old_release) != parse_json(read_file(prior/'source-runtime.json',32*1024*1024,protected=True,mode=0o600)):
                    raise Refusal('Previous runtime artifacts changed during rollback maintenance.')
                self.stage('switch_pending', switch_attempted=True)
                switch_current(self.layout, release, old_release)
                self.stage('switched', switched=True)
                # Retain current config/artifact hashes and A7/instance identity.
                next_state = dict(state, **{k: old[k] for k in ('release','archive_sha256','inputs_sha256','files','schema_level')})
                save_state(self.layout, next_state)
                self.start_verify(next_state, old_release, declaration, previous)
                self.stage('completed')
                print('Recorded application rollback verified; no database or file restoration performed.')
                return 0
            except BaseException:
                self.stage('failed_uncertain', failed_stage=self.record['stage'])
                raise Refusal('Rollback failed or was interrupted. '+RECOVERY) from None
