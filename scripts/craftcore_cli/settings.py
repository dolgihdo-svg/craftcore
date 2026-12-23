"""Allowlisted initial configuration and bounded Install/Resume publication."""
from __future__ import annotations
from dataclasses import replace
from pathlib import Path
import os
import re
from .common import LAYOUT, Refusal, digest, encoded, parse_json, read_file, secure, trusted_parents, postgres_module

PORTS = dict(web=18480, backend=18400, mcp=18401, mcp_proxy=18481, postgres=15432)
PATHS = ('root', 'config', 'state', 'backups', 'launcher')
APPLICATION = dict(chat_execution_timeout_seconds=10800, telegram_target_chat_id=None,
                   wordpress_base_url=None, wordpress_username=None)


def validate_application(value):
    from urllib.parse import urlsplit
    if not isinstance(value, dict) or set(value) != set(APPLICATION):
        raise Refusal('Unknown or missing application setting; credentials belong in Vault.')
    timeout = value['chat_execution_timeout_seconds']
    if type(timeout) is not int or not 60 <= timeout <= 86400:
        raise Refusal('Chat execution timeout must be an integer from 60 to 86400.')
    target = value['telegram_target_chat_id']
    if target is not None and (not isinstance(target, str) or not re.fullmatch(r'(?:-?[0-9]+|@[A-Za-z0-9_]{5,32})', target)):
        raise Refusal('Invalid operator Telegram destination.')
    address, username = value['wordpress_base_url'], value['wordpress_username']
    if (address is None) != (username is None):
        raise Refusal('WordPress URL and username must both be set or both null.')
    if address is not None:
        if not isinstance(address, str) or len(address) > 4096 or any(ord(c) < 33 or ord(c) == 127 or not c.isprintable() for c in address):
            raise Refusal('Invalid WordPress HTTPS URL.')
        try:
            parsed = urlsplit(address)
            port = parsed.port
        except ValueError:
            raise Refusal('Invalid WordPress HTTPS URL.') from None
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment or '\\' in address):
            raise Refusal('WordPress requires an absolute HTTPS URL without credentials, query or fragment.')
        if not isinstance(username, str) or not 1 <= len(username) <= 128 or not username.isprintable():
            raise Refusal('Invalid WordPress username.')
    return value


def validate_config(value):
    if not isinstance(value, dict) or set(value) != {'version', 'ports', 'paths', 'application'} or type(value['version']) is not int or value['version'] != 1:
        raise Refusal('Configure input requires version 1, ports, paths and application.')
    validate({key:value[key] for key in ('ports', 'paths')})
    validate_application(value['application'])
    return {key:value[key] for key in ('ports', 'paths', 'application')}


def configure_input(path):
    path = Path(path)
    trusted_parents(path)
    result = validate_config(parse_json(read_file(path, 65536, protected=True, mode=0o600)))
    if path.resolve() != path or any(path == Path(raw) or Path(raw) in path.parents for raw in result['paths'].values()):
        raise Refusal('Configure input must be canonical and outside installation destinations.')
    return result



def defaults(layout=LAYOUT):
    return dict(ports=dict(PORTS), paths={key: str(getattr(layout, key)) for key in PATHS})


def validate(value):
    if not isinstance(value, dict) or set(value) not in ({'ports', 'paths'}, {'ports', 'paths', 'application'}):
        raise Refusal('Initial settings require exactly ports and paths; see the release INSTALL.md.')
    if not isinstance(value['ports'], dict) or set(value['ports']) != set(PORTS):
        raise Refusal('Unknown or missing initial endpoint setting.')
    if any(type(port) is not int or not 1024 <= port <= 65535 for port in value['ports'].values()):
        raise Refusal('Initial endpoint ports must be integers from 1024 through 65535.')
    # Optional MCP endpoints are validated when enabled; they reserve no listener
    # during the initial disabled installation.
    required = [value['ports'][name] for name in ('web', 'backend', 'postgres')]
    if len(set(required)) != len(required):
        raise Refusal('Required selected endpoints overlap; edit initial settings before Resume.')
    if not isinstance(value['paths'], dict) or set(value['paths']) != set(PATHS):
        raise Refusal('Unknown or missing initial layout setting.')
    paths = []
    for key, raw in value['paths'].items():
        if (not isinstance(raw, str) or not re.fullmatch(r'/[A-Za-z0-9_./-]+', raw)
                or str(Path(raw)) != raw or '..' in Path(raw).parts or raw == '/'):
            raise Refusal('Initial paths must be absolute canonical paths using letters, numbers, slash, dot, dash or underscore.')
        path = Path(raw)
        if any(path == p or path in p.parents or p in path.parents for p in paths):
            raise Refusal('Initial layout roots/launcher must not overlap.')
        paths.append(path)
    if 'application' in value:
        validate_application(value['application'])
    return value


def read_input(path):
    path = Path(path)
    if len(str(path)) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in str(path)):
        raise Refusal('Initial settings input requires a printable bounded path.')
    trusted_parents(path)
    value = validate(parse_json(read_file(path, 65536, protected=True, mode=0o600)))
    if set(value) != {'ports','paths'}:
        raise Refusal('Initial Install input remains ports/paths only; use official post-install Configure for application settings.')
    if any(path == Path(raw) or Path(raw) in path.parents for raw in value['paths'].values()):
        raise Refusal('Editable settings input must be outside installation destinations.')
    return value


def layout_for(value, base=LAYOUT):
    validate(value)
    return replace(base, **{key: Path(raw) for key, raw in value['paths'].items()})


def selected(state):
    if 'settings' in state:
        return validate(state['settings'])
    # Existing source fixtures/installed snapshots remain readable; a new public
    # CLI Install always supplies the explicit new snapshot.
    return dict(ports=dict(web=8080, backend=8000, mcp=8001, mcp_proxy=8081,
                          postgres=state['postgres_port']), paths=defaults()['paths'])


def url(state, component, suffix=''):
    return 'http://127.0.0.1:' + str(selected(state)['ports'][component]) + suffix


def render(data, layout, state):
    """Render owned copies; immutable release templates are never edited."""
    ports = selected(state)['ports']
    paths = {'/opt/craftcore': str(layout.root), '/etc/craftcore': str(layout.config),
             '/var/lib/craftcore': str(layout.state), '/var/backups/craftcore': str(layout.backups)}
    data = re.sub(rb'/opt/craftcore|/etc/craftcore|/var/lib/craftcore|/var/backups/craftcore',
                  lambda match: paths[match[0].decode()].encode(), data)
    mapping = {'8080': ports['web'], '8000': ports['backend'], '8001': ports['mcp'], '8081': ports['mcp_proxy']}
    data = re.sub(rb'127\.0\.0\.1:(8080|8000|8001|8081)(?![0-9])',
                  lambda match: ('127.0.0.1:'+str(mapping[match[1].decode()])).encode(), data)
    data = data.replace(b'--port 8000', ('--port '+str(ports['backend'])).encode())
    if layout.state != LAYOUT.state:
        # The installer owns/prepares the actual path. StateDirectory would
        # otherwise create an unrelated /var/lib/craftcore directory.
        data = b'\n'.join(line for line in data.split(b'\n') if not line.startswith((b'StateDirectory=', b'StateDirectoryMode=')))
    return data.replace(b'@INSTANCE@', state['instance'].encode()).replace(b'@PORT@', str(state['postgres_port']).encode())


def inactive(worker, unit):
    raw = worker.probe.run(['systemctl', 'show', unit, '--property=ActiveState', '--property=MainPID', '--property=Job'])
    fields = raw.splitlines()
    if len(fields) != 3:
        raise Refusal('Endpoint finalization requires settled own service state; inspect manager jobs privately.')
    values = dict(line.split('=', 1) for line in fields)
    if values.get('ActiveState') != 'inactive' or values.get('MainPID') != '0' or values.get('Job') not in ('', '0'):
        raise Refusal('Endpoint has activated or manager outcome is unsettled; initial Resume cannot reconfigure it.')


def finalize(worker, desired):
    """A finite intent, not a lifecycle state machine or a migration engine."""
    from .install import save_state, sync_directory, new_file
    state, layout = worker.state, worker.layout
    intent = state.get('configuration_intent')
    if intent:
        if intent['desired'] != desired:
            raise Refusal('Pending configuration publication requires the same desired input before another edit.')
    else:
        old = validate(state['settings'])
        if old == desired:
            return
        if state.get('directory_intent'):
            raise Refusal('Unknown directory creation outcome cannot be settled by changing settings.')
        worker.verify_artifacts()
        if state['phase'] == 'installed':
            raise Refusal('Installation is complete; draft input edits do not reconfigure installed services.')
        if desired['paths']['state'] != old['paths']['state']:
            raise Refusal('Materialized control/state root cannot move through initial Resume.')
        receipts = state.get('directory_receipts', {})
        for key in PATHS:
            if desired['paths'][key] != old['paths'][key]:
                if old['paths'][key] in receipts or old['paths'][key] in state['artifacts']:
                    raise Refusal('Materialized destination cannot move through initial Resume; preserve its data.')
                target = Path(desired['paths'][key])
                trusted_parents(target)
                if target.exists() or target.is_symlink():
                    raise Refusal('Desired destination is occupied; no overwrite or adoption.')
        for key, unit in (('backend', 'craftcore-backend.service'), ('web', 'craftcore-web.service'),
                          ('mcp', 'craftcore-mcp-remote.service'), ('mcp_proxy', 'craftcore-web.service')):
            if old['ports'][key] != desired['ports'][key] and ('services' in state['completed'] or state['pending'] in ('services', 'start', 'health')):
                inactive(worker, unit)
        if state.get('command_guard'):
            raise Refusal('Unknown command outcome cannot be settled by editing configuration.')
        if 'services' in state['completed']:
            from .doctor import services
            services(layout,state,worker.probe,require_running=False)
        changes = []
        pg = postgres_module()
        if old['ports']['postgres'] != desired['ports']['postgres'] and ('postgres-config' in state['completed'] or state['pending'] == 'postgres-config'):
            pgdir = layout.config/'postgres'
            if (pgdir/'.env.postgres').exists():
                values = pg.load(pgdir, pg.identity(state['instance'], 'installation', old['ports']['postgres']))
                snapshot = pg.Docker().snapshot()
                if any(c['Name'].lstrip('/') == values['CRAFTCORE_PG_PROJECT']+'-postgres-1' for c in snapshot['container']):
                    raise Refusal('PostgreSQL has activated; Resume cannot migrate its published endpoint.')
                pg.check_resources(values, snapshot, None, port_probe=lambda _: None)
                new_values = dict(values, POSTGRES_PORT=str(desired['ports']['postgres']))
                for name, data in (('.env.postgres', pg.encode(new_values)), ('.env.client', pg.encode(pg.client_values(new_values)))):
                    path = pgdir/name
                    old_raw = pg.read_private(path)
                    changes.append(dict(path=str(path), old=digest(old_raw), data=data.hex(), mode=0o400))
        future = dict(state, settings=desired, postgres_port=desired['ports']['postgres'])
        new_layout = layout_for(desired, layout)
        # Existing owned generated artifacts only. Build receipts, credentials,
        # source and user bytes never enter the rendering path.
        if str(layout.config/'backend.env') in state['artifacts']:
            from .common import environment, encode_environment
            values = pg.load(layout.config/'postgres', pg.identity(state['instance'], 'installation', old['ports']['postgres']))
            values['POSTGRES_PORT'] = str(future['postgres_port'])
            data = encode_environment(environment(new_layout, values, future))
            path = layout.config/'backend.env'
            changes.append(dict(path=str(path), old=state['artifacts'][str(path)]['sha256'], data=data.hex(), mode=0o400))
        if 'services' in state['completed'] or state['pending'] == 'services':
            for path, data, mode in worker.service_artifacts(worker.source_inputs(), state=future, layout=new_layout):
                record = state['artifacts'].get(str(path))
                if record is None:
                    if path.exists() or path.is_symlink():
                        raise Refusal('Configuration finalization cannot adopt an unowned generated artifact.')
                    continue
                changes.append(dict(path=str(path), old=record['sha256'], data=data.hex(), mode=mode))
        intent = dict(old=old, desired=desired, changes=changes)
        state['configuration_intent'] = intent
        save_state(layout, state)  # Protected state: may contain PG rendering bytes.
    worker.verify_directory_receipts()
    old = intent['old']
    # A persisted intent never proves that a service stayed inactive while the
    # CLI was interrupted (including a reboot after units had been enabled).
    if 'services' in state['completed'] or state['pending'] in ('services','start','health'):
        for key, unit in (('backend','craftcore-backend.service'),('web','craftcore-web.service'),
                          ('mcp','craftcore-mcp-remote.service'),('mcp_proxy','craftcore-web.service')):
            if old['ports'][key] != desired['ports'][key]:
                inactive(worker,unit)
    if old['ports']['postgres'] != desired['ports']['postgres']:
        pg = postgres_module()
        expected = pg.identity(state['instance'],'installation',old['ports']['postgres'])
        snapshot = pg.Docker().snapshot()
        if any(container['Name'].lstrip('/') == expected['CRAFTCORE_PG_PROJECT']+'-postgres-1' for container in snapshot['container']):
            raise Refusal('PostgreSQL activation observed during configuration publication; preserve intent and inspect exact outcome.')
    affected = {change['path'] for change in intent['changes']}
    from .nul_profiles import artifact_limit
    for raw,record in state['artifacts'].items():
        if raw not in affected and digest(read_file(Path(raw),artifact_limit(layout,state,Path(raw)),protected=True,mode=record['mode'])) != record['sha256']:
            raise Refusal('Unchanged owned artifact drifted during configuration publication; no effects authorized.')
    if set(intent) != {'old','desired','changes'} or validate(intent['old']) != state['settings']:
        raise Refusal('Invalid configuration publication provenance.')
    future = dict(state, settings=desired, postgres_port=desired['ports']['postgres'])
    allowed = {str(layout.config/'backend.env'):0o400, str(layout.config/'postgres/.env.postgres'):0o400, str(layout.config/'postgres/.env.client'):0o400}
    if 'release' in state['completed']:
        allowed.update({str(path):mode for path,data,mode in worker.service_artifacts(worker.source_inputs(), state=future, layout=layout_for(desired,layout))})
    seen = set()
    for change in intent['changes']:
        if (set(change) != {'path','old','data','mode'} or change['path'] in seen or allowed.get(change['path']) != change['mode']
                or not re.fullmatch('[0-9a-f]{64}',change['old']) or not isinstance(change['data'],str) or len(change['data']) > 2*1024*1024):
            raise Refusal('Configuration intent exceeds owned rendering targets.')
        seen.add(change['path'])
        path, data, mode = Path(change['path']), bytes.fromhex(change['data']), change['mode']
        current = read_file(path, max(len(data), 16384), protected=True, mode=mode)
        expected = digest(data)
        if digest(current) == expected:
            continue  # Exact publication outcome proved; no stateful replay.
        if digest(current) != change['old']:
            raise Refusal('Configuration publication outcome differs from old/desired bytes; preserve partial state.')
        temporary = path.with_name(path.name+'.settings-next')
        if temporary.exists() or temporary.is_symlink():
            if read_file(temporary, max(len(data), 16384), protected=True, mode=mode) != data:
                raise Refusal('Configuration staging differs from exact rendering; no blind retry.')
        else:
            new_file(temporary, data, mode)
        if read_file(path, max(len(data), 16384), protected=True, mode=mode) != current:
            raise Refusal('Owned configuration changed before publication.')
        os.replace(temporary, path)
        sync_directory(path.parent)
    for change in intent['changes']:
        if change['path'] in state['artifacts']:
            state['artifacts'][change['path']] = dict(sha256=digest(bytes.fromhex(change['data'])), mode=change['mode'])
    if 'services' in state['completed'] or state['pending'] == 'services':
        known_units = [Path(raw).name for raw in state['artifacts'] if Path(raw).parent == layout.units]
        if known_units:
            state['settings_reload_old'] = intent['old']
            state['settings_reload_old_units'] = known_units
            state['settings_reload_attempted'] = False
    state['settings'] = desired
    state['postgres_port'] = desired['ports']['postgres']
    state['configuration_intent'] = None
    save_state(layout, state)
    worker.layout = layout_for(desired, layout)


def runtime_layout(state_root):
    if state_root is None:
        return LAYOUT
    from .install import load_state
    from dataclasses import replace
    anchor = Path(state_root)
    trusted_parents(anchor)
    # During incomplete installation the state/control root remains the anchor.
    state = load_state(replace(LAYOUT, state=anchor))
    if state.get('schema')==1 and anchor==LAYOUT.state:
        return LAYOUT
    if 'settings' not in state or state['settings']['paths']['state'] != str(anchor):
        raise Refusal('CLI state root does not match the authenticated settings snapshot.')
    return layout_for(state['settings'])


def endpoint_inventory(probe, state):
    """Read-only findings. Admission still repeats at the actual start boundary."""
    ports = selected(state)['ports']
    findings = []
    for line in probe.run(['ss','-H','-ltn']).splitlines():
        fields=line.split()
        if len(fields) < 5:
            raise Refusal('Listener inventory is malformed; no endpoint absence inferred.')
        try:
            address, number=fields[3].rsplit(':',1)
            number=int(number)
        except ValueError:
            raise Refusal('Listener inventory is malformed; no endpoint absence inferred.') from None
        for component in ('web','backend','postgres'):
            if number == ports[component]:
                findings.append(component+' selected endpoint '+str(number)+' already has a listener; ownership/readiness must be proved before activation.')
    return findings
