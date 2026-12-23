"""One fixed-layout, operator-attended maintenance-window backup; no restore."""
from __future__ import annotations
from .common import CONTROL_STATE_LIMIT
from .settings import url
from datetime import datetime, timezone
import os
from pathlib import Path
import platform
import re
import signal
import shutil
import stat
import subprocess
import uuid

from .common import (ENV, LAYOUT, Probe, Refusal, encoded, parse_json, postgres_values,
                     read_environment, read_file, secure, vault_key, health)
from . import doctor
from .install import (Installer, lifecycle_lock, load_state, new_file, sync_directory,
                      group_active, stop_group)
from .backup_archive import inventory, write_archive, publish, checksum

APPS = ('craftcore-web.service', 'craftcore-mcp-remote.service', 'craftcore-backend.service')


def descriptor_flags(raw):
    matches = re.findall(r'^flags:\s+([0-7]+)$', raw, re.MULTILINE)
    if len(matches) != 1:
        return None
    flags = int(matches[0], 8)
    if flags & getattr(os, 'O_PATH', 0):
        return False
    mode = flags & os.O_ACCMODE
    return mode in (os.O_WRONLY, os.O_RDWR) if mode != os.O_ACCMODE else None


def storage_plan(layout, release):
    if {p.name for p in layout.config.iterdir()} - {'credential_master_key','backend.env','nginx.conf','web.conf','mcp.conf','postgres','install-logs'}:
        raise Refusal('Unknown configuration files; portable recovery reconciliation is unsupported.')
    if {p.name for p in (layout.config/'postgres').iterdir()} - {'.env.postgres','.env.client','.lock'}:
        raise Refusal('Unknown PostgreSQL configuration metadata; no adoption or silent exclusion.')
    allowed = {'telegram-mtproto','upgrade','install-state.json','platform','products','home','agent-state','mcp','independent-console'}
    lifecycle = layout.state/'lifecycle'
    if lifecycle.exists() or lifecycle.is_symlink():
        secure(lifecycle,directory=True,mode=0o700)
        allowed.add('lifecycle')
    if {p.name for p in layout.state.iterdir()} - allowed:
        raise Refusal('Unknown persistent state or incomplete installer publication; inspect state directory offline.')
    roots = dict(config=layout.config, platform=layout.state/'platform',
                 products=layout.state/'products', home=layout.state/'home',
                 agent_state=layout.state/'agent-state', installation=layout.state_file)
    if lifecycle.exists():
        roots['lifecycle'] = lifecycle
    secure(layout.state, directory=True, mode=0o700)
    secure(layout.config, directory=True, mode=0o700)
    for name in ('platform','products','home','agent-state','mcp'):
        secure(layout.state/name, directory=True, mode=0o700)
    mcp = layout.state/'mcp'
    if {p.name for p in mcp.iterdir()} - {'oauth-state.json'}:
        raise Refusal('Unknown MCP persistent files; no silent exclusion allowed.')
    if (mcp/'oauth-state.json').exists() or (mcp/'oauth-state.json').is_symlink():
        secure(mcp/'oauth-state.json', mode=0o600)
    console = layout.state/'independent-console'
    if console.exists() or console.is_symlink():
        roots['independent_console'] = console  # Socket => refusal, never reconciliation.
    registry = layout.state/'platform/projects.json'
    projects = parse_json(read_file(registry)) if registry.exists() else {'projects':[]}
    if not isinstance(projects, dict) or set(projects) != {'projects'} or not isinstance(projects['projects'], list):
        raise Refusal('Unsupported project registry.')
    mappings, ids, paths = [], set(), []
    for project in projects['projects']:
        if not isinstance(project, dict) or not isinstance(project.get('id'), str) or not isinstance(project.get('workspaces'), list):
            raise Refusal('Unsupported project/workspace metadata.')
        for workspace in project['workspaces']:
            wid, raw = workspace.get('id'), workspace.get('path')
            if not isinstance(wid, str) or not wid or not isinstance(raw, str):
                raise Refusal('Unknown workspace mapping.')
            path = Path(raw)
            if (any(ord(c)<32 or ord(c)==127 for c in raw) or '\\' in raw or not path.is_absolute() or path.resolve() != path or '..' in path.parts or
                    str(path) != raw or not path.is_dir()):
                raise Refusal('Workspace is missing, unsafe or noncanonical; repair its ownership/path offline.')
            identity = (project['id'],wid)
            if identity in ids or any(path == p or path in p.parents or p in path.parents for p in paths):
                raise Refusal('Overlapping or duplicate workspace identities.')
            ids.add(identity)
            paths.append(path)
            if path.parent == layout.state/'products':
                label = 'products/' + path.name
            else:
                if any(path == p or path in p.parents or p in path.parents for p in (layout.state, layout.root, layout.config, layout.backups, Path('/proc'),Path('/sys'),Path('/dev'),Path('/run'),Path('/etc'),Path('/usr'))):
                    raise Refusal('External Workspace overlaps protected or system storage.')
                label = 'workspace_' + str(len(mappings))
                roots[label] = path
            mappings.append(dict(project_id=project['id'], workspace_id=wid, path=raw, member='files/'+label))
    default = layout.state/'products/_default'
    if default.exists() and not any(p == default for p in paths):
        mappings.append(dict(project_id='default', workspace_id='default', path=str(default), member='files/products/_default'))
    from .mtproto import layout_check
    state = parse_json(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600))
    if state.get('mtproto_layout') == 'persistent-v1':
        _, session_root = layout_check(layout, state, release)
        roots['telegram_persistent'] = session_root
        sessions = []
    else:
        if (state.get('mtproto_layout') is not None or (layout.state/'telegram-mtproto').exists()
                or (layout.state/'telegram-mtproto').is_symlink()
                or (layout.state/'upgrade/mtproto-relocation.json').exists() or (layout.state/'upgrade/mtproto-relocation.intent.json').exists()):
            raise Refusal('Unknown persistent session authority; no silent legacy fallback.')
        if any(p != release/'apps/server/.telegram_mtproto_session' for p in (layout.root/'releases').glob('*/apps/server/.telegram_mtproto_session')):
            raise Refusal('Multiple possible legacy session roots; no silent selection.')
        sessions = sorted((release/'apps/server').glob('.telegram_mtproto_session*'))
    if (layout.state/'upgrade').exists():
        roots['upgrade_evidence'] = layout.state/'upgrade'

    allowed_sessions = {'.telegram_mtproto_session'}
    for i, path in enumerate(sessions):
        if path.name not in allowed_sessions:
            raise Refusal('Unknown Telegram session file; verify installed session layout offline.')
        roots['telegram_'+str(i)] = path
    # Every root is captured once. Destination/staging must never be a source.
    for label, root in roots.items():
        if root == layout.backups or root in layout.backups.parents or layout.backups in root.parents:
            raise Refusal('Backup source/destination overlap.')
    inventory(roots)  # Fails on unreadable/unsafe source before any service stop.
    return roots, mappings


def database_helper():
    # Both code-owned readers come from this verified executor, not old source.
    catalog=read_file(Path(__file__).with_name('upgrade_catalog.py')).decode('utf-8')
    helper=read_file(Path(__file__).with_name('backup_database.py')).decode('utf-8')
    return catalog+'\n'+helper.replace('from __future__ import annotations\n','',1)


class Backup:
    def __init__(self, layout=LAYOUT, probe=None, *, filesystem_attestation=None):
        self.layout, self.probe = layout, probe or Probe()
        self.filesystem_attestation = filesystem_attestation
        self.filesystem_proof = None
        self.automatic_filesystem = False
        self.acknowledge_device_change = False
        self.stage = None
        self.sequence = 0

    def validate(self, *, readonly_restore=False):
        info=platform.freedesktop_os_release()
        if info.get('ID')!='ubuntu' or info.get('VERSION_ID')!='24.04' or platform.machine()!='x86_64':
            raise Refusal('Backup supports Ubuntu 24.04 x86_64 only.')
        from .upgrade import operation_check
        state = load_state(self.layout)
        active = getattr(self, 'operation_id', None)
        if readonly_restore and state.get('restore_intent'):
            active = state['restore_intent']['id']
        operation_check(self.layout, active=active)
        if state['phase'] != 'installed':
            raise Refusal('Backup requires a completed supported installation.')
        release = doctor.release_check(self.layout, state)
        if self.filesystem_attestation is not None and state.get('directory_filesystem_identity') is None:
            from .filesystem_identity import authorize
            self.filesystem_proof = authorize(self.filesystem_attestation, self.layout, state, self.probe)
        if self.automatic_filesystem and state.get('directory_filesystem_identity') is None:
            from .filesystem_identity import collect_legacy
            self.filesystem_proof = collect_legacy(self.layout,state,self.probe,acknowledge_device_change=self.acknowledge_device_change)
        installer = Installer(self.layout, self.probe, filesystem_proof=self.filesystem_proof)
        installer.state = state
        installer.verify_artifacts()
        from .common import environment
        values=postgres_values(self.layout,state['instance'],state['postgres_port'])[1]
        actual=read_environment(self.layout,values)
        if actual != environment(self.layout,values):
            raise Refusal('Custom backend environment requires separately reviewed inventory/config recovery; no silent omission.')
        vault_key(self.layout)
        doctor.services(self.layout, state, self.probe, require_running=False)
        doctor.postgres_check(self.layout, state, self.probe)
        if state.get('schema')==3:
            if not isinstance(state.get('database_structural_catalog'),dict):
                raise Refusal('Schema3 installation lacks its verified initial database structural contract.')
            database=self.database(state,release,idle=False)
            if database.get('structural_catalog')!=state['database_structural_catalog']:
                raise Refusal('Database structural schema differs from the installed contract.')
            if state.get('database_environment') is not None and database.get('environment')!=state['database_environment']:
                raise Refusal('Installed PostgreSQL environment changed outside the supported lifecycle.')
        secure(self.layout.backups, directory=True, mode=0o700)
        if any(p.name.endswith('.partial') and p != self.stage for p in self.layout.backups.iterdir()):
            raise Refusal('A previous private partial backup needs manual inspection; no automatic cleanup/retry.')
        return state, release

    def database(self, state, release, *, idle):
        pg, values = postgres_values(self.layout, state['instance'], state['postgres_port'])
        output = self.probe.run([release/'.venv/bin/python','-I','-B','-c',database_helper()],
            env=dict(pg.client_values(values), POSTGRES_DB=values['POSTGRES_DB'],POSTGRES_USER=values['POSTGRES_USER'],
                     CRAFTCORE_BACKUP_KEY_FILE=str(self.layout.config/'credential_master_key'),CRAFTCORE_BACKUP_IDLE=str(int(idle))),timeout=3600)
        result = parse_json(output)
        if 'refused' in result:
            details={
                'gate:runs':'Nonterminal or incomplete Chat Runs exist; finish them explicitly.',
                'gate:peo':'Unfinished PEO decisions/continuations exist; backup never executes or changes them.',
                'gate:notifications':'Pending/initiating or unknown notification state; wait for explicit normal settlement.',
                'gate:connections':'Other database clients remain; close writers before backup.',
                'gate:prepared_transactions':'Prepared database transactions remain; inspect them without automatic resolution.',
                'gate:subscriptions':'Replication subscriptions are outside supported backup consistency.',
                'gate:provider_attempts':'Provider invocation completion is unknown; inspect it without changing lifecycle history.',
                'gate:peo_unknown':'A timed-out or interrupted PEO has unknown completion; supported recovery proof is required.',
                'gate:build_jobs':'Active/incomplete Build jobs or unverified cleanup remain; finish them explicitly.',
                'gate:terminal_cleanup':'Terminal process cleanup is unverified; inspect surviving processes.',
                'Operator-Native Console uses host /root provider state outside supported recovery ownership':'Operator-Native Console uses /root provider state; this recovery scenario is unsupported.'}
            raise Refusal(details.get(result['refused'],'Offline schema/ownership/Vault verification failed; inspect supported metadata and the original key privately.'))
        if result['vault']['key_sha256'] != __import__('hashlib').sha256(vault_key(self.layout)).hexdigest():
            raise Refusal('Vault recovery evidence does not match the key.')
        return result

    def storage_isolation(self, roots):
        """Capture eligibility never depends on a PG writer being open now."""
        pg, values = postgres_values(self.layout,self.state['instance'],self.state['postgres_port'])
        class ReadDocker(pg.Docker):
            def run(inner,args):
                return self.probe.run(['docker','--context','default',*args])
        reader=ReadDocker()
        try:
            snapshot=reader.snapshot()
            if pg.check_resources(values,snapshot,None,port_probe=lambda _:None) != 'healthy':
                raise Refusal('Owned PostgreSQL readiness is unverified before capture.')
            volumes=[volume for volume in snapshot['volume'] if volume['Name']==values['CRAFTCORE_PG_VOLUME']]
            if len(volumes)!=1:
                raise Refusal('Owned PostgreSQL volume identity is unavailable before capture.')
            target=pg.storage_path(volumes[0].get('Mountpoint'))
            table=pg.mount_table(pg.mountinfo_text())
            protected=pg.storage_extents(target,table)
            for path in roots.values():
                if any(d==other and pg.path_overlap(a,b) for d,a in pg.storage_extents(path,table) for other,b in protected):
                    raise Refusal('Backup capture root aliases active PostgreSQL storage; no PGDATA copy authorized.')
            if isinstance(snapshot,pg.Snapshot):
                pg.daemon_view([target,*roots.values()],table,reader)
            paths=[target,*roots.values()]
            return dict(mappings=pg.storage_proof(paths,table),
                        identities=[(str(path),pg.storage_inode(path)) for path in paths])
        except pg.Refusal as error:
            raise Refusal(pg.safe_reason(error)) from None

    def database_bytes(self, release):
        pg, values = postgres_values(self.layout, self.state['instance'], self.state['postgres_port'])
        script = ("import os,psycopg; c=psycopg.connect(os.environ['DATABASE_URL'],connect_timeout=5,"
                  "options='-c default_transaction_read_only=on -c statement_timeout=5000'); "
                  "print(c.execute('SELECT pg_database_size(current_database())').fetchone()[0]); c.close()")
        raw = self.probe.run([release/'.venv/bin/python', '-I', '-B', '-c', script], env=pg.client_values(values))
        if not raw.isdecimal() or len(raw) > 20:
            raise Refusal('Database capacity measurement unavailable.')
        return int(raw)

    def capacity_bytes(self, roots, release):
        files = sum(record['size'] for record in inventory(roots).values())
        # Dump + retained dump validation + uncompressed archive + metadata/temp.
        # Admission is measured, not a reservation: later ENOSPC retains partials.
        return files * 2 + self.database_bytes(release) * 4 + 1024**3

    def capacity(self, roots, release):
        amount = self.capacity_bytes(roots, release)
        if shutil.disk_usage(self.layout.backups).free < amount:
            raise Refusal('Insufficient measured Backup capacity; no application services stopped.')
        return amount

    def states(self):
        result = {}
        for name in APPS:
            raw = self.probe.run(['systemctl','show',name,'--property=ActiveState','--property=SubState','--property=MainPID','--property=ControlGroup','--property=Job'])
            values = {}
            for line in raw.splitlines():
                key, value = line.split('=',1)
                if key in values:
                    raise Refusal('Ambiguous service state.')
                values[key] = value
            if set(values) != {'ActiveState','SubState','MainPID','ControlGroup','Job'} or values['Job'] not in ('','0'):
                raise Refusal('Service state/job is unknown; wait for lifecycle operations to finish.')
            if values['ActiveState'] not in ('active','inactive') or not values['MainPID'].isdigit():
                raise Refusal('Service is not stably active/inactive; no automatic recovery.')
            if values['SubState'] != ('running' if values['ActiveState']=='active' else 'dead'):
                raise Refusal('Service is transitioning or has an unsupported substate.')
            if values['ActiveState'] == 'inactive' and values['MainPID'] != '0':
                raise Refusal('Inactive service has a surviving main process.')
            result[name] = values
        return result

    def processes(self, roots, states, release):
        # No user process is killed to obtain quiescence. Reject extra backend/
        # MCP children before stop; independent scopes are read directly because
        # querying those sessions through their API would reconcile them.
        scopes = self.probe.run(['systemctl','list-units','--type=scope','--all','--plain','--no-legend','--no-pager','craftcore-indep-*.scope'])
        if scopes.strip():
            raise Refusal('Unsupported operator console scopes exist; close those sessions before Backup.')
        jobs = self.probe.run(['systemctl','list-jobs','--no-legend','--no-pager'])
        if any('craftcore-' in line for line in jobs.splitlines()):
            raise Refusal('A CraftCore manager job is pending; do not interrupt it for backup.')
        ignored = {os.getpid()}
        for name, state in states.items():
            group = state['ControlGroup']
            if group:
                if not group.startswith('/system.slice/craftcore-') or '..' in group.split('/'):
                    raise Refusal('Unknown service cgroup.')
                base = Path('/sys/fs/cgroup'+group)
                pids = set()
                if base.exists():
                    for path in base.rglob('cgroup.procs'):
                        pids.update(int(x) for x in path.read_text().split())
                if state['ActiveState'] == 'inactive' and pids:
                    raise Refusal('Stopped service cgroup still has live processes.')
                if state['ActiveState'] == 'active' and int(state['MainPID']) not in pids:
                    raise Refusal('Main process is absent from service cgroup.')
                if name != 'craftcore-web.service' and pids - {int(state['MainPID'])}:
                    raise Refusal('Application child process/session is active; finish it without backup killing it.')
                ignored.update(pids)
            elif state['ActiveState'] == 'active':
                raise Refusal('Active service cgroup is unavailable.')
        watched = [*roots.values(), release]
        # Host /proc visibility is required. No guarantee against a concurrent
        # hostile root or future cron/editor write: operator maintenance is required.
        for proc in Path('/proc').iterdir():
            if not proc.name.isdigit() or int(proc.name) in ignored:
                continue
            try:
                if not (proc/'maps').read_bytes():  # kernel thread or zombie
                    continue
                # An inherited installation marker/cwd/executable is not a write
                # capability. Only descriptors and shared mappings can write here.
                for fd in (proc/'fd').iterdir():
                    try:
                        target = fd.readlink()
                        if not target.is_absolute():
                            continue  # pipe/socket/anon_inode; DB/tool gates are separate.
                        info = proc/'fdinfo'/fd.name
                        flags = descriptor_flags(info.read_text())
                        st = fd.stat()
                        target_after = fd.readlink()
                        after = fd.stat()
                        flags_after = descriptor_flags(info.read_text())
                        if (target_after != target or flags_after != flags or
                                (st.st_dev,st.st_ino,st.st_mode) != (after.st_dev,after.st_ino,after.st_mode)):
                            if any(candidate.is_absolute() and self.relevant_access(proc,candidate,watched,fd)
                                   for candidate in (target,target_after)):
                                raise Refusal('Relevant descriptor changed during access classification; no consistency claim.')
                            continue
                        if flags is not None and not flags:
                            continue
                        if not self.relevant_access(proc, target, watched, fd):
                            continue
                        if flags is None:
                            raise Refusal('Relevant descriptor access flags are unknown; close the process explicitly.')
                        raise Refusal('External writable descriptor touches backup state; close its writer explicitly.')
                    except FileNotFoundError:
                        continue  # A closed FD must not hide the process's other FDs.
                for line in (proc/'maps').read_text().splitlines():
                    fields = line.split(None, 5)
                    if len(fields) == 6 and len(fields[1]) == 4 and fields[1][1] == 'w' and fields[1].endswith('s') and fields[5].startswith('/'):
                        try:
                            if self.relevant_access(proc, Path(fields[5]), watched, proc/'map_files'/fields[0]):
                                raise Refusal('External shared writable memory mapping touches backup state.')
                        except FileNotFoundError:
                            continue
            except FileNotFoundError:
                # Process/fd vanished during read. Final scan repeats after stop.
                continue
            except PermissionError:
                raise Refusal('Full host process visibility unavailable; quiescence cannot be established.') from None
        # PGDATA isolation is checked independently by A7. Containers with only
        # unrelated mounts/elevated authority do not veto maintenance.
        from .common import postgres_module
        pg = postgres_module()
        class ReadDocker(pg.Docker):
            def run(inner, args):
                return self.probe.run(['docker', '--context', 'default', *args])
        try:
            reader=ReadDocker()
            snapshot = reader.snapshot()
            mounts = [m for c in snapshot['container'] for m in c['Mounts'] if m.get('RW') is not False and m.get('Type') != 'tmpfs']
            if mounts:
                table = pg.mount_table(pg.mountinfo_text())
                protected = [extent for path in watched for extent in pg.storage_extents(path, table)]
                for mount in mounts:
                    path, proof = pg.observed_source(mount.get('Source'))
                    if (any(pg.path_overlap(path, root) for root in watched) or
                            any(d == other and pg.path_overlap(a, b) for d, a in pg.storage_extents(path, table, namespace_objects=True) for other, b in protected)):
                        raise Refusal('Container has mutable access to protected backup state; stop its work explicitly.')
                    if pg.observed_source(mount.get('Source')) != (path, proof):
                        raise Refusal('Container mount source changed during writer inspection.')
                if isinstance(snapshot,pg.Snapshot):
                    pg.daemon_view([*watched,*[Path(mount['Source']) for mount in mounts]],table,reader,protected_count=len(watched))
                if pg.storage_proof(watched, table) != pg.storage_proof(watched, pg.mount_table(pg.mountinfo_text())):
                    raise Refusal('Protected mount mappings changed during writer inspection.')
        except pg.Refusal as error:
            raise Refusal(pg.safe_reason(error)) from None

    def relevant_access(self, proc, target, watched, reference):
        from .common import postgres_module
        pg = postgres_module()
        target = Path(str(target).removesuffix(' (deleted)'))
        direct = any(target == root or root in target.parents for root in watched)
        # A closed FD/unmapped region has no surviving mutable capability;
        # callers continue with the process's remaining descriptors/mappings.
        observed = reference.stat()
        try:
            if stat.S_ISBLK(observed.st_mode):
                raise Refusal('External writable block-device access cannot establish protected storage consistency.')
            if not (stat.S_ISREG(observed.st_mode) or stat.S_ISDIR(observed.st_mode)):
                return False
            # A deleted/renamed inode is still relevant when it is a captured leaf.
            for root in watched:
                st = root.stat()
                if (observed.st_dev, observed.st_ino) == (st.st_dev, st.st_ino):
                    return True
            host = pg.mount_table(pg.mountinfo_text())
            process = pg.mount_table((proc/'mountinfo').read_text())
            source = pg.storage_extents(target, process, backing_table=host, namespace_objects=True)
            protected = [e for root in watched for e in pg.storage_extents(root, host)]
            return any(d == other and pg.path_overlap(a, b) for d, a in source for other, b in protected)
        except (pg.Refusal, OSError):
            if direct:
                raise Refusal('Relevant process access cannot be classified safely; no consistency claim.') from None
            # Without namespace/inode proof a potentially mutable file access
            # cannot be declared unrelated merely from its printed pathname.
            raise Refusal('Process namespace evidence unavailable for mutable-access classification.') from None

    def run(self, argv, *, output=None, input_file=None, timeout=3600, env=None):
        """Reuse Install's group cleanup; guard lives only in private backup staging.

        A partial directory blocks a later backup even after CLI death; no resume.
        No install-state mutation and no raw stderr/stdout enters the terminal.
        """
        self.sequence += 1
        guard = self.stage/('command-'+str(self.sequence))
        new_file(guard, b'unsettled\n', 0o600)
        process, handlers = None, {}
        signals = {signal.SIGINT,signal.SIGTERM,signal.SIGHUP}
        def interrupted(signum, frame):
            raise InterruptedError()
        try:
            fd = os.open(output or os.devnull, os.O_WRONLY | (os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW if output else 0), 0o600)
            with os.fdopen(fd,'wb') as stream, os.fdopen(os.open(input_file or os.devnull,os.O_RDONLY | (os.O_NOFOLLOW if input_file else 0)),'rb') as input_stream:
                for sig in signals:
                    handlers[sig]=signal.signal(sig,interrupted)
                process = subprocess.Popen(list(map(str,argv)),stdin=input_stream,stdout=stream,stderr=subprocess.DEVNULL,
                    cwd='/',env=ENV if env is None else dict(ENV, **env),start_new_session=True,close_fds=True)
                if process.wait(timeout=timeout) or group_active(process.pid):
                    raise Refusal('Backup command failed or left live children.')
                stream.flush()
                if output:
                    os.fsync(stream.fileno())
            new_file(guard.with_suffix('.settled'), b'completed\n',0o600)
        except BaseException:
            mask=signal.pthread_sigmask(signal.SIG_BLOCK,signals)
            try:
                stopped = process is not None and stop_group(process)
                if not stopped:
                    raise Refusal('Backup command outcome is unknown. Keep applications stopped; inspect private partial state and manager jobs. No automatic retry.') from None
                raise Refusal('Backup command failed/interrupted; local process group stopped. Docker/systemd jobs may still exist; inspect them. Partial state retained; applications remain stopped.') from None
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK,mask)
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig,handler)

    def _running_checks(self, state, release, roots, previous):
        """Shared Backup/Rollback pre-stop admission checks, without effects."""
        self.database(state,release,idle=False)
        self.processes(roots,previous,release)
        if previous['craftcore-backend.service']['ActiveState']=='active':
            doctor.runtime_configuration(self.layout,state,self.probe)
            sessions=parse_json(health(url(state, 'backend', '/api/terminal/sessions')))
            if set(sessions)!= {'sessions'} or any(s.get('status') not in ('terminated',) for s in sessions['sessions']):
                raise Refusal('Terminal Runtime sessions are active or unknown; close them explicitly before backup.')

    def backup(self, *, plan=False, maintenance=False, sensitive=False, writers=False):
        from .admission import require_settled
        require_settled(self.layout)
        if os.geteuid()!=0:
            raise Refusal('Backup requires root privileges.')
        if not plan and not (maintenance and sensitive and writers):
            raise Refusal('Review --plan; explicitly acknowledge --stop-services --acknowledge-sensitive --writers-stopped. The archive is unencrypted and contains Vault recovery material.')
        # Check identity before locking and repeat all mutable checks under the
        # same host-global Install interlock. Planning has no persistent writes.
        self.validate()
        with lifecycle_lock():
            return self._backup_locked(plan=plan)

    def _backup_locked(self, *, plan=False, leave_stopped=False):
        """Trusted lifecycle caller only; caller holds craftcore-install.v1.

        Never exposed through CLI. Same gates/dump/publication as public Backup;
        the Upgrade caller exclusively owns restart responsibility on handoff.
        """
        self.state, release = self.validate()
        roots, mappings = storage_plan(self.layout,release)
        storage_proof = self.storage_isolation(roots)
        self.capacity(roots, release)
        previous=self.states()
        self._running_checks(self.state, release, roots, previous)
        print('Backup plan: verified installation; '+str(len(roots))+' roots; '+str(len(mappings))+' Workspace mappings. Keep inventory metadata private.',flush=True)
        for label,path in roots.items():
            print(encoded(dict(root=label,path=str(path))).decode().strip(),flush=True)
        for mapping in mappings:
            print(encoded(mapping).decode().strip(),flush=True)
        print('Database: complete owned PostgreSQL 16 logical dump; no PGDATA copy.',flush=True)
        if plan:
            print('Read-only planning only. A new complete preflight is required at execution.')
            return 0
        backup_id=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex
        self.stage=self.layout.backups/(backup_id+'.partial')
        self.stage.mkdir(mode=0o700)
        self.stage.chmod(0o700)
        sync_directory(self.layout.backups)
        new_file(self.stage/'previous-services.json',encoded(previous),0o600)
        if self.state.get('admission') and not leave_stopped:
            from .admission import intent
            self.operation_id = backup_id
            intent(self.layout, 'backup', backup_id, [n for n in APPS if previous[n]['ActiveState']=='active'])
        # Repeat relevant inputs immediately before interruption; no reservation.
        self.capacity(roots, release)
        # Never restart in a failure finally: asynchronous effects may remain.
        for name in APPS:
            doctor.services(self.layout,self.state,self.probe,require_running=False)
            if previous[name]['ActiveState']=='active':
                self.run(['systemctl','stop',name],timeout=90)
        stopped=self.states()
        if any(s['ActiveState']!='inactive' for s in stopped.values()):
            raise Refusal('Application shutdown is incomplete; inspect service jobs and cgroups. PostgreSQL was not stopped.')
        self.processes(roots,stopped,release)
        if self.state.get('schema') == 3 or getattr(self,'session_contract_v2',False):
            from .mtproto import layout_check, schema_fingerprint
            _, session_root = layout_check(self.layout, self.state, release)
            if session_root.exists():
                schema_fingerprint(session_root, supported=True)
        before=self.database(self.state,release,idle=True)
        # Re-enumerate after shutdown, including session sidecars and registry.
        after_roots,after_mappings=storage_plan(self.layout,release)
        if roots!=after_roots or mappings!=after_mappings:
            raise Refusal('Persistent roots/Workspace mappings changed during shutdown; inspect privately before another attempt.')
        if self.storage_isolation(after_roots) != storage_proof:
            raise Refusal('Protected capture/PG storage identities changed during shutdown; no snapshot claimed.')
        pg,values=postgres_values(self.layout,self.state['instance'],self.state['postgres_port'])
        container=values['CRAFTCORE_PG_PROJECT']+'-postgres-1'
        command=['docker','--context','default','exec',container]
        dump=self.stage/'database.dump'
        self.run([*command,'pg_dump','-w','-U',values['POSTGRES_USER'],'-d',values['POSTGRES_DB'],'-Fc'],output=dump)
        self.run([*command[:4], '-i', *command[4:], 'pg_restore','--list'], input_file=dump, output=self.stage/'database.toc')
        self.run([*command[:4], '-i', *command[4:], 'pg_restore','--file=/dev/null'],input_file=dump)
        toc=read_file(self.stage/'database.toc').decode('utf-8')
        dump_versions={}
        for label,pattern in (('database',r'Dumped from database version: (16\.[0-9]+[^\n]*)'),('pg_dump',r'Dumped by pg_dump version: (16\.[0-9]+[^\n]*)')):
            matches=re.findall(pattern,toc)
            if len(matches)!=1:
                raise Refusal('Native dump version evidence is missing or unsupported; no archive published.')
            dump_versions[label]=matches[0]
        after=self.database(self.state,release,idle=True)
        if before != after:
            raise Refusal('Database inventory changed during dump; partial state retained.')
        self.processes(roots,self.states(),release)
        roots['database']=dump
        roots['database_toc']=self.stage/'database.toc'
        manifest=dict(backup_id=backup_id,created_utc=datetime.now(timezone.utc).isoformat(),
            edition='community',release=self.state['release'],source_files=self.state['files'],
            source_inventory_sha256=self.state['inputs_sha256'],source_archive_sha256=self.state['archive_sha256'],
            instance=self.state['instance'],schema_level=self.state['schema_level'],toolchains=self.state['toolchains'],
            roots={k:str(v) for k,v in roots.items()},workspaces=mappings,postgres=before,dump_versions=dump_versions,
            exclusions=['PostgreSQL PGDATA','reinstallable releases/venvs/build outputs/images',
                        '/run and ephemeral state','mcp/oauth-state.json (old grants must never be adopted)'],
            evidence=dict(application_services_stopped=True,postgresql_kept_running=True,
                operator_external_writers_stopped=True,host_process_scan=True,
                dump_native_full_read=True,stable_database_inventory=True,all_vault_records_decrypted=True),
            previous_services={k:v['ActiveState'] for k,v in previous.items()})
        partial=self.stage/'archive.tar'
        if self.state.get('mtproto_layout') == 'persistent-v1':
            manifest['session_layout'] = 'persistent-v1'
        write_archive(partial,roots,manifest)
        if self.database(self.state,release,idle=True)!=before:
            raise Refusal('Database drift during file capture; no complete archive published.')
        self.processes({k:v for k,v in roots.items() if k not in ('database','database_toc')},self.states(),release)
        if self.validate()[0]!=self.state:
            raise Refusal('Installation state changed during capture; no archive published.')
        target=self.layout.backups/(backup_id+'.tar')
        sha=checksum(partial)
        publish(partial,target)
        new_file(self.stage/'complete.json',encoded(dict(archive=target.name,sha256=sha)),0o600)
        print('Complete local backup: '+str(target)+' SHA256 '+sha)
        # A restart is allowed only after a second independent read-only
        # safety gate. No finally restart on failure/interrupt. Last check
        # precedes backend start; no application admission lock is invented.
        if self.validate()[0]!=self.state:
            raise Refusal('Archive complete; installation identity changed. Restart prohibited.')
        if self.database(self.state,release,idle=True)!=before:
            raise Refusal('Archive is complete; restart safety changed. Leave applications stopped.')
        self.processes({k:v for k,v in roots.items() if k not in ('database','database_toc')},self.states(),release)
        if leave_stopped:
            evidence=self.stage.with_suffix('.evidence')
            self.stage.rename(evidence)
            sync_directory(self.layout.backups)
            self.stage=evidence
            result=dict(backup_id=backup_id,path=str(target),sha256=sha,verified=True,
                        release=self.state['release'],inputs_sha256=self.state['inputs_sha256'],
                        previous_services=previous,evidence=str(evidence),database=before)
            new_file(evidence/'upgrade-handoff.json',encoded(result),0o600)
            return result
        if self.state.get('admission'):
            from .admission import intent
            intent(self.layout, 'backup', backup_id, [n for n in APPS if previous[n]['ActiveState']=='active'], startup=True)
        for name in reversed(APPS):
            if previous[name]['ActiveState']=='active':
                doctor.services(self.layout,self.state,self.probe,require_running=False)
                self.run(['systemctl','start',name],timeout=90)
                if self.states()[name]['ActiveState']!='active':
                    raise Refusal('Archive complete, service restart unverified; inspect service state manually.')
        evidence=self.stage.with_suffix('.evidence')
        self.stage.rename(evidence)
        sync_directory(self.layout.backups)
        self.stage=evidence
        if self.state.get('admission'):
            from .admission import settle
            settle(self.layout)
        print('Only previously active application services restarted after independent safety checks.')
        return 0
