"""Exact systemd, ingress and process evidence for the two NUL profiles."""
from __future__ import annotations
import os
from pathlib import Path
import re
import shlex
from .common import Refusal, read_file, digest, secure
from . import doctor
from . import nul_files as fs

STATIC = ('Id', 'Names', 'FragmentPath', 'SourcePath', 'DropInPaths', 'Transient', 'User', 'Group',
          'WorkingDirectory', 'RootDirectory', 'RootImage', 'EnvironmentFiles', 'LoadCredential',
          'ExecStart', 'ExecStartPre', 'ExecStop', 'ExecStopPost', 'ExecReload', 'KillMode',
          'PIDFile', 'Restart', 'RefuseManualStop', 'StopWhenUnneeded', 'OnFailure', 'OnSuccess',
          'FailureAction', 'SuccessAction', 'StartLimitAction', 'BindsTo', 'PartOf',
          'PropagatesStopTo', 'StopPropagatedFrom', 'Triggers', 'TriggeredBy', 'RequiredBy', 'WantedBy',
          'Requires', 'Wants', 'After', 'DefaultDependencies', 'Slice', 'RequiresMountsFor')
DYNAMIC = ('LoadState', 'ActiveState', 'SubState', 'MainPID', 'ControlPID', 'ControlGroup',
           'NeedDaemonReload', 'UnitFileState', 'Job')


def show(probe, name):
    raw = probe.run(['systemctl', 'show', *('--property=' + k for k in (*STATIC, *DYNAMIC)), '--', name])
    result = {}
    for line in raw.splitlines():
        key, value = line.split('=', 1)
        if key in result:
            raise Refusal('Ambiguous systemd evidence.')
        result[key] = value
    if set(result) != set(STATIC + DYNAMIC):
        raise Refusal('Incomplete systemd evidence.')
    return result


def exec_matches(value, commands):
    expected = []
    for command in commands:
        ignored = command.startswith('-')
        words = shlex.split(command[1:] if ignored else command)
        expected.append((words[0], ' '.join(words), 'yes' if ignored else 'no'))
    matches = list(re.finditer(r'\{ path=([^;{}]+) ; argv\[\]=(.*?) ; ignore_errors=(no|yes) ; [^{}]*\}', value))
    if ' '.join(m[0] for m in matches) != value.strip() or [m.groups() for m in matches] != expected:
        raise Refusal('Effective systemd command differs from verified source.')


def check_unit(name, data, state, owned, fragment, dropins='', probe=None):
    directives = doctor.unit_directives(data)
    expected = dict(Id=name, Names=name, FragmentPath=str(fragment), SourcePath='',
        DropInPaths=dropins, Transient='no', User=directives.get('User', [''])[0], Group='',
        WorkingDirectory=directives.get('WorkingDirectory', [''])[0], RootDirectory='', RootImage='',
        EnvironmentFiles=' '.join(v + ' (ignore_errors=no)' for v in directives.get('EnvironmentFile', [])),
        LoadCredential=' '.join(directives.get('LoadCredential', [])),
        KillMode=directives.get('KillMode', ['control-group'])[0],
        PIDFile=directives.get('PIDFile', [''])[0], Restart=directives.get('Restart', ['no'])[0], RefuseManualStop='no', StopWhenUnneeded='no',
        OnFailure='', OnSuccess='', FailureAction='none', SuccessAction='none', StartLimitAction='none',
        BindsTo='', PartOf='', PropagatesStopTo='', StopPropagatedFrom='', Triggers='', TriggeredBy='')
    if any(state[k] != v for k, v in expected.items()):
        raise Refusal('Effective unit identity/security/activation differs from supported contract.')
    for key in ('RequiredBy', 'WantedBy'):
        if set(state[key].split()) - set(owned) - {'multi-user.target'}:
            raise Refusal('Foreign systemd consumer; no shared shutdown permitted.')
    for key in ('ExecStart', 'ExecStartPre', 'ExecStop', 'ExecStopPost', 'ExecReload'):
        exec_matches(state[key], directives.get(key, []))
    stable_state(state)
    if probe is not None:
        doctor.service_dependencies(name, directives, state, probe)


def stable_state(state):
    if (state['LoadState'] != 'loaded' or state['NeedDaemonReload'] != 'no'
            or state['ActiveState'] not in {'active', 'inactive', 'failed'}
            or not state['MainPID'].isdigit() or not state['ControlPID'].isdigit()
            or state['ControlPID'] != '0' or state['Job'] not in ('', '0')
            or state['UnitFileState'] not in {'enabled', 'disabled', 'static'}):
        raise Refusal('Unsettled or unknown systemd state; inspect manager jobs before retry.')


def cgroup_pids(name, state):
    group = state['ControlGroup']
    if not group:
        if state['ActiveState'] == 'active':
            raise Refusal('Active unit has no visible cgroup.')
        return set()
    if group != '/system.slice/' + name:
        raise Refusal('Unexpected service cgroup.')
    base = Path('/sys/fs/cgroup') / group[1:]
    pids = set()
    if base.exists():
        for file in base.rglob('cgroup.procs'):
            secure(file.parent, directory=True)
            pids.update(int(x) for x in file.read_text().split())
    if state['ActiveState'] != 'active' and pids:
        raise Refusal('Stopped unit has surviving cgroup processes.')
    if state['ActiveState'] == 'active' and int(state['MainPID']) not in pids and state['SubState'] != 'exited':
        raise Refusal('Main process/cgroup identity disagrees.')
    if name not in {'craftcore-web.service', 'nginx.service'} and pids - {int(state['MainPID'])}:
        raise Refusal('Application descendants/workers remain; finish them explicitly, not by uninstall.')
    return pids


def processes(layout, states, *, stopped=False):
    ignored = {os.getpid()}
    for name, state in states.items():
        members = cgroup_pids(name, state)
        if stopped and members:
            raise Refusal('Application process remains after shutdown.')
        ignored.update(members)
    # The approved maintenance executor and its ancestors are allowed only when
    # they run outside the removable release; no other process gets an exemption.
    parent = os.getppid()
    while parent > 1:
        proc = Path('/proc') / str(parent)
        try:
            exe = (proc / 'exe').readlink()
            cwd = (proc / 'cwd').readlink()
            if any(p == layout.root or layout.root in p.parents for p in (exe, cwd)):
                raise Refusal('Invoking process is inside the removable installation; change cwd and use offline maintenance tooling.')
            ignored.add(parent)
            fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
            parent = int(fields[1])
        except FileNotFoundError:
            break
    watched = (layout.root, layout.config, layout.state)
    markers = (str(layout.root).encode(), str(layout.config).encode(), str(layout.state_file).encode())
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit() or int(proc.name) in ignored:
            continue
        try:
            maps = (proc / 'maps').read_bytes()
            if not maps:
                continue
            env = (proc / 'environ').read_bytes()
            cmd = (proc / 'cmdline').read_bytes()
            paths = [(proc / 'cwd').readlink(), (proc / 'exe').readlink()]
            paths.extend(p.readlink() for p in (proc / 'fd').iterdir())
            if any(marker in env or marker in cmd for marker in markers):
                raise Refusal('Detached CraftCore process or external runtime consumer; finish it explicitly.')
            if any(any(p == root or root in p.parents for root in watched)
                   for p in paths if p.is_absolute()):
                raise Refusal('External process touches affected state; close its writer explicitly.')
            for line in maps.decode().splitlines():
                fields = line.split(None, 5)
                if len(fields) == 6 and fields[5].startswith('/'):
                    path = Path(fields[5].removesuffix(' (deleted)'))
                    if any(path == root or root in path.parents for root in watched):
                        raise Refusal('External mapped CraftCore file; process termination is unverified.')
        except (FileNotFoundError, ProcessLookupError):
            if proc.exists():
                raise Refusal('Process inventory raced; repeat read-only inventory.') from None
        except (PermissionError, UnicodeError):
            raise Refusal('Process visibility is incomplete; no destructive effect authorized.') from None


def registrations(layout, unit_names, definitions):
    """All load roots, drop-ins, aliases and activation links; no prefix removal."""
    activations, evidence = {}, {}
    targets = set(definitions)
    if 'nginx.service' in unit_names:
        targets.add(Path('/usr/lib/systemd/system/nginx.service'))
    roots = set(p.resolve() for p in doctor.unit_search_roots(layout) if p.exists())
    budget = 0
    markers = (str(layout.root).encode(), str(layout.config).encode(), str(layout.state_file).encode())
    for base in sorted(roots):
        for parent, dirs, files in os.walk(base, followlinks=False):
            if len(Path(parent).relative_to(base).parts) > 4:
                raise Refusal('Unsupported systemd load-root nesting.')
            for name in dirs + files:
                path = Path(parent) / name
                budget += 1
                if budget > 30000:
                    raise Refusal('Systemd inventory exceeds bounds.')
                if path.is_symlink():
                    target = path.resolve()
                    if target in targets:
                        if (path.parent.name != 'multi-user.target.wants' or path.name not in unit_names
                                or path.parent.parent != layout.units):
                            raise Refusal('Unknown activation/alias for CraftCore unit.')
                        rec = fs.inspect(path)
                        if rec['uid'] != 0 or rec['gid'] != 0:
                            raise Refusal('Untrusted activation link owner.')
                        activations[str(path)] = rec
                    elif any(str(layout.root) in str(target) or unit in str(target) for unit in unit_names):
                        raise Refusal('Unknown systemd link target or consumer.')
                elif path.is_file():
                    raw = read_file(path, 1024 * 1024)
                    if path in definitions:
                        if raw != definitions[path]:
                            raise Refusal('Unit definition drift.')
                        evidence[str(path)] = digest(raw)
                    elif any(marker in raw for marker in markers) or any(unit.encode() in raw for unit in unit_names):
                        # Packaged nginx's own metadata includes its own name.
                        if path == Path('/usr/lib/systemd/system/nginx.service') and 'nginx.service' in unit_names:
                            evidence[str(path)] = digest(raw)
                        else:
                            raise Refusal('Unowned unit, override or activation references this installation.')
    return activations, evidence


def contract(state):
    """Canonical effective settings without systemctl's embedded PID/timestamps."""
    result = {k: state[k] for k in STATIC}
    sets = {'Names', 'RequiredBy', 'WantedBy', 'Requires', 'Wants', 'After', 'BindsTo',
            'PartOf', 'PropagatesStopTo', 'StopPropagatedFrom', 'Triggers', 'TriggeredBy', 'OnFailure', 'OnSuccess', 'RequiresMountsFor'}
    for key, value in result.items():
        if key.startswith('Exec'):
            records = list(re.finditer(r'\{ path=([^;{}]+) ; argv\[\]=(.*?) ; ignore_errors=(no|yes) ; [^{}]*\}', value))
            if ' '.join(m[0] for m in records) != value.strip():
                raise Refusal('Unsupported effective command serialization.')
            result[key] = [list(m.groups()) for m in records]
        elif key in sets:
            words = value.split()
            if len(words) != len(set(words)):
                raise Refusal('Duplicate effective dependency/activation evidence.')
            result[key] = sorted(words)
    return result
