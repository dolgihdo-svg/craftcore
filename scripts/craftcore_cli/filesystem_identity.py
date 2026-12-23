"""Bounded ext4 receipt identities; legacy authorization never rewrites source state."""
from .common import CONTROL_STATE_LIMIT
from .common import release_path
from pathlib import Path
import os
import re
import stat
from .common import Refusal, Probe, digest, parse_json, read_file, secure


def _observe(paths, probe=None):
    """One whole-filesystem mapping, with no substituted or nested managed mounts."""
    from postgres.provision import mount_table, mountinfo_text, relevant_mounts
    probe = probe or Probe()
    paths = sorted(set(map(Path, paths)))
    if not paths:
        raise Refusal('Filesystem receipt set is empty.')
    before = mountinfo_text()
    table = mount_table(before)
    selected = []
    records = {}
    for p in paths:
        st = secure(p, directory=True)
        if p.resolve() != p:
            raise Refusal('Filesystem receipt path is not canonical.')
        mounts = relevant_mounts(p, table)
        if len(mounts) != 1:
            raise Refusal('Nested or stacked managed filesystem mount is unsupported.')
        m = mounts[0]
        if m[1] != Path('/') or m.filesystem != 'ext4':
            raise Refusal('Stable receipts require a whole ext4 filesystem.')
        device = f'{os.major(st.st_dev)}:{os.minor(st.st_dev)}'
        if m[0] != device:
            raise Refusal('Filesystem receipt device mapping changed.')
        selected.append(m)
        records[str(p)] = dict(device=st.st_dev, inode=st.st_ino,
                              uid=st.st_uid, gid=st.st_gid, mode=stat.S_IMODE(st.st_mode))
    devices = {m[0] for m in selected}
    if len(devices) != 1 or len({m.ident for m in selected}) != 1:
        raise Refusal('Receipt identity spans multiple filesystem mappings.')
    value = parse_json(probe.run(['findmnt', '--json', '--target', paths[0],
        '--output', 'TARGET,FSTYPE,UUID,MAJ:MIN,FSROOT']))
    rows = value.get('filesystems', [])
    if len(rows) != 1:
        raise Refusal('Filesystem UUID observation is ambiguous.')
    row = rows[0]
    uuid = row.get('uuid')
    if (not isinstance(uuid, str) or not re.fullmatch('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', uuid)
            or row.get('fstype') != 'ext4' or row.get('maj:min') != next(iter(devices))
            or row.get('fsroot') != '/' or row.get('target') != str(selected[0][2])):
        raise Refusal('Filesystem UUID does not match the observed whole ext4 mapping.')
    after = mount_table(mountinfo_text())
    for p, original in zip(paths, selected):
        current = relevant_mounts(p, after)
        st = secure(p, directory=True)
        saved = records[str(p)]
        if (len(current) != 1 or current[0] != original or current[0].ident != original.ident
                or any(getattr(st, 'st_'+k) != saved[v] for k,v in (('dev','device'),('ino','inode'),('uid','uid'),('gid','gid')))
                or stat.S_IMODE(st.st_mode) != saved['mode']):
            raise Refusal('Relevant directory or mount identity changed during observation.')
    return dict(uuid=uuid, mountpoint=str(selected[0][2]), directories=records)


def observe(paths, probe=None):
    from postgres.provision import Refusal as StorageRefusal
    try:
        return _observe(paths, probe)
    except (StorageRefusal, KeyError, TypeError, ValueError, OSError):
        raise Refusal('Filesystem identity observation is incomplete or unsafe.') from None


def observe_directories(paths, probe=None):
    """Per-filesystem ext4 identity; device numbers belong to this observation."""
    result = {}
    for raw in sorted(map(str, paths)):
        path = Path(raw)
        observation = observe([path], probe)
        result[raw] = dict(observation['directories'][raw], uuid=observation['uuid'],
                          mountpoint=observation['mountpoint'],
                          relative=str(path.relative_to(observation['mountpoint'])))
    for raw, saved in result.items():
        again = observe([Path(raw)], probe)
        if (again['uuid'] != saved['uuid'] or again['mountpoint'] != saved['mountpoint']
                or any(again['directories'][raw][k] != saved[k]
                       for k in ('device', 'inode', 'uid', 'gid', 'mode'))):
            raise Refusal('Directory or filesystem changed during per-filesystem observation.')
    return dict(format='craftcore-ext4-directories-v2', directories=result)


def verify_directories(state, probe=None):
    stable = state['directory_filesystem_identity']
    receipts = state.get('directory_receipts', {})
    if set(stable) != {'format', 'directories'} or set(stable['directories']) != set(receipts):
        raise Refusal('Incomplete per-filesystem identity.')
    observed = observe_directories(receipts, probe)
    for raw, current in observed['directories'].items():
        saved = stable['directories'][raw]
        identity = receipts[raw]
        if (set(saved) != set(current) or type(identity) is not list or len(identity) != 2
                or any(type(n) is not int or n < 0 for n in identity)
                or current['inode'] != identity[1]
                or any(saved[k] != current[k] for k in current if k != 'device')):
            raise Refusal('Persistent filesystem location, inode, owner or permissions changed.')
    return observed


def verify(state, proof=None, probe=None):
    receipts = state.get('directory_receipts', {})
    stable = state.get('directory_filesystem_identity')
    if stable is None and proof is None:
        return False  # Caller retains the original strict dev/inode predicate.
    if isinstance(stable, dict) and stable.get('format') == 'craftcore-ext4-directories-v2':
        return verify_directories(state, probe)
    observed = observe(receipts, probe)
    if stable is not None:
        if (set(stable) != {'uuid', 'mountpoint', 'directories'} or observed['uuid'] != stable['uuid']
                or observed['mountpoint'] != stable['mountpoint'] or set(stable['directories']) != set(receipts)):
            raise Refusal('Stable directory filesystem identity differs.')
        expected = stable
    else:
        if any(proof[k] != state[k] for k in ('archive_sha256','inputs_sha256')):
            raise Refusal('Filesystem authorization is bound to another source.')
        expected = proof['observation']
        if receipts != proof['receipts'] or observed != expected:
            raise Refusal('Operator-attested directory identity differs.')
    for raw, identity in receipts.items():
        current, saved = observed['directories'][raw], expected['directories'][raw]
        if (type(identity) is not list or len(identity) != 2
                or any(type(n) is not int or n < 0 for n in identity)
                or current['inode'] != identity[1]
                or any(current[k] != saved[k] for k in ('inode', 'uid', 'gid', 'mode'))):
            raise Refusal('Directory inode, owner or mode differs from its receipt.')
    return observed


def authorize(path, layout, state, probe=None):
    """Read an explicit operator attestation bound to exact pre-effect source bytes."""
    if (state.get('directory_filesystem_identity') is not None or state.get('phase') != 'installed'
            or any(state.get(k) is not None for k in ('pending','command_guard','directory_intent','configuration_intent','settings_reload_old'))):
        raise Refusal('Filesystem attestation requires a settled legacy installation.')
    value = parse_json(read_file(path, protected=True, mode=0o600))
    keys = {'format','state_sha256','archive_sha256','inputs_sha256','receipts','observation'}
    if (not isinstance(value,dict) or set(value) != keys or value['format'] != 'craftcore-filesystem-attestation-v1'
            or value['state_sha256'] != digest(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True,mode=0o600))
            or any(value[k] != state[k] for k in ('archive_sha256','inputs_sha256'))
            or value['receipts'] != state.get('directory_receipts')):
        raise Refusal('Filesystem attestation does not match the exact installed source state.')
    from .install import DIRECTORIES
    release = release_path(layout, state)
    required = {str(p) for p in (layout.root, layout.config, layout.backups, layout.root/'releases', release, layout.config/'install-logs', *(layout.state/n for n in (*DIRECTORIES, 'telegram-mtproto', 'upgrade', 'lifecycle')))}
    receipts = value['receipts']
    if set(receipts) != required:
        raise Refusal('Filesystem attestation must cover the complete managed directory set.')
    if (not receipts or any(type(v) is not list or len(v)!=2 or any(type(n) is not int or n<0 for n in v) for v in receipts.values())
            or len({v[0] for v in receipts.values()}) != 1):
        raise Refusal('Legacy receipt devices are incomplete or inconsistent.')
    verify(state, value, probe)
    return value


def upgrade_state(state, proof, probe=None):
    """Called only for the normal target-state publication; source remains untouched."""
    if proof is None:
        return state
    observed = verify(state, proof, probe)
    return dict(state, directory_receipts={p:[v['device'],v['inode']] for p,v in observed['directories'].items()},
                directory_filesystem_identity=observed)


def prospective(paths, probe=None):
    """Prove absent destination mappings without capturing unrelated parent mounts."""
    from .common import trusted_parents
    from postgres.provision import mount_table, mountinfo_text, relevant_mounts
    probe=probe or Probe()
    result={}
    for path in sorted(set(map(Path,paths))):
        trusted_parents(path)
        if path.exists() or path.is_symlink():
            raise Refusal('Prospective filesystem destination is occupied.')
        parent=path.parent
        before=parent.lstat()
        table=mount_table(mountinfo_text())
        mounts=relevant_mounts(path,table)
        if len(mounts)!=1 or mounts[0][1]!=Path('/') or mounts[0].filesystem!='ext4':
            raise Refusal('Prospective destination requires a plain ext4 filesystem without nested mounts.')
        mapping=mounts[0]
        device=f'{os.major(before.st_dev)}:{os.minor(before.st_dev)}'
        value=parse_json(probe.run(['findmnt','--json','--target',parent,'--output','TARGET,FSTYPE,UUID,MAJ:MIN,FSROOT']))
        rows=value.get('filesystems',[])
        if len(rows)!=1:raise Refusal('Prospective filesystem observation is ambiguous.')
        row=rows[0]
        uuid=row.get('uuid')
        if (not isinstance(uuid,str) or not re.fullmatch('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',uuid)
                or row.get('fstype')!='ext4' or row.get('fsroot')!='/' or row.get('maj:min')!=device
                or mapping[0]!=device or row.get('target')!=str(mapping[2])):
            raise Refusal('Prospective ext4 UUID/device mapping is unverified.')
        after=parent.lstat()
        repeated=relevant_mounts(path,mount_table(mountinfo_text()))
        if ((before.st_dev,before.st_ino,before.st_uid,before.st_gid,before.st_mode)!=(after.st_dev,after.st_ino,after.st_uid,after.st_gid,after.st_mode)
                or repeated!=mounts or repeated[0].ident!=mapping.ident or path.exists() or path.is_symlink()):
            raise Refusal('Prospective parent/destination mount changed before claim.')
        result[str(path)]=dict(uuid=uuid,mountpoint=str(mapping[2]),relative=str(path.relative_to(mapping[2])))
    return result


def collect_legacy(layout, state, probe=None, *, acknowledge_device_change=False):
    """Software-generated, source-bound observation; never invent a historical UUID."""
    if state.get('directory_filesystem_identity') is not None:
        verify(state,probe=probe)
        return None
    if state.get('phase')!='installed' or any(state.get(k) is not None for k in
            ('pending','command_guard','directory_intent','configuration_intent','settings_reload_old')):
        raise Refusal('Automatic legacy conversion requires settled installation metadata.')
    from .install import DIRECTORIES
    release=release_path(layout, state)
    modes={str(p):mode for p,mode in [(layout.root,0o755),(layout.root/'releases',0o755),(release,0o755),
        (layout.config,0o700),(layout.backups,0o700),(layout.config/'install-logs',0o700),
        *((layout.state/n,0o700) for n in (*DIRECTORIES,'telegram-mtproto','upgrade','lifecycle'))]}
    receipts=state.get('directory_receipts',{})
    if set(receipts)!=set(modes) or len({v[0] for v in receipts.values()})!=1:
        raise Refusal('Legacy receipts do not cover one complete supported managed filesystem.')
    observation=observe(receipts,probe)
    changed=False
    for raw,identity in receipts.items():
        current=observation['directories'][raw]
        if (type(identity) is not list or len(identity)!=2 or current['inode']!=identity[1]
                or current['uid'] or current['gid'] or current['mode']!=modes[raw]):
            raise Refusal('Legacy directory inode, owner, mode or complete managed relationship differs.')
        changed |= current['device']!=identity[0]
    if changed and not acknowledge_device_change:
        raise Refusal('Historical filesystem device number changed; inode/ownership and whole-ext4 mapping match. '
            'Confirm this current installation/filesystem with --acknowledge-current-filesystem; no historical UUID is asserted.')
    return dict(format='craftcore-filesystem-attestation-v1',state_sha256=digest(read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True,mode=0o600)),
        archive_sha256=state['archive_sha256'],inputs_sha256=state['inputs_sha256'],receipts=receipts,observation=observation)
