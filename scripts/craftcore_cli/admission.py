"""Bounded publication and controlled startup for the existing lifecycle."""
from .common import CONTROL_STATE_LIMIT
import os
from pathlib import Path
from .common import Refusal, read_file, digest, encoded, parse_json, secure
from .install import directory, new_file, save_state, sync_directory
from . import admission_guard


def payload_inputs():
    scripts=Path(__file__).resolve().parents[1]
    files={'postgres/'+name:read_file(scripts/'postgres'/name,2*1024*1024)
           for name in ('provision.py','init-installation.sh','installation.override.yml')}
    files['postgres/catalog.py']=read_file(Path(__file__).with_name('upgrade_catalog.py'),2*1024*1024)
    header=b'PG_INPUTS = '+encoded({name:digest(raw) for name,raw in files.items()})
    raw=header+read_file(Path(__file__).with_name('admission_guard.py'))
    compile(raw,'guard.py','exec')
    return raw,files


def describe(layout):
    raw,_=payload_inputs()
    checksum=digest(raw)
    return dict(sha256=checksum,path=str(layout.state/'lifecycle/admission'/checksum/'guard.py'))


def publish(layout):
    raw,files=payload_inputs()
    payload=describe(layout)
    parent=layout.state/'lifecycle'
    directory(parent,0o700);directory(parent/'admission',0o700)
    destination=Path(payload['path']).parent
    directory(destination,0o700);directory(destination/'postgres',0o700)
    for name,data in dict(files,**{'guard.py':raw}).items():
        path=destination/name
        mode=0o700 if name=='guard.py' else 0o600
        if path.exists() or path.is_symlink():
            if read_file(path,2*1024*1024,protected=True,mode=mode)!=data:
                raise Refusal('Published admission input differs; no repair.')
        else:new_file(path,data,mode)
    admission_guard.verify_payload(layout.state_file,payload['sha256'])
    return payload


def gated(data, layout, unit, payload):
    if unit not in admission_guard.APPS:
        return data
    command = ('ExecStartPre=/usr/bin/python3 -I -B '+payload['path']+' '+str(layout.state_file)+' '+unit+' '+payload['sha256']+'\n').encode()
    if data.count(b'[Service]\n') != 1 or b'craftcore_cli/admission' in data:
        raise Refusal('Unsupported APP unit admission transition.')
    return data.replace(b'[Service]\n', b'[Service]\n'+command, 1)


def intent(layout, kind, operation_id, units, *, startup=False):
    from .upgrade import publish_json
    proc = Path('/proc')
    state = parse_json(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600))
    payload = state.get('admission')
    if payload is None:
        op = parse_json(read_file(layout.state/'upgrade/operation.json', protected=True, mode=0o600))
        payload = op['admission']['payload']
    if kind == 'install':
        previous={name:'inactive' for name in units}
    elif kind == 'configure':
        previous={name:state['configuration_intent']['previous_services'][name]['ActiveState'] for name in units}
    elif kind == 'restore':
        previous={name:state['restore_intent']['previous_services'][name]['ActiveState'] for name in units}
    elif kind == 'upgrade':
        operation=parse_json(read_file(layout.state/'upgrade/operation.json',protected=True,mode=0o600))
        previous={name:operation['previous_services'][name]['ActiveState'] for name in units}
    elif kind == 'backup':
        original=parse_json(read_file(layout.backups/(operation_id+'.partial')/'previous-services.json',protected=True,mode=0o600))
        previous={name:original[name]['ActiveState'] for name in units}
    else:
        raise Refusal('Unsupported startup intent kind.')
    config_refs={raw:ref for raw,ref in state['artifacts'].items() if layout.config in Path(raw).parents}
    record = dict(format=1, kind=kind, operation_id=operation_id, status='startup' if startup else 'pending',
                  eligible_previous_states=previous,configuration_sha256=digest(encoded(config_refs)),
                  units=list(units), controller_pid=os.getpid(),
                  controller_start_ticks=admission_guard.process_identity(os.getpid()),
                  boot_id=(proc/'sys/kernel/random/boot_id').read_text().strip(),
                  state_sha256=digest(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600)),
                  current=str(layout.current.readlink()), payload_sha256=payload['sha256'])
    publish_json(layout.state/'lifecycle/startup-intent.json', record)
    return record


def settle(layout):
    from .upgrade import publish_json
    path = layout.state/'lifecycle/startup-intent.json'
    record = parse_json(read_file(path, protected=True, mode=0o600))
    record['status'] = 'completed'
    publish_json(path, record)


def overlay(layout, state):
    """Journal-bound legacy unit receipts; never rewrite old source state."""
    path = layout.state/'upgrade/operation.json'
    if not path.exists():
        return state
    operation = parse_json(read_file(path, 65536, protected=True, mode=0o600))
    transition = operation.get('admission')
    if not transition or state['release'] != operation['source']['release'] or state.get('inputs_sha256') != operation['source']['inputs_sha256']:
        return state
    if transition.get('effective_source_state_sha256', transition['source_state_sha256']) != digest(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600)):
        raise Refusal('Admission overlay is not bound to original source state.')
    artifacts = dict(state['artifacts'])
    for raw, change in transition['units'].items():
        if artifacts.get(raw, {}).get('sha256') != change['old_sha256']:
            raise Refusal('Admission overlay lacks exact original ownership.')
        artifacts[raw] = dict(artifacts[raw], sha256=change['desired_sha256'])
    return dict(state, artifacts=artifacts)


def require_settled(layout):
    """Entry gate for new mutating operations, never a read-only repair bypass."""
    path=layout.state/'lifecycle/startup-intent.json'
    if path.exists() or path.is_symlink():
        value=parse_json(read_file(path,protected=True,mode=0o600))
        if value.get('status')!='completed':
            raise Refusal('An unsettled configuration/Backup/Restore startup intent blocks a new operation.')
    if layout.state_file.exists():
        state=parse_json(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True,mode=0o600))
        if any(state.get(k) is not None for k in ('configuration_intent','restore_intent')):
            raise Refusal('An unsettled configuration/Restore intent blocks a new operation.')
