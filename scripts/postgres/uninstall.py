"""A7's bounded lifecycle boundary. Ordinary uninstall never removes volumes.

Explicit purge_* helpers only inventory/describe dedicated volume removal;
the Purge orchestrator owns authorization, locks, durable effects and results.

Called only by the NUL orchestrator under craftcore-install.v1 and instance_lock.
No I/O on import; inventory takes a read-only command adapter, never A7 status.
"""
from __future__ import annotations
import json
import re
from . import provision as pg

CID = re.compile('[0-9a-f]{64}')


def document(docker, args):
    raw = docker.run(args)
    if len(raw.encode()) > 4 * 1024 * 1024:
        raise pg.Refusal('Uninstall Docker evidence exceeds bounds.')
    def unique(pairs):
        value = {}
        for k, v in pairs:
            if k in value:
                raise pg.Refusal('Duplicate Docker evidence key.')
            value[k] = v
        return value
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError):
        raise pg.Refusal('Invalid uninstall Docker evidence.') from None


def inventory(values, docker):
    if values['CRAFTCORE_PG_PROFILE'] != 'installation':
        raise pg.Refusal('Native uninstall requires the dedicated installation profile.')
    snapshot = docker.snapshot()
    pg.check_resources(values, snapshot, None, port_probe=lambda port: None)
    context = document(docker, ['context', 'inspect', 'default'])
    daemon = document(docker, ['info', '--format', '{"id":{{json .ID}},"root":{{json .DockerRootDir}}}'])
    try:
        endpoint = context[0]['Endpoints']['docker']['Host']
        if (len(context) != 1 or context[0]['Name'] != 'default'
                or endpoint not in {'unix:///var/run/docker.sock', 'unix:///run/docker.sock'}
                or set(daemon) != {'id', 'root'} or not isinstance(daemon['id'], str)
                or not daemon['id'] or not isinstance(daemon['root'], str) or not daemon['root'].startswith('/')):
            raise ValueError()
    except (KeyError, IndexError, TypeError, ValueError):
        raise pg.Refusal('Unverified Docker daemon/context; no switching or adoption.') from None
    result = dict(daemon=daemon, endpoint=endpoint, container=None, network=None, volume=None)
    names = dict(container=values['CRAFTCORE_PG_PROJECT'] + '-postgres-1',
                 network=values['CRAFTCORE_PG_NETWORK'], volume=values['CRAFTCORE_PG_VOLUME'])
    formats = {
        'container': '{"id":{{json .Id}},"image_id":{{json .Image}},"pid":{{.State.Pid}},"running":{{.State.Running}},"restarting":{{.State.Restarting}},"paused":{{.State.Paused}},"dead":{{.State.Dead}},"auto_remove":{{.HostConfig.AutoRemove}},"privileged":{{.HostConfig.Privileged}},"pid_mode":{{json .HostConfig.PidMode}},"network_mode":{{json .HostConfig.NetworkMode}},"tasks":{{json .State.Status}}}',
        'network': '{"id":{{json .Id}},"attachments":{{json .Containers}},"internal":{{.Internal}},"ingress":{{.Ingress}}}',
        'volume': '{"name":{{json .Name}},"mountpoint":{{json .Mountpoint}},"created":{{json .CreatedAt}}}',
    }
    for kind, name in names.items():
        found = [item for item in snapshot[kind] if item['Name'].lstrip('/') == name]
        if not found:
            continue
        if len(found) != 1:
            raise pg.Refusal('Ambiguous dedicated runtime identity.')
        extra = document(docker, [kind, 'inspect', '--format', formats[kind], name])
        if kind in {'container', 'network'} and not CID.fullmatch(extra.get('id', '')):
            raise pg.Refusal('Full immutable Docker resource ID is required.')
        if kind == 'container':
            if (not CID.fullmatch(extra.get('image_id', '').removeprefix('sha256:'))
                    or any(extra.get(key) is not False for key in ('auto_remove', 'privileged', 'restarting', 'paused', 'dead'))
                    or extra.get('pid_mode') != '' or extra.get('network_mode') != values['CRAFTCORE_PG_NETWORK']
                    or type(extra.get('pid')) is not int or type(extra.get('running')) is not bool):
                raise pg.Refusal('Unsupported dedicated PostgreSQL execution/security contract.')
        if kind == 'network':
            if (not isinstance(extra.get('attachments'), (dict, type(None)))
                    or extra.get('internal') is not False or extra.get('ingress') is not False):
                raise pg.Refusal('Unverifiable dedicated network contract.')
        result[kind] = dict(contract=found[0], identity=extra)
    network, container = result['network'], result['container']
    if network:
        attachments = network['identity']['attachments'] or {}
        allowed = {container['identity']['id']} if container else set()
        if set(attachments) - allowed:
            raise pg.Refusal('Foreign network attachment; no runtime removal.')
    if not result['volume']:
        raise pg.Refusal('Persistent PostgreSQL volume is unavailable; no removal.')
    mountpoint = result['volume']['identity'].get('mountpoint')
    claimed = result['volume']['contract'].get('Mountpoint')
    if claimed is not None and claimed != mountpoint:
        raise pg.Refusal('PostgreSQL volume mountpoint evidence disagrees.')
    pg.storage_consumers(values, snapshot, mountpoint)
    return result


def stable(observed):
    """Runtime counters/states are observations; ownership/config/IDs are binding."""
    import copy
    value = copy.deepcopy(observed)
    if value['container']:
        value['container']['contract']['Networks'] = {k: {} for k in value['container']['contract']['Networks']}
        for key in ('State', 'Health'):
            value['container']['contract'].pop(key, None)
        for key in ('pid', 'running', 'tasks'):
            value['container']['identity'].pop(key, None)
    if value['network']:
        value['network']['identity'].pop('attachments', None)
    return value


def validate_progress(original, current, completed):
    # Missing resources are allowed only after durable step intent/result has
    # established the original ID's postcondition. New objects by old names fail.
    expected = stable(original)
    for kind in ('container', 'network'):
        if kind in completed:
            expected[kind] = None
    if stable(current) != expected:
        raise pg.Refusal('PostgreSQL ownership/daemon/config drift; stop without broad cleanup.')


def command(kind, original):
    if kind == 'stop-container':
        return ['container', 'stop', '--time', '30', original['container']['identity']['id']]
    if kind == 'remove-container':
        return ['container', 'rm', original['container']['identity']['id']]
    if kind == 'remove-network':
        return ['network', 'rm', original['network']['identity']['id']]
    raise pg.Refusal('Unapproved A7 removal operation.')


def stopped(current):
    item = current['container']
    return bool(item and item['contract']['State'] in {'created', 'exited'} and
                item['identity']['pid'] == 0 and item['identity']['running'] is False)


def purge_inventory(values, docker):
    """Read-only post-U1 inventory; absence is an observation, never an effect proof.

    Docker local volumes have no immutable API ID. Bind daemon, full inspect,
    CreatedAt, storage inode and mount relationships; callers also need durable
    command settlement to attribute absence to their exact removal.
    """
    from craftcore_cli import nul_files as fs
    first = docker.snapshot()
    pg.check_resources(values, first, None, port_probe=lambda port: None)
    own_container = values['CRAFTCORE_PG_PROJECT'] + '-postgres-1'
    if (any(c['Name'].lstrip('/') == own_container for c in first['container'])
            or any(n['Name'] == values['CRAFTCORE_PG_NETWORK'] for n in first['network'])):
        raise pg.Refusal('Dedicated runtime reappeared after Uninstall; Purge cannot stop or remove it.')
    context = document(docker, ['context', 'inspect', 'default'])
    daemon = document(docker, ['info', '--format', '{"id":{{json .ID}},"root":{{json .DockerRootDir}}}'])
    if (len(context) != 1 or context[0].get('Name') != 'default'
            or context[0].get('Endpoints', {}).get('docker', {}).get('Host') not in
               {'unix:///var/run/docker.sock', 'unix:///run/docker.sock'}
            or set(daemon) != {'id', 'root'} or not isinstance(daemon['id'], str) or not daemon['id']
            or not isinstance(daemon['root'], str) or not daemon['root'].startswith('/')):
        raise pg.Refusal('Unverified Purge Docker daemon/context.')
    endpoint = context[0]['Endpoints']['docker']['Host']
    matches = [v for v in first['volume'] if v['Name'] == values['CRAFTCORE_PG_VOLUME']]
    volume = None
    if matches:
        if len(matches) != 1:
            raise pg.Refusal('Ambiguous Purge volume.')
        extra = document(docker, ['volume', 'inspect', '--format',
            '{"name":{{json .Name}},"mountpoint":{{json .Mountpoint}},"created":{{json .CreatedAt}}}',
            values['CRAFTCORE_PG_VOLUME']])
        if (extra.get('name') != values['CRAFTCORE_PG_VOLUME'] or not extra.get('created')
                or extra.get('mountpoint') != matches[0].get('Mountpoint')):
            raise pg.Refusal('Purge volume identity evidence disagrees.')
        path = fs.canonical(extra['mountpoint'])
        fs.no_mount(path)
        fs.trusted_parents(path)
        identity = fs.inspect(path, content=False)
        if identity['type'] != 'directory' or identity['mode'] & 0o022:
            raise pg.Refusal('Unverified local volume storage ownership.')
        # U1/A7 at 54e7a44 proves Docker volume ownership with the authenticated
        # owner token/instance/Compose contract, not PGDATA's Unix UID. Preserve
        # ALL those check_resources/storage_consumers checks above and below.
        # For a non-root PGDATA owner, additionally require stopped PostgreSQL16
        # layout markers with exact matching UID/GID and protected modes. Never
        # accept an arbitrary user-owned directory merely by its mode/name.
        markers = {}
        if identity['uid'] != 0 or identity['gid'] != 0:
            from craftcore_cli.common import read_file
            for name in ('PG_VERSION', 'global/pg_control'):
                marker = path/name
                fs.no_mount(marker)
                # global/ is PG-owned: parent_fd pins no-follow ancestry;
                # trusted_parents(path) already proves Docker's root-owned
                # volume container ancestry. Do not require PG's global/ UID0.
                record = fs.inspect(marker)
                if (record['type'] != 'file' or record['uid'] != identity['uid']
                        or record['gid'] != identity['gid'] or record['mode'] != 0o600):
                    raise pg.Refusal('PostgreSQL storage owner/layout proof failed.')
                markers[name] = record
            if read_file(path/'PG_VERSION', 16) != b'16\n':
                raise pg.Refusal('Dedicated PostgreSQL storage version is unverified.')
        pg.storage_consumers(values, first, str(path))
        volume = dict(contract=matches[0], identity=extra, storage=identity, storage_markers=markers,
                      mounts=fs.mount_identity(path))
    second = docker.snapshot()
    pg.check_resources(values, second, None, port_probe=lambda port: None)
    if first != second:
        raise pg.Refusal('Docker inventory changed during Purge inspection.')
    if (document(docker, ['context', 'inspect', 'default']) != context
            or document(docker, ['info', '--format', '{"id":{{json .ID}},"root":{{json .DockerRootDir}}}']) != daemon):
        raise pg.Refusal('Docker daemon/context changed during Purge inspection.')
    if volume:
        second_identity = document(docker, ['volume', 'inspect', '--format',
            '{"name":{{json .Name}},"mountpoint":{{json .Mountpoint}},"created":{{json .CreatedAt}}}',
            values['CRAFTCORE_PG_VOLUME']])
        if second_identity != extra:
            raise pg.Refusal('Volume was replaced during Purge inspection.')
        pg.storage_consumers(values, second, volume['identity']['mountpoint'])
        if (fs.inspect(path, content=False) != identity or fs.mount_identity(path) != volume['mounts']):
            raise pg.Refusal('Volume path/mount identity changed during inspection.')
        if any(fs.inspect(path/name) != record for name, record in volume['storage_markers'].items()):
            raise pg.Refusal('PostgreSQL storage ownership/layout changed during inspection.')
    return dict(daemon=daemon, endpoint=endpoint, volume=volume, container=None, network=None)


def purge_command(original):
    """Never used by ordinary Uninstall. No force, volume flags or SQL."""
    return ['volume', 'rm', original['volume']['identity']['name']]
