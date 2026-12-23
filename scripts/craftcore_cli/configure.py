"""Official allowlisted post-install configuration; no secret store or DB migration."""
import os
from pathlib import Path
import uuid
import re
import time
from .common import (LAYOUT, Refusal, Probe, encoded, digest, read_file, environment,
                     encode_environment, postgres_values, postgres_module, health, parse_json)
from .settings import configure_input, validate, url
from .install import Installer, load_state, save_state, lifecycle_lock, directory, new_file, sync_directory
from .backup import Backup, APPS, storage_plan
from . import doctor, admission

CONTRACT = 'craftcore-configure-v1'


class Configure:
    def __init__(self, layout=LAYOUT, probe=None):
        self.layout, self.probe = layout, probe or Probe()

    def capability(self, state):
        # This is an installed capability, never permission derived merely from
        # the external bootstrap's ability to read schema3.
        if state.get('schema') != 3 or not state.get('admission'):
            raise Refusal('Installed release does not support post-install Configure; perform the supported Upgrade first')
        installer = Installer(self.layout, self.probe)
        installer.state = state
        installer.verify_source()
        source = installer.release/'scripts/craftcore_cli/configure.py'
        if 'scripts/craftcore_cli/configure.py' not in state['files'] or CONTRACT.encode() not in read_file(source, protected=True):
            raise Refusal('Installed release does not support post-install Configure; perform the supported Upgrade first')
        from .release import validate_state_readers
        validate_state_readers(installer.source_inputs(), dict(state, configuration_intent=None), self.layout)
        admission.admission_guard.verify_payload(self.layout.state_file, state['admission']['sha256'])
        return installer

    def plan(self, desired):
        admission.require_settled(self.layout)
        state = load_state(self.layout)
        installer = self.capability(state)  # Before intent, stop or any write.
        if state['phase'] != 'installed' or state.get('configuration_intent') is not None:
            raise Refusal('Configure requires a settled completed installation.')
        old = validate(state['settings'])
        if desired['paths'] != old['paths'] or desired['ports']['postgres'] != old['ports']['postgres']:
            raise Refusal('Configure cannot relocate paths or change the active PostgreSQL port.')
        worker = Backup(self.layout, self.probe)
        checked, release = worker.validate()
        if checked != state:
            raise Refusal('Configuration changed during planning.')
        worker.state = state
        previous = worker.states()
        if any(previous[n]['ActiveState'] != 'active' for n in ('craftcore-backend.service','craftcore-web.service')):
            raise Refusal('Configure requires healthy active core services.')
        if any(previous[n]['ActiveState'] not in ('active','inactive') for n in APPS):
            raise Refusal('Configure requires settled own service states.')
        doctor.runtime_configuration(self.layout, state, self.probe)
        enabled = ('backend','web','postgres') + (('mcp','mcp_proxy') if previous['craftcore-mcp-remote.service']['ActiveState']=='active' else ())
        if len({desired['ports'][key] for key in enabled}) != len(enabled):
            raise Refusal('Enabled desired endpoints overlap.')
        pg = postgres_module()
        for key in enabled:
            port = desired['ports'][key]
            if port != old['ports'][key] and port not in {old['ports'][k] for k in enabled if k != 'postgres'}:
                pg.probe_port(port)
        future = dict(state, settings=desired, config_revision=state['config_revision']+1,
                      artifacts=dict(state['artifacts']))
        _, values = postgres_values(self.layout, state['instance'], state['postgres_port'])
        outputs = {str(path):(mode,data) for path,data,mode in installer.service_artifacts(installer.source_inputs(), state=future)}
        outputs[str(self.layout.config/'backend.env')] = (0o400, encode_environment(environment(self.layout, values, future)))
        changes = []
        for raw,(mode,data) in outputs.items():
            record = state['artifacts'].get(raw)
            if record is None or record['mode'] != mode:
                raise Refusal('Configure cannot adopt a generated destination.')
            old_bytes = read_file(Path(raw), protected=True, mode=mode)
            if digest(old_bytes) != record['sha256']:
                raise Refusal('Confirmed generated configuration has drifted.')
            if old_bytes != data:
                changes.append(dict(path=raw, mode=mode, old=old_bytes.hex(), desired=data.hex()))
        return state, future, changes, previous, worker, release

    def affected(self, changes):
        """Only consumers of changed outputs and their APP dependents stop."""
        units=set()
        for change in changes:
            path=Path(change['path'])
            if path.parent==self.layout.units:
                units.add(path.name)
            elif path==self.layout.config/'backend.env':
                units.add('craftcore-backend.service')
            elif path==self.layout.config/'web.conf':
                units.add('craftcore-web.service')
            elif path==self.layout.config/'mcp.conf':
                units.add('craftcore-mcp-remote.service')
            else:
                raise Refusal('Configure output has no supported affected-service contract.')
        if 'craftcore-backend.service' in units:
            units.update(APPS)  # web and MCP depend on the backend.
        if not units <= set(APPS):
            raise Refusal('Configure cannot change PostgreSQL or foreign units.')
        return [name for name in APPS if name in units]

    def execute(self, config=None, *, print_settings=False, confirmed=False, maintenance=False, writers=False):
        state = load_state(self.layout)
        if print_settings:
            if config is not None or confirmed or maintenance or writers:
                raise Refusal('Configure --print is a separate read-only mode.')
            print(encoded(dict(version=1, **state.get('settings', {}))).decode(), end='')
            return 0
        self.capability(state)
        if config is None:
            raise Refusal('Configure requires --config with an absolute protected JSON file.')
        desired = configure_input(config)
        if state.get('configuration_intent') is not None:
            if not (confirmed and maintenance and writers):
                raise Refusal('Pending Configure requires exact confirmed publication settlement.')
            with lifecycle_lock():
                return self.resume_publication(load_state(self.layout), desired)
        state, future, changes, previous, worker, release = self.plan(desired)
        print(encoded(dict(old=state['settings'], desired=desired,
                           changed_files=[c['path'] for c in changes], affected_units=self.affected(changes))).decode(), end='')
        if not confirmed:
            if maintenance or writers:
                raise Refusal('Apply requires --yes --stop-services --writers-stopped.')
            return 0
        if not (maintenance and writers):
            raise Refusal('Apply requires --yes --stop-services --writers-stopped.')
        with lifecycle_lock():
            state, future, changes, previous, worker, release = self.plan(desired)
            if not changes:
                return 0
            affected = self.affected(changes)
            ident = uuid.uuid4().hex
            evidence = self.layout.config/'install-logs'/('configure-'+ident)
            directory(evidence, 0o700)
            worker.stage = evidence
            intent = dict(format=1, id=ident, phase='stop_pending', old_revision=state['config_revision'],
                          desired_revision=future['config_revision'], old=state['settings'], desired=desired,
                          changes=changes, affected_units=affected, previous_services=previous, command_pending=None)
            state['configuration_intent'] = intent
            save_state(self.layout, state)
            admission.intent(self.layout, 'configure', ident, [n for n in affected if previous[n]['ActiveState']=='active'])
            def effect(argv):
                intent['command_pending'] = list(argv)
                save_state(self.layout, state)
                worker.run(argv, timeout=90)
                intent['command_pending'] = None
                save_state(self.layout, state)
            for name in affected:
                if previous[name]['ActiveState']=='active':
                    effect(['systemctl','stop',name])
            stopped = worker.states()
            if any(stopped[n]['ActiveState']!='inactive' for n in affected) or any(
                    stopped[n]['ActiveState']!=previous[n]['ActiveState'] for n in APPS if n not in affected):
                raise Refusal('Configure shutdown is unverified; preserve intent and stopped state.')
            roots,_ = storage_plan(self.layout, release)
            worker.processes(roots, stopped, release)
            for key in ('backend','web','mcp','mcp_proxy'):
                if desired['ports'][key] != state['settings']['ports'][key]:
                    postgres_module().probe_port(desired['ports'][key])
            intent['phase'] = 'publication'
            save_state(self.layout, state)
            for change in changes:
                path = Path(change['path'])
                if read_file(path, protected=True, mode=change['mode']) != bytes.fromhex(change['old']):
                    raise Refusal('Configure output changed during publication.')
                temporary = path.with_name(path.name+'.configure-next')
                new_file(temporary, bytes.fromhex(change['desired']), change['mode'])
                os.replace(temporary, path)
                sync_directory(path.parent)
            return self.finish_publication(state, future, intent, worker, evidence)


    def finish_publication(self, state, future, intent, worker, evidence):
        changes, previous, ident = intent['changes'], intent['previous_services'], intent['id']
        for change in changes:
            future['artifacts'][change['path']] = dict(mode=change['mode'],sha256=digest(bytes.fromhex(change['desired'])))
        intent['phase'] = 'reload_pending'
        future['configuration_intent'] = intent
        state = future
        save_state(self.layout, state)
        if any(Path(c['path']).parent==self.layout.units for c in changes):
            intent['command_pending'] = ['systemctl','daemon-reload']
            save_state(self.layout,state)
            worker.run(['systemctl','daemon-reload'],timeout=90)
            intent['command_pending'] = None
            save_state(self.layout,state)
        doctor.services(self.layout, state, self.probe, require_running=False)
        # The intent remains durable until actual runtime settlement.
        intent['phase'] = 'startup'
        intent['startup_may_have_occurred'] = True
        save_state(self.layout, state)
        admission.intent(self.layout, 'configure', ident, [n for n in intent['affected_units'] if previous[n]['ActiveState']=='active'], startup=True)
        for name in reversed(APPS):
            if name in intent['affected_units'] and previous[name]['ActiveState']=='active':
                # Backup.run has its own durable command files. Do not change
                # the exact state hash while a permit is being consumed.
                worker.run(['systemctl','start',name], timeout=90)
        doctor.services(self.layout, state, self.probe, require_running=False)
        deadline = time.monotonic()+60
        while time.monotonic() < deadline:
            try:
                if parse_json(health(url(state,'backend','/api/health'))).get('status') != 'ok' or not health(url(state,'web','/')):
                    raise Refusal('Configure health is unverified.')
                break
            except (OSError, Refusal):
                time.sleep(1)
        else:
            raise Refusal('Configure health deadline exceeded; preserve startup intent.')
        doctor.runtime_configuration(self.layout, state, self.probe)
        for name in APPS:
            if worker.states()[name]['ActiveState'] != previous[name]['ActiveState']:
                raise Refusal('Configure service settlement differs from previous active states.')
        new_file(evidence/'completed-intent.json', encoded(intent), 0o600)
        state['configuration_intent'] = None
        save_state(self.layout, state)
        admission.settle(self.layout)
        return 0

    def resume_publication(self, state, desired):
        installer = self.capability(state)
        intent = state['configuration_intent']
        if (intent.get('phase') != 'publication' or intent.get('command_pending') is not None
                or intent.get('desired') != desired or intent.get('old') != state['settings']
                or intent.get('old_revision') != state['config_revision']
                or intent.get('desired_revision') != state['config_revision']+1
                or not isinstance(intent.get('id'),str) or not re.fullmatch('[0-9a-f]{32}',intent['id'])):
            raise Refusal('Configure outcome requires separate recovery; only exact known file publication can resume.')
        future = dict(state, settings=desired, config_revision=intent['desired_revision'], artifacts=dict(state['artifacts']))
        installer.verify_directory_receipts()
        _, values = postgres_values(self.layout, state['instance'],state['postgres_port'])
        expected = {str(path):(mode,data) for path,data,mode in installer.service_artifacts(installer.source_inputs(), state=future)}
        expected[str(self.layout.config/'backend.env')] = (0o400,encode_environment(environment(self.layout,values,future)))
        if intent.get('affected_units') != self.affected(intent['changes']):
            raise Refusal('Configure affected services differ from the exact output contract.')
        touched = set()
        for change in intent['changes']:
            raw = change['path']
            if (raw in touched or raw not in expected or change['mode'] != expected[raw][0]
                    or bytes.fromhex(change['desired']) != expected[raw][1]
                    or digest(bytes.fromhex(change['old'])) != state['artifacts'][raw]['sha256']):
                raise Refusal('Pending Configure outputs differ from the authorized renderer.')
            touched.add(raw)
        from .nul_profiles import artifact_limit
        for raw,record in state['artifacts'].items():
            current = read_file(Path(raw),artifact_limit(self.layout,state,Path(raw)),protected=True,mode=record['mode'])
            change = next((c for c in intent['changes'] if c['path']==raw),None)
            if change is None:
                if digest(current) != record['sha256']:
                    raise Refusal('Unchanged artifact drifted during Configure.')
            elif current not in (bytes.fromhex(change['old']),bytes.fromhex(change['desired'])):
                raise Refusal('Unknown file publication outcome; no retry.')
        worker = Backup(self.layout,self.probe);worker.state=state
        states = worker.states()
        if any(states[n]['ActiveState']!='inactive' for n in intent['affected_units']) or any(
                states[n]['ActiveState']!=intent['previous_services'][n]['ActiveState'] for n in APPS if n not in intent['affected_units']):
            raise Refusal('Configure continuation requires every affected APP still stopped.')
        roots,_ = storage_plan(self.layout,installer.release)
        worker.processes(roots,states,installer.release)
        evidence = self.layout.config/'install-logs'/('configure-'+intent['id'])
        from .common import secure
        secure(evidence,directory=True,mode=0o700)
        worker.stage=evidence
        # All prior command outcomes must have settled, not merely exited.
        for path in evidence.glob('command-*'):
            if path.suffix == '.settled':continue
            if not path.with_suffix('.settled').exists():
                raise Refusal('Unknown manager outcome; no Configure replay.')
            worker.sequence=max(worker.sequence,int(path.name.removeprefix('command-')))
        for change in intent['changes']:
            path=Path(change['path']);desired_bytes=bytes.fromhex(change['desired'])
            if read_file(path,protected=True,mode=change['mode']) == desired_bytes:continue
            temporary=path.with_name(path.name+'.configure-next')
            if temporary.exists() or temporary.is_symlink():
                if read_file(temporary,protected=True,mode=change['mode']) != desired_bytes:
                    raise Refusal('Configure staging differs; no adoption.')
            else:new_file(temporary,desired_bytes,change['mode'])
            if read_file(path,protected=True,mode=change['mode']) != bytes.fromhex(change['old']):
                raise Refusal('Configure destination changed before exact publication.')
            os.replace(temporary,path);sync_directory(path.parent)
        return self.finish_publication(state,future,intent,worker,evidence)
