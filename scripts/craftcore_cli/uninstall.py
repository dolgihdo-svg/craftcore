"""NUL U1 orchestrator. Ordinary uninstall only; never Backup/Restore/Purge."""
from __future__ import annotations
import copy
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
from .common import ENV, LAYOUT, Refusal, digest, encoded, parse_json, read_file
from .install import lifecycle_lock, group_active, stop_group
from . import nul_files as fs, nul_journal as journal, nul_inventory as inventory
from . import nul_services as services, nul_maintenance as maintenance


class UnknownOutcome(Refusal):
    pass


def emit(value, output='text'):
    if output == 'json':
        print(encoded(value).decode(), end='')
    else:
        print('CraftCore NUL: ' + value.get('status', 'blocked'))
        if value.get('plan_id'):
            print('plan_id: ' + value['plan_id'])
        if value.get('operation') == 'purge':
            print('Purge categories: ' + ','.join(value.get('scope', {}).get('categories', value.get('categories', []))))
            if 'removed' in value:
                print('Verified resources removed: ' + str(len(value['removed'])))
                print('Completion covers the approved scope; retained data is listed below.')
            if value.get('status') == 'planned':
                print('Required confirmation: PURGE ' + value['plan_id'])
                print('Separate consent: ACKNOWLEDGE DATA LOSS; affected writers must remain stopped.')
                for postcondition in value.get('expected_postconditions', []):
                    print('Required postcondition: ' + postcondition)
            for observation in value.get('observations', []):
                print('Observation: ' + observation)
            for key in ('removed', 'exclusions', 'blocked_actions', 'incomplete_actions'):
                for item in value.get(key, []):
                    print(key + ': ' + item['type'] + ': ' + item['identity'] +
                          (': ' + item['reason_code'] if 'reason_code' in item else ''))
        if value.get('operation_id'):
            print('operation_id: ' + value['operation_id'])
        for key in ('remove', 'preserve', 'shared', 'unknown', 'residuals', 'containing_directories', 'preexisting_absent'):
            for item in value.get(key, []):
                print(key + ': ' + item['type'] + ': ' + item['identity'] + (': ' + item['reason_code'] if 'reason_code' in item else ''))
                for name, record in sorted(item.get('inventory', {}).items()):
                    print('  ' + (name or '.') + ': ' + encoded(record).decode().strip())
        for number, step in enumerate(value.get('scope', {}).get('steps', [])):
            print('step ' + str(number) + ': ' + step['kind'] + ': ' + step.get('path', step.get('unit', '')))
        policy = value.get('prerequisites', {}).get('nginx_policy')
        if policy:
            print('Legacy nginx policy: ' + policy + '; packaged nginx stays stopped/disabled; default site is never activated.')
        for reason in value.get('blockers', []):
            print('BLOCKED: ' + reason)
        if value.get('official_cli'):
            print('official_cli: /usr/bin/python3 -I -B ' + value['official_cli'])


def approve(plan, supplied, yes, writers, *, input_fn=input):
    if supplied is not None and supplied != plan['plan_id']:
        raise Refusal('Approval plan mismatch/stale inventory; no effects performed.')
    action = 'ADOPT' if plan['operation'] == 'adopt' else 'UNINSTALL'
    policy = plan.get('prerequisites', {}).get('nginx_policy') if action == 'UNINSTALL' else None
    if supplied and yes:
        if action == 'UNINSTALL' and not writers:
            raise Refusal('Uninstall requires explicit --writers-stopped for affected boundaries.')
        return dict(mechanism='explicit-cli-plan', writers_stopped=bool(writers), nginx_policy=policy)
    if yes:
        raise Refusal('--yes without an exact --plan does not authorize execution.')
    if not (os.isatty(0) and os.isatty(1)):
        raise Refusal('Noninteractive execution requires exact --plan and --yes; uninstall also requires --writers-stopped.')
    try:
        if input_fn('Type ' + action + ' ' + plan['plan_id'] + ': ') != action + ' ' + plan['plan_id']:
            return None
        if policy and input_fn('Packaged nginx will remain stopped/disabled; type LEAVE NGINX STOPPED DISABLED: ') != 'LEAVE NGINX STOPPED DISABLED':
            return None
        if action == 'UNINSTALL' and not writers:
            if input_fn('Affected external/UID1000 writers are stopped; type WRITERS STOPPED: ') != 'WRITERS STOPPED':
                return None
        return dict(mechanism='interactive-exact-plan', writers_stopped=action == 'UNINSTALL', nginx_policy=policy)
    except (EOFError, KeyboardInterrupt):
        return None


class Executor:
    """Private approved plan only. Host adapters are injectable in disposable tests."""
    def __init__(self, record, collector=None):
        self.record = record
        self.layout = record.layout
        self.plan = record.plan
        self.base = record.baseline()
        self.collector = collector or inventory.Inventory(self.layout)
        self.collector.values = None
        self.done = {e['payload']['step'] for e in record.events if e['event'] == 'result'}
        self.steps = self.base['steps']
        if (self.plan.get('format') != inventory.FORMAT or self.plan.get('policy') != inventory.POLICY
                or self.base.get('policy') != inventory.POLICY
                or self.steps != self.plan['scope']['steps'] or self.plan['operation'] != 'uninstall'):
            raise Refusal('Journal executable scope differs from approved ordinary uninstall plan.')

    def pg(self, done):
        from postgres import uninstall as a7
        observed = self.collector.infrastructure(self.base['source_state'])
        completed = {self.steps[i]['kind'].removeprefix('remove-') for i in done if self.steps[i]['kind'] in {'remove-container', 'remove-network'}}
        a7.validate_progress(self.base['postgres'], observed, completed)
        return observed

    def expected_files(self, done):
        removed = {self.steps[i]['path'] for i in done if self.steps[i]['kind'] == 'unlink'}
        result = copy.deepcopy(self.base['files'])
        for path in removed:
            result.pop(path, None)
        for path, record in result.items():
            if record['type'] == 'directory':
                record['nlink'] -= sum(1 for raw in removed if str(Path(raw).parent) == path and self.base['files'][raw]['type'] == 'directory')
        return result, removed

    def directory_effects(self, done):
        result = {}
        for event in self.record.events:
            if event['event'] == 'result' and event['payload']['step'] in done:
                result.update(event['payload'].get('directories', {}))
        return result

    def directory_expected(self, path, record, done):
        expected = dict(record)
        _, removed = self.expected_files(done)
        expected['nlink'] -= sum(str(Path(raw).parent) == path and self.base['files'][raw]['type'] == 'directory' for raw in removed)
        ledger = self.directory_effects(done).get(path)
        if ledger:
            # Only timestamps are taken from a proven own parent effect. All
            # other attributes still derive from the original preservation proof.
            for key in ('mtime_ns', 'ctime_ns'):
                expected[key] = ledger[key]
        candidate = {i for i in done - self.done if i < len(self.steps) and self.steps[i]['kind'] == 'unlink'
                     and str(Path(self.steps[i]['path']).parent) == path}
        return expected, bool(candidate)

    def compare_record(self, path, original, actual, done, *, live_bytes=False):
        expected, own_change = self.directory_expected(path, original, done) if original['type'] == 'directory' else (original, False)
        ignored = {'mtime_ns', 'ctime_ns'} if own_change else set()
        if live_bytes:
            ignored |= fs.LIVE_BYTES
        if own_change and (actual['mtime_ns'] != actual['ctime_ns']
                or actual['ctime_ns'] < original['ctime_ns'] or actual['ctime_ns'] > time.time_ns()):
            raise Refusal('Parent timestamps cannot be attributed to the pending exact directory effect.')
        if {k: v for k, v in actual.items() if k not in ignored} != {k: v for k, v in expected.items() if k not in ignored}:
            raise Refusal('Approved application/residual identity, content, metadata or boundary changed.')

    def directory_result(self, step):
        action = self.steps[step]
        if action['kind'] != 'unlink':
            return {}
        parent = str(Path(action['path']).parent)
        known = self.base['plan_proofs'].get('application_boundaries', {})
        if parent in known and not fs.safely_absent(parent):
            return {parent: fs.observe(parent, tree=False)['']}
        return {}

    def file_scope(self, done):
        if fs.mount_identity(self.layout.root) != self.base['plan_proofs'].get('application_mounts'):
            raise Refusal('Approved mount relationships changed; no crossing a new boundary.')
        expected, removed = self.expected_files(done)
        for path, record in self.base['plan_proofs'].get('anchors', {}).items():
            if path in removed:
                continue
            actual = {k: v for k, v in fs.identity(Path(path).lstat()).items() if k != 'nlink'}
            if actual != record:
                raise Refusal('Original path anchor replaced; no removal through a substituted parent.')
        for path, record in expected.items():
            if fs.inspect(path) != record:
                raise Refusal('Approved remaining filesystem identity changed; original scope cannot be reduced or replaced.')
        for item in self.plan['preexisting_absent']:
            if not fs.safely_absent(item['identity']):
                raise Refusal('An entry appeared at an approved preexisting-absent path.')
        preservation_path = self.record.path / 'preservation.json'
        stopped = journal.read_component(preservation_path).get('residuals', {}) if preservation_path.exists() else None
        for root, original in self.base.get('release_trees', {}).items():
            if root in removed:
                if not fs.safely_absent(root):
                    raise Refusal('A new object replaced the removed application root.')
                continue
            actual = fs.observe(root, content=False)
            persistent = [Path(p) for p in self.base['preservation_roots'] if Path(root) == Path(p) or Path(root) in Path(p).parents]
            def included(name):
                path = Path(root) / name
                return str(path) not in removed and not any(path == p or p in path.parents for p in persistent)
            expected_names = {n for n in original if included(n)}
            actual_names = {n for n in actual if included(n)}
            # Removed names are separately required absent; never hide a replacement.
            if any(not fs.safely_absent(p) for p in removed if Path(root) == Path(p) or Path(root) in Path(p).parents):
                raise Refusal('Removed application object was replaced.')
            if actual_names != expected_names:
                raise Refusal('Application/residual membership drift; original scope remains authoritative.')
            for name in expected_names:
                raw = str(Path(root) / name)
                residual = raw in self.base['residual_records'] and original[name]['type']=='file'
                proof = self.base.get('residual_membership', {}).get(raw)
                observed = fs.observe(raw, tree=False)[''] if residual and stopped is not None else actual[name]
                if residual and proof and stopped is not None and all(observed.get(k)==v for k,v in proof.items()) and observed['uid']==0 and observed['gid']==0:
                    try:
                        fs.trusted_parents(Path(raw)); fs.no_mount(raw); fs.inspect(raw)
                    except (Refusal, OSError):
                        pass
                    else:
                        raise Refusal('Approved residual became a verified candidate; fresh preview/approval is required.')
                baseline = stopped[raw] if residual and stopped is not None else original[name]
                self.compare_record(raw, baseline, observed, done, live_bytes=residual and stopped is None)

    def residual_snapshot(self):
        return {kind: {p: fs.observe(p, tree=False)[''] for p in self.base.get(key, {})}
                for kind, key in (('residuals', 'residual_records'), ('containing_directories', 'containing_records'))}

    def preservation(self, *, capture=False, done=None):
        done = self.done if done is None else done
        path = self.record.path / 'preservation.json'
        if not path.exists() and not capture:
            return None  # Live residual bytes are observations until shutdown.
        observed = self.capture_preservation()
        if capture:
            return self.record.component('preservation.json', observed)
        expected = journal.read_component(path)
        if expected.get('format') != 'craftcore-nul-preservation-v2' or expected.get('policy') != inventory.POLICY:
            raise Refusal('Unsupported preservation policy; no implicit migration.')
        if observed['persistent'] != expected['persistent']:
            raise Refusal('Preserved user bytes/permissions/mappings changed after stopped-writer baseline.')
        for kind in ('residuals', 'containing_directories'):
            if set(observed[kind]) != set(expected[kind]):
                raise Refusal('Preserved residual boundary membership changed.')
            for raw, record in expected[kind].items():
                self.compare_record(raw, record, observed[kind][raw], done)
        return digest(encoded(expected))

    def states(self, done):
        expected = self.base['system']['states']
        result = {}
        reloaded = any(self.steps[i]['kind'] == 'daemon-reload' for i in done)
        for name, before in expected.items():
            actual = services.show(self.collector.probe, name)
            if reloaded:
                if (actual['ActiveState'] != 'inactive' or actual['MainPID'] != '0' or actual['ControlPID'] != '0'
                        or actual['UnitFileState'] not in {'disabled', 'static', ''}
                        or actual['Job'] not in {'', '0'}):
                    raise Refusal('Removed service still active/enabled or unsettled.')
                if name == 'nginx.service':
                    if (actual['UnitFileState'] != 'disabled' or actual['FragmentPath'] != '/usr/lib/systemd/system/nginx.service' or actual['DropInPaths']
                            or any('craftcore' in actual[k] for k in ('ExecStart', 'ExecStartPre', 'ExecStop', 'ExecReload', 'RequiredBy', 'WantedBy', 'Requires', 'Wants'))):
                        raise Refusal('Packaged nginx is not safely stopped/disabled after exact drop-in removal.')
                elif actual['LoadState'] != 'not-found' or any(actual[k] for k in ('FragmentPath', 'DropInPaths', 'ExecStart', 'TriggeredBy')):
                    raise Refusal('CraftCore registration or restart path remains.')
            else:
                actual_contract, before_contract = services.contract(actual), services.contract(before)
                for key in services.STATIC:
                    if key == 'WantedBy':
                        if set(actual_contract[key]) - set(before_contract[key]):
                            raise Refusal('New activation consumer appeared.')
                    elif actual_contract[key] != before_contract[key]:
                        raise Refusal('Effective service contract drifted during removal.')
                if actual['ActiveState'] not in {'active', 'inactive', 'failed'} or actual['ControlPID'] != '0' or actual['Job'] not in {'', '0'}:
                    raise Refusal('Unsettled service/process outcome.')
            result[name] = actual
        self.collector.manager_idle(expected)
        self.collector.activation_scope(expected)
        return result

    def revalidate(self, done):
        if self.plan['executor'] != maintenance.identity()['sha256']:
            raise Refusal('Executor changed since approval.')
        self.file_scope(done)
        from .nul_profiles import workspace_mappings
        if workspace_mappings(self.layout) != self.plan['scope']['workspace_mappings']:
            raise Refusal('Workspace mapping changed after approval; stop before touching a new preservation boundary.')
        roots = dict(self.base['plan_proofs'].get('persistent_directories', {}), **self.base['plan_proofs'].get('preservation_roots', {}))
        for raw, original in roots.items():
            # Untouched state mounts/special files are preserved as boundaries;
            # only a removal/relocation scope is prohibited from crossing them.
            current_root = {k: v for k, v in fs.inspect(raw, content=False).items() if k != 'nlink'}
            expected_root = {k: v for k, v in original.items() if k != 'boundary'}
            if current_root != expected_root:
                raise Refusal('Persistent storage root identity/permissions changed after approval.')
        for path, proof in self.base['plan_proofs'].items():
            if path.startswith('/') and fs.inspect(path) != proof:
                raise Refusal('Protected configuration/key material changed; do not rotate or replace it.')
        current = self.pg(done)
        states = self.states(done)
        self.collector.nginx_pid(self.base['legacy'], states)
        # Detect new aliases/activation/foreign unit references throughout removal.
        definitions = {Path(p): bytes.fromhex(raw) for p, raw in self.base['system']['definitions'].items()}
        links, extra = services.registrations(self.layout, list(states), definitions)
        _, removed = self.expected_files(done)
        expected_links = {p: r for p, r in self.base['system']['activations'].items() if p not in removed}
        if links != expected_links or extra != {p: v for p, v in self.base['system']['extra'].items() if p not in removed}:
            raise Refusal('Systemd registration inventory changed outside the approved ledger.')
        apps_stopped = any(self.steps[i]['kind'] == 'preservation-baseline' for i in done)
        self.collector.writers(states, current, stopped=apps_stopped)
        self.preservation(done=done)
        if shutil.disk_usage(self.layout.state).free < 4 * 1024 * 1024:
            raise Refusal('Insufficient journal metadata capacity; stop before next effect.')
        return current, states

    def guard_settled(self, step):
        events = [e['payload'] for e in self.record.events if e['event'] == 'command' and e['payload'].get('step') == step]
        if not events or events[-1].get('state') == 'settled':
            return
        guard = events[-1]
        if guard.get('state') == 'running' and 'pgid' in guard:
            if group_active(guard['pgid']):
                raise UnknownOutcome('Previous command group still has live descendants; no automatic repeat.')
        elif guard.get('state') == 'launching':
            raise UnknownOutcome('Crash in command launch window; command-group identity is unavailable. Independent operator reconciliation is required.')
        self.collector.manager_idle(self.base['system']['states'])

    def run(self, argv, step):
        process, handlers = None, {}
        signals = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
        def interrupted(signum, frame):
            raise InterruptedError('Maintenance interrupted')
        self.record.append('command', dict(step=step, state='launching'))
        try:
            for sig in signals:
                handlers[sig] = signal.signal(sig, interrupted)
            process = subprocess.Popen(list(map(str, argv)), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd='/', env=ENV,
                close_fds=True, start_new_session=True)
            self.record.append('command', dict(step=step, state='running', pgid=process.pid))
            result = process.wait(timeout=60)
            if group_active(process.pid):
                raise UnknownOutcome('Command left live descendants.')
            self.record.append('command', dict(step=step, state='settled', returncode=result))
            if result:
                raise Refusal('Bounded maintenance command failed; verify manager state before resume.')
        except BaseException as error:
            previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, signals)
            try:
                if process is not None and not stop_group(process):
                    raise UnknownOutcome('Command termination is unverified; no restart or blind repeat.') from None
                if process is not None and self.record.events[-1]['payload'].get('state') != 'settled':
                    self.record.append('command', dict(step=step, state='settled', interrupted=True))
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
            if isinstance(error, (Refusal, KeyboardInterrupt, InterruptedError, subprocess.SubprocessError, OSError)):
                raise Refusal('Maintenance command interrupted/failed; services remain as observed. Use verify/resume, never automatic restart.') from None
            raise
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)

    def after(self, step, done):
        kind = self.steps[step]['kind']
        if kind == 'unlink':
            return fs.absent(self.steps[step]['path'])
        if kind == 'preservation-baseline':
            return (self.record.path / 'preservation.json').exists() and self.preservation(done=done) is not None
        if kind == 'terminal-verification':
            return self.verify_terminal(done)
        if kind == 'daemon-reload':
            try:
                self.states(done | {step})
                return True
            except Refusal:
                return False  # repeat only if revalidation proves the exact before-state
        if kind == 'stop-unit':
            name = self.steps[step]['unit']
            state = services.show(self.collector.probe, name)
            return (state['ActiveState'] == 'inactive' and state['MainPID'] == '0' and state['ControlPID'] == '0'
                    and state['Job'] in {'', '0'} and not services.cgroup_pids(name, state))
        from postgres import uninstall as a7
        current = self.collector.infrastructure(self.base['source_state'])
        if kind == 'stop-container':
            if not a7.stopped(current):
                return False
            self.no_database_listener()
            return True
        if kind == 'remove-container':
            return current['container'] is None
        if kind == 'remove-network':
            return current['network'] is None
        raise Refusal('Unsupported approved step kind.')

    def no_database_listener(self):
        port = str(self.base['source_state']['postgres_port'])
        lines = self.collector.probe.run(['ss', '-H', '-ltnp']).splitlines()
        if any(line.split()[3].rsplit(':', 1)[-1] == port for line in lines):
            raise Refusal('Dedicated PostgreSQL listener still exists; runtime removal is unverified.')

    def effect(self, step):
        action = self.steps[step]
        kind = action['kind']
        if kind == 'unlink':
            expected, _ = self.expected_files(self.done)
            fs.remove_exact(action['path'], expected[action['path']])
        elif kind == 'stop-unit':
            self.run(['systemctl', '--job-mode=fail', 'stop', '--', action['unit']], step)
        elif kind == 'preservation-baseline':
            self.record.component('preservation.json', self.capture_preservation())
        elif kind == 'daemon-reload':
            self.run(['systemctl', 'daemon-reload'], step)
        elif kind == 'terminal-verification':
            self.verify_terminal(self.done)
        else:
            from postgres import uninstall as a7
            if kind == 'stop-container' and a7.stopped(self.collector.infrastructure(self.base['source_state'])):
                return  # created/exited with no tasks: observe, never start it to stop it
            self.run(['docker', '--context', 'default', *a7.command(kind, self.base['postgres'])], step)

    def capture_preservation(self):
        persistent = {}
        external = set(self.base.get('external_roots', []))
        for raw in self.base['preservation_roots']:
            persistent[raw] = fs.snapshot(raw, content=raw not in external, tree=raw not in external,
                exclude=('lifecycle',) if Path(raw) == self.layout.state else (), preserved=True)
        return dict(format='craftcore-nul-preservation-v2', policy=inventory.POLICY,
                    persistent=persistent, **self.residual_snapshot())

    def verify_terminal(self, done):
        self.file_scope(done)
        remaining = {i for i, action in enumerate(self.steps) if action['kind'] not in {'terminal-verification'}} - done
        if remaining:
            raise Refusal('Original approved removal steps are incomplete; verification cannot establish terminal success.')
        for path in self.base['files']:
            if not fs.absent(path):
                raise Refusal('Application file/registration remains or was replaced.')
        current = self.pg(done)
        if current['container'] or current['network']:
            raise Refusal('Exclusive runtime still exists.')
        states = self.states(done)
        self.collector.writers(states, current, stopped=True)
        self.no_database_listener()
        if self.preservation(done=done) is None:
            raise Refusal('Stopped-writer preservation evidence is missing.')
        definitions = {Path(p): bytes.fromhex(v) for p, v in self.base['system']['definitions'].items()}
        links, extra = services.registrations(self.layout, list(states), definitions)
        if links:
            raise Refusal('Activation registrations remain.')
        return True

    def execute(self):
        pending = None
        for event in self.record.events:
            if event['event'] == 'intent':
                pending = event['payload']['step']
            elif event['event'] == 'result':
                pending = None
        try:
            for index, action in enumerate(self.steps):
                if index in self.done:
                    continue
                if pending is not None and pending != index:
                    raise UnknownOutcome('Interrupted step ordering differs from the original approved plan.')
                self.guard_settled(index)
                if pending == index:
                    if self.after(index, self.done):
                        self.revalidate(self.done | {index})
                        self.record.append('result', dict(step=index, reconciled='after', directories=self.directory_result(index)))
                        self.done.add(index)
                        pending = None
                        continue
                    # Exact original before-state + settled manager/group is the
                    # only permission to repeat an interrupted, uneffected step.
                    self.revalidate(self.done)
                else:
                    self.revalidate(self.done)
                    self.record.append(action['stage'])
                    self.record.append('intent', dict(step=index))
                    pending = index
                self.effect(index)
                if not self.after(index, self.done):
                    raise UnknownOutcome('Effect postcondition is unverified; no blind repeat or next effect.')
                self.revalidate(self.done | {index})
                payload = dict(step=index, directories=self.directory_result(index))
                if action['kind'] == 'preservation-baseline':
                    payload['preservation.json'] = digest(read_file(self.record.path / 'preservation.json', journal.LIMIT, protected=True, mode=0o600))
                self.record.append('result', payload)
                self.done.add(index)
                pending = None
            self.verify_terminal(self.done)
            descriptor = dict(format='craftcore-preserved-state-v2', policy=inventory.POLICY,
                residuals=self.plan['residuals'], containing_directories=self.plan['containing_directories'], preexisting_absent=self.plan['preexisting_absent'], operation_id=self.record.ident,
                tool_sha256=self.plan['executor'], profile=self.plan['profile'], plan_id=self.plan['plan_id'], scope_id=self.plan['scope_id'],
                status='removed_preserved', instance=self.base['source_state']['instance'],
                source_provenance=self.plan['installation_identity'], original_metadata=self.base['original_metadata'],
                workspace_mappings=self.plan['scope']['workspace_mappings'], preservation_paths=self.base['preservation_roots'],
                postgres_identity=self.base['postgres'], schema_contract=self.base['source_state'].get('schema_level'),
                file_contract='preserved-original-bytes-no-migration', verification='independently-observed',
                preservation_sha256=digest(read_file(self.record.path / 'preservation.json', journal.LIMIT, protected=True, mode=0o600)))
            checksum = self.record.component('descriptor.json', descriptor)
            self.record.append('removed_preserved', {'descriptor.json': checksum})
            return self.result('removed_preserved'), 0
        except BaseException as error:
            status = 'unknown_outcome' if isinstance(error, UnknownOutcome) else 'partial'
            if pending is not None and self.steps[pending]['kind'] == 'terminal-verification':
                status = 'partial' if self.done else 'blocked'
            elif pending is not None and not isinstance(error, UnknownOutcome):
                try:
                    self.guard_settled(pending)
                    if self.after(pending, self.done):
                        self.revalidate(self.done | {pending})
                        payload = dict(step=pending, reconciled='after-interruption', directories=self.directory_result(pending))
                        if self.steps[pending]['kind'] == 'preservation-baseline':
                            payload['preservation.json'] = digest(read_file(self.record.path / 'preservation.json', journal.LIMIT, protected=True, mode=0o600))
                        self.record.append('result', payload)
                        self.done.add(pending)
                    else:
                        self.revalidate(self.done)
                except BaseException:
                    status = 'unknown_outcome'
            if not self.done and pending is None:
                status = 'blocked'
            # No raw exception or subprocess/secret-bearing text in durable logs.
            try:
                self.record.append(status, dict(completed_step_count=len(self.done), last_proven_step=max(self.done) if self.done else None, reason='effect_or_evidence_unsettled'))
            except BaseException:
                pass  # The preceding durable intent remains authoritative.
            return self.result(status), 1

    def result(self, status):
        return dict(format='craftcore-uninstall-result-v2', policy=inventory.POLICY, status=status, operation_id=self.record.ident,
                    residuals=self.plan['residuals'], containing_directories=self.plan['containing_directories'],
                    preexisting_absent=self.plan['preexisting_absent'], removal_complete=status in {'removed_preserved', 'verified'},
                    completed_steps=len(self.done), required_steps=len(self.steps),
                    plan_id=self.plan['plan_id'], official_cli=str(maintenance.target(self.layout, self.plan['executor']) / 'scripts/craftcore'))


def execute_plan(collector, plan, approval, *, resume=None):
    layout = collector.layout
    if plan.get('format') != inventory.FORMAT or plan.get('policy') != inventory.POLICY or plan.get('operation') != 'uninstall':
        raise Refusal('Unsupported/deferred uninstall policy or legacy operation; no effects performed.')
    with lifecycle_lock():
        journal.interlock(layout, active=resume, allow_preserved=True)
        from postgres import provision as pg
        state = collector.private.get('source_state') if not resume else journal.Journal(layout, resume).baseline()['source_state']
        values = pg.identity(state['instance'], 'installation', state['postgres_port'])
        with pg.instance_lock(values['CRAFTCORE_PG_PROJECT']):
            if resume:
                collector.active_operation = resume
                record = journal.Journal(layout, resume)
                if record.plan['plan_id'] != plan['plan_id']:
                    raise Refusal('Resume approval does not bind the original plan.')
            else:
                fresh = collector.plan(profile=plan['profile']['name'] if plan['profile']['name'] != 'modern' else None,
                                       operation=plan['operation'])
                if fresh['plan_id'] != plan['plan_id'] or fresh['blockers']:
                    raise Refusal('Plan changed under lifecycle lock; request a fresh read-only preview.')
                record = journal.Journal.create(layout, plan, approval, collector.private)
                record.append('preflight_verified')
            if plan['operation'] == 'adopt':
                collector.active_operation = record.ident
                base = record.baseline()
                fresh = collector.plan(profile=plan['profile']['name'], operation='adopt')
                if fresh['plan_id'] != plan['plan_id'] or fresh['blockers']:
                    raise Refusal('Adoption scope changed before publication.')
                if not any(e['event'] == 'intent' for e in record.events):
                    record.append('intent', dict(step=0))
                adoption = dict(format='craftcore-legacy-adoption-v1', operation_id=record.ident,
                    profile=plan['profile'], scope_id=plan['scope_id'], plan_id=plan['plan_id'], tool_sha256=plan['executor'],
                    original_metadata=base['original_metadata'], source_provenance=plan['installation_identity'],
                    inventory=base['files'], source_mapping='historical-transformed-source-v1',
                    authority_reference=approval, system=base['system'], postgres=base['postgres'])
                checksum = record.component('adoption.json', adoption)
                if not any(e['event'] == 'result' for e in record.events):
                    record.append('result', dict(step=0, **{'adoption.json': checksum}))
                record.append('adopted', {'adoption.json': checksum})
                return dict(format='craftcore-uninstall-result-v2', policy=inventory.POLICY, status='adopted', operation_id=record.ident,
                    plan_id=plan['plan_id'], scope_id=plan['scope_id']), 0
            return Executor(record, collector).execute()


def verify(ident, *, layout=LAYOUT, collector=None):
    record = journal.Journal(layout, ident)
    if record.plan['operation'] == 'adopt':
        current = (collector or inventory.Inventory(layout)).plan(profile=record.plan['profile']['name'], operation='adopt')
        good = not current['blockers'] and current['scope_id'] == record.plan['scope_id'] and record.events[-1]['event'] == 'adopted'
        return dict(format='craftcore-uninstall-verification-v2', status='verified' if good else 'blocked', operation_id=ident), 0 if good else 1
    worker = Executor(record, collector)
    try:
        for step in range(len(worker.steps)):
            worker.guard_settled(step)
        worker.revalidate(worker.done)
        worker.verify_terminal(worker.done)
        descriptor = journal.read_component(record.path / 'descriptor.json')
        if (record.events[-1]['event'] != 'removed_preserved' or descriptor.get('format') != 'craftcore-preserved-state-v2' or descriptor.get('policy') != inventory.POLICY
                or any(descriptor.get(k) != record.plan[k] for k in ('residuals', 'containing_directories', 'preexisting_absent'))
                or descriptor.get('operation_id') != ident or descriptor.get('plan_id') != record.plan['plan_id']):
            raise Refusal('Terminal settlement/descriptor is incomplete; use original-scope resume.')
        return dict(worker.result('verified'), format='craftcore-uninstall-verification-v2'), 0
    except (Refusal, OSError, KeyError, ValueError):
        return dict(worker.result('blocked'), format='craftcore-uninstall-verification-v2'), 1
