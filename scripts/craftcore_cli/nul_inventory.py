"""Single read-only planner for preview, adoption and ordinary uninstall."""
from __future__ import annotations
from .common import CONTROL_STATE_LIMIT
from .common import release_path
import os
from pathlib import Path
import re
import shutil
from .common import (LAYOUT, ENV, Probe, Refusal, digest, encoded, parse_json, read_file,
                     postgres_values, secure)
from .install import load_state, UNIT_NAMES
from .settings import render, selected
from . import nul_files as fs, nul_journal as journal, nul_profiles as profiles
from . import nul_services as services, nul_maintenance as maintenance

FORMAT = 'craftcore-uninstall-plan-v2'
POLICY = 'selective-preserve-v2'
SHARED_PATHS = ('/usr/bin/python3', '/usr/lib/python3', '/usr/local/lib', '/usr/bin/node',
                '/usr/bin/npm', '/usr/local/bin/qwen', '/etc/nginx', '/usr/sbin/nginx',
                '/usr/lib/systemd/system/nginx.service', '/opt/craftcore-tools')


def semantic(plan):
    value = {k: v for k, v in plan.items() if k not in
             {'plan_id', 'scope_id', 'observations', 'status', 'blockers'}}
    for key in ('residuals', 'containing_directories', 'preexisting_absent'):
        value[key] = [{k: v for k, v in item.items() if k not in {'reason', 'explanation'}} for item in value.get(key, [])]
    value['unknown'] = [{k: v for k, v in item.items() if k != 'reason'} for item in value.get('unknown', [])]
    return value


def fingerprint(plan, proofs=None):
    return digest(encoded(dict(plan=semantic(plan), protected_proofs=proofs or {})))


def finish(plan, proofs):
    for key in ('remove', 'preserve', 'shared', 'unknown', 'residuals', 'containing_directories', 'preexisting_absent'):
        plan[key].sort(key=lambda r: (r['type'], r['identity']))
    plan['blockers'] = sorted(set(plan['blockers']))
    value = semantic(plan)
    scope = {k: v for k, v in value.items() if k not in {'operation', 'prerequisites'}}
    plan['scope_id'] = digest(encoded(dict(scope=scope, protected_proofs=proofs)))
    plan['plan_id'] = fingerprint(plan, proofs)
    plan['status'] = 'blocked' if plan['blockers'] else 'planned'
    if len(encoded(plan)) > 64 * 1024 * 1024:
        raise Refusal('Native uninstall plan exceeds bounded format.')
    return plan


def resource(path, records, ownership, *, persistent=False):
    return dict(type='filesystem', identity=str(path), ownership=ownership,
                inventory=fs.semantic(records, persistent=persistent))


class Inventory:
    def __init__(self, layout=LAYOUT, probe=None):
        self.layout = layout
        self.probe = probe or Probe()
        self.private = {}

    def pg_adapter(self):
        from postgres import provision as pg
        docker = pg.Docker()
        docker.run = lambda args: self.probe.run(['docker', '--context', 'default', *args])
        return docker

    def infrastructure(self, state):
        from postgres import uninstall as a7
        _, values = postgres_values(self.layout, state['instance'], state['postgres_port'])
        self.values = values
        self.configuration(values)
        try:
            return a7.inventory(values, self.pg_adapter())
        except Exception as error:
            from postgres import provision as pg
            if isinstance(error, pg.Refusal):
                raise Refusal(pg.safe_reason(error)) from None
            raise

    def configuration(self, values):
        # Only the dependency and fixed-path contract is interpreted. Additional
        # user settings/credentials remain opaque preserved bytes.
        from postgres import provision as pg
        from .common import environment
        path = self.layout.config / 'backend.env'
        if fs.absent(path):
            return  # pre-existing absence is a reuse limitation, not a new key gate
        raw = read_file(path, protected=True, mode=0o400).decode()
        actual = {}
        for line in raw.splitlines():
            if not line or line.startswith('#'):
                continue
            if '=' not in line:
                raise Refusal('Unknown backend EnvironmentFile syntax; no dependency ownership inferred.')
            key, value = line.split('=', 1)
            if key in actual or not re.fullmatch('[A-Z][A-Z0-9_]*', key):
                raise Refusal('Unknown/duplicate backend environment identity.')
            actual[key] = value
        required = environment(self.layout, values)
        keys = ('DATABASE_URL', 'HOME', 'COMPOSE_PROJECT_NAME', 'COMPOSE_FILE',
                'CRAFTCORE_INSTALL_STATE_FILE', 'CRAFTCORE_SYSTEMD_UNIT_PREFIX',
                'CRAFTCORE_PRODUCT_ROOT', 'CRAFTCORE_AGENT_STATE_ROOT', 'ADC_PROJECTS_FILE', 'ADC_UPLOADS_DIR')
        if any(actual.get(k) != required[k] for k in keys):
            raise Refusal('External/shared DB or inconsistent runtime/state mapping is unsupported; dedicated ownership must be proven.')

    def writers(self, states, postgres, *, stopped=False):
        services.processes(self.layout, states, stopped=stopped)
        if postgres['container'] and postgres['container']['identity']['running']:
            from .nul_database import inspect
            return inspect(self.values)
        # No running DB means no DB client can perform effects; never start it
        # to inspect unavailable historical application work.
        return dict(database='stopped', limitation='historical-work-unverified; no replay authorized')

    def system(self, state, legacy):
        layout = self.layout
        if not legacy:
            from .doctor import services as modern_services
            modern_services(layout, state, self.probe, require_running=False, uninstall_inventory=True)
            definitions = {}
            templates = {}
            for name in UNIT_NAMES:
                template_path = release_path(layout, state)/'templates/systemd'/name
                template = read_file(template_path,protected=True,mode=0o644)
                proof = state['files'].get('templates/systemd/'+name)
                if proof != dict(sha256=digest(template),mode=0o644):
                    raise Refusal('Mandatory service template lacks unchanged source membership evidence.')
                templates['templates/systemd/'+name]=(0o644,template)
            if 'settings' in state:
                from .install import Installer
                from itertools import islice
                renderer=Installer(layout,self.probe);renderer.state=state
                expected={path:data for path,data,mode in islice(renderer.service_artifacts(templates),len(UNIT_NAMES))}
            else:
                expected={layout.units/name:data.replace(b'@INSTANCE@',state['instance'].encode()).replace(b'@PORT@',str(state['postgres_port']).encode())
                          for raw,(mode,data) in templates.items() for name in (Path(raw).name,)}
            for name in UNIT_NAMES:
                path=layout.units/name
                raw=read_file(path,protected=True,mode=0o644)
                if raw != expected[path]:
                    raise Refusal('Managed unit differs from confirmed source-derived definition.')
                definitions[path]=raw
            names = list(UNIT_NAMES)
        else:
            profiles.legacy_state(layout)  # Explicit refusal before probes or effects.
        states = {}
        for name in names:
            path = Path('/usr/lib/systemd/system/nginx.service') if name == 'nginx.service' else layout.units / name
            if name == 'nginx.service':
                data = merged_unit(read_file(path), definitions[layout.units / 'nginx.service.d/craftcore.conf'])
                dropins = str(layout.units / 'nginx.service.d/craftcore.conf')
            else:
                data, dropins = definitions[path], ''
            observed = services.show(self.probe, name)
            services.check_unit(name, data, observed, names, path, dropins, self.probe)
            states[name] = observed
        links, extra = services.registrations(layout, names, definitions)
        self.manager_idle(names)
        self.activation_scope(names)
        release = layout.current if legacy else release_path(layout, state)
        self.ingress(legacy, states, release=release)
        self.nginx_pid(legacy, states)
        return dict(states=states, definitions={str(p): data.hex() for p, data in definitions.items()},
                    activations=links, extra=extra)

    def activation_scope(self, names):
        loaded = self.probe.run(['systemctl', 'list-units', '--all', '--plain', '--no-legend', '--no-pager', 'craftcore-*'])
        for line in loaded.splitlines():
            if line.split()[0] not in names:
                raise Refusal('Unknown CraftCore scope/socket/timer/transient unit; mandatory deactivation is unverified.')

    def manager_idle(self, names):
        jobs = self.probe.run(['systemctl', 'list-jobs', '--no-legend', '--no-pager'])
        if any(name in line for name in names for line in jobs.splitlines()):
            raise Refusal('Relevant systemd manager job remains; no blind retry.')

    def ingress(self, legacy, states, *, release=None):
        layout = self.layout
        raw = read_file(layout.config / 'nginx.conf', protected=True, mode=0o400)
        if legacy:
            expected = ('user dolgi;\npid /run/craftcore-web.pid;\nerror_log /var/lib/craftcore/nginx-error.log;\nevents {}\n'
                'http { include /etc/nginx/mime.types; access_log /var/lib/craftcore/nginx-access.log; '
                'include /opt/craftcore/current/templates/nginx/web.conf; }\n').encode()
        else:
            expected = ('user www-data;\npid /run/craftcore-web/nginx.pid;\nerror_log stderr warn;\nevents {}\n'
                'http { include /etc/nginx/mime.types; access_log off;\n'
                'client_body_temp_path /run/craftcore-web/client-body;\n'
                'proxy_temp_path /run/craftcore-web/proxy;\n'
                'include /opt/craftcore/current/templates/nginx/web.conf; }\n').encode()
        if not legacy and load_state(layout).get('settings'):
            expected = render(expected, layout, load_state(layout)).replace(str(layout.current/'templates/nginx/web.conf').encode(), str(layout.config/'web.conf').encode())
        if raw != expected:
            raise Refusal('Unknown nginx include/listener closure; shared sites will not be modified.')
        secure(Path('/etc/nginx/mime.types'))
        native_state = load_state(layout) if not legacy else None
        web = read_file(layout.config/'web.conf' if native_state and 'settings' in native_state else (release or layout.current)/'templates/nginx/web.conf')
        endpoint = '127.0.0.1:' + str(selected(native_state)['ports']['web']) if native_state else '127.0.0.1:8080'
        if b'include ' in web or re.findall(rb'listen\s+([^;]+);', web) != [endpoint.encode()]:
            raise Refusal('Unsupported nginx vhost/listener/include closure.')
        ingress_name = 'nginx.service' if legacy else 'craftcore-web.service'
        pids = services.cgroup_pids(ingress_name, states[ingress_name])
        for pid in pids:
            proc = Path('/proc') / str(pid)
            if (proc / 'exe').readlink() != Path('/usr/sbin/nginx'):
                raise Refusal('Foreign process in nginx cgroup.')
            command = (proc / 'cmdline').read_bytes()
            if pid == int(states[ingress_name]['MainPID']):
                if str(layout.config/'nginx.conf').encode() not in command:
                    raise Refusal('nginx master is not using the exact dedicated config.')
            elif not command.startswith(b'nginx: worker process'):
                raise Refusal('Unknown nginx worker/consumer.')
        listeners = self.probe.run(['ss', '-H', '-ltnp'])
        for line in listeners.splitlines():
            involved = {int(p) for p in re.findall(r'pid=([0-9]+)', line)} & pids
            if involved and line.split()[3] != endpoint:
                raise Refusal('nginx process owns an unrelated listener; legacy/shared shutdown refused.')

    def nginx_pid(self, legacy, states):
        # The legacy ExecStop reads this PID file. A stale/substituted PID must
        # never let start-stop-daemon signal an unrelated system process.
        if not legacy or states['nginx.service']['ActiveState'] != 'active':
            return
        raw = read_file(Path('/run/craftcore-web.pid'), 32, protected=True).strip()
        if not raw.isdigit() or raw.decode() != states['nginx.service']['MainPID']:
            raise Refusal('Legacy nginx PID file does not match its proven cgroup master; no shutdown authorized.')

    def release_states(self, state, legacy):
        if legacy:
            return {'development': state}
        result = {release_path(self.layout, state).name: state}
        # Protected completed Upgrade evidence preserves every retained source
        # across multiple updates. Unknown historical trees never gain ownership.
        from .upgrade import operation_check
        operation_check(self.layout, uninstall_inventory=True)
        from .upgrade_compatibility import identity, load
        base = self.layout.state / 'upgrade'
        if base.exists():
            secure(base, directory=True, mode=0o700)
            for path in sorted(base.iterdir()):
                if not re.fullmatch('[0-9a-f]{32}', path.name):
                    continue
                secure(path, directory=True, mode=0o700)
                record = parse_json(read_file(path / 'operation.json', protected=True, mode=0o600))
                if record.get('stage') != 'completed' or record.get('kind') != 'upgrade':
                    continue
                previous = parse_json(read_file(path / 'source-state.json', CONTROL_STATE_LIMIT, protected=True, mode=0o600))
                if (record.get('id') != path.name or identity(previous) != record.get('source')
                        or digest(encoded(previous['files'])) != previous.get('inputs_sha256')):
                    raise Refusal('Retained release provenance conflicts with completed Upgrade evidence.')
                target = parse_json(read_file(path / 'target-identity.json', CONTROL_STATE_LIMIT, protected=True, mode=0o600))
                compatibility = read_file(path / 'compatibility.json', protected=True, mode=0o600)
                if identity(target) != record.get('target') or digest(compatibility) != record.get('compatibility_sha256'):
                    raise Refusal('Retained Upgrade source/target compatibility identity is damaged.')
                load(path / 'compatibility.json', path / 'SHA256SUMS', previous, target)
                target_state = parse_json(read_file(path / 'target-state.json', CONTROL_STATE_LIMIT, protected=True, mode=0o600))
                if (identity(target_state) != identity(target)
                        or digest(encoded(target_state['files'])) != target_state.get('inputs_sha256')):
                    raise Refusal('Retained target-state provenance conflicts with verified Upgrade target.')
                for candidate in (previous, target_state):
                    version = release_path(self.layout, candidate).name
                    if version in result and any(result[version].get(k) != candidate.get(k)
                            for k in ('release','archive_sha256','inputs_sha256','files')):
                        raise Refusal('Conflicting retained release source identities.')
                    result.setdefault(version, candidate)
        return result

    def application_inventory(self, state, mappings, plan, private):
        layout = self.layout
        mount_proof = fs.mount_identity(layout.root)
        tree = fs.observe(layout.root, content=False)
        if fs.mount_identity(layout.root) != mount_proof:
            raise Refusal('Application mount relationships changed during observation.')
        private['plan_proofs']['application_mounts'] = mount_proof
        releases = self.release_states(state, False)
        details = dict(residuals={}, containing_directories={}, preexisting_absent=[])
        private['residual_membership'] = {}
        for version, evidence in releases.items():
            release = layout.root / 'releases' / version
            relative = release.relative_to(layout.root)
            opaque = any(tree.get('' if str(p) == '.' else str(p), {}).get('boundary')
                         or tree.get('' if str(p) == '.' else str(p), {}).get('type', 'directory') != 'directory'
                         for p in (relative, *relative.parents))
            if opaque:
                if version == release_path(layout, state).name:
                    raise Refusal('Mandatory runtime source ancestry is opaque; affected shutdown proof is unavailable.')
                continue
            found = {}
            removable, retained = profiles.classify_release(release, evidence,
                preserve=[m['path'] for m in mappings], layout=layout,
                membership_proofs=private['plan_proofs'], details=found)
            private['files'].update(removable)
            details['residuals'].update(found['residuals'])
            private['residual_membership'].update(found['residual_membership'])
            details['containing_directories'].update(found['containing_directories'])
            details['preexisting_absent'].extend(found['preexisting_absent'])
            retained_roots = [p for p in retained if str(Path(p).parent) not in retained]
            for raw in retained_roots:
                private['preservation_roots'].append(raw)
                plan['preserve'].append(resource(raw, fs.snapshot(raw, content=False, preserved=True),
                                                 'persistent-user-state', persistent=True))
        # Only the fixed structural containers are candidates in addition to
        # proven release entries; arbitrary historical directories are residual.
        for path in (layout.root, layout.root / 'releases'):
            try:
                fs.trusted_parents(path)
                record = fs.inspect(path)
                fs.no_mount(path)
                profiles.owned_record(layout.root, str(path.relative_to(layout.root)), record, 0)
                if record['type'] != 'directory':
                    raise Refusal('Application container is not a directory.')
                private['files'][str(path)] = record
            except (Refusal, OSError):
                pass  # Boundary stays intact; independent siblings remain eligible.
        persistent = [Path(p) for p in private['preservation_roots']] + [Path(m['path']) for m in mappings]
        def retained(path):
            return any(path == p or p in path.parents for p in persistent)
        residuals = details['residuals']
        for name, record in tree.items():
            path = layout.root / name
            raw = str(path)
            if path == layout.current or raw in private['files'] or retained(path):
                continue
            if raw in details['containing_directories']:
                continue
            residuals.setdefault(raw, dict(type=record['type'], identity=raw, reason_code='unverified-historical-or-root-entry',
                disposition='preserved', boundary=record.get('boundary', 'exact-entry'), provenance=None))
        protected = set(residuals) | set(details['containing_directories']) | {str(p) for p in persistent}
        parents = {str(p) for raw in protected for p in Path(raw).parents
                   if p == layout.root or layout.root in p.parents}
        for raw in parents:
            name = Path(raw).relative_to(layout.root).as_posix()
            name = '' if name == '.' else name
            if name in tree and tree[name]['type'] == 'directory':
                private['files'].pop(raw, None)
                residuals.pop(raw, None)
                details['containing_directories'][raw] = dict(type='directory', identity=raw,
                    reason_code='contains-preserved-entry', disposition='containing-directory')
        private['release_trees'] = {str(layout.root): tree}
        private['residual_records'] = {raw: tree[str(Path(raw).relative_to(layout.root)) if Path(raw) != layout.root else ''] for raw in residuals}
        private['containing_records'] = {raw: tree[str(Path(raw).relative_to(layout.root)) if Path(raw) != layout.root else ''] for raw in details['containing_directories']}
        private['preexisting_absent'] = details['preexisting_absent']
        plan['residuals'] = list(residuals.values())
        plan['unknown'] = [dict(r, ownership='preserved-unverified') for r in plan['residuals'] if r['provenance'] is None]
        plan['containing_directories'] = list(details['containing_directories'].values())
        plan['preexisting_absent'] = details['preexisting_absent']
        # Sensitive hashes/identities remain protected. Public lists carry only
        # exact paths, reasons, provenance references and boundary dispositions.
        private['plan_proofs']['application_boundaries'] = {
            str(layout.root / name): {k:v for k,v in rec.items() if not (
                str(layout.root / name) in residuals and rec['type']=='file' and k in fs.LIVE_BYTES)}
            for name, rec in tree.items() if not retained(layout.root / name)}
        private['plan_proofs']['residual_membership'] = private['residual_membership']

    def plan(self, *, profile=None, operation=None):
        layout = self.layout
        tool = maintenance.identity()['sha256']
        plan = dict(format=FORMAT, policy=POLICY, operation=operation or 'uninstall', installation_identity=None,
            profile=dict(name=profile or 'modern', revision=1), executor=tool,
            scope=dict(layout='fixed-single-installation', steps=[], workspace_mappings=[]),
            remove=[], preserve=[], shared=[], unknown=[], residuals=[], containing_directories=[], preexisting_absent=[], prerequisites=dict(writers_stopped=True,
                backup_required=False, maintenance_tool=tool), blockers=[], observations=[])
        private = self.private = dict(format='craftcore-nul-baseline-v2', policy=POLICY, files={}, preservation_roots=[], source_state=None, system=None,
            postgres=None, original_metadata=None, plan_proofs={}, steps=[], release_trees={}, external_roots=[])
        try:
            journal.interlock(layout, active=getattr(self, 'active_operation', None), allow_preserved=True)
            raw = read_file(layout.state_file, CONTROL_STATE_LIMIT, protected=True, mode=0o600)
            original = parse_json(raw)
            legacy = isinstance(original, dict) and original.get('mode') == 'development-working-candidate'
            if legacy or profile is not None:
                profiles.legacy_state(layout)
            state = load_state(layout)
            if state['phase'] != 'installed' and 'services' not in state['completed']:
                raise Refusal('Incomplete modern installation has no complete service/runtime ownership evidence.')
            private['source_state'], private['original_metadata'] = state, raw.hex()
            plan['installation_identity'] = {k: state[k] for k in ('instance', 'source_revision', 'release', 'inputs_sha256', 'archive_sha256') if k in state}
            mappings = profiles.workspace_mappings(layout)
            if legacy and len(mappings) != 3:
                raise Refusal('The constrained legacy profile requires three exact fresh Workspace mappings.')
            plan['scope']['workspace_mappings'] = mappings
            # Unknown persistent entries are captured whole, never filtered by
            # Backup's stricter portable recovery semantics.
            for base in (layout.config, layout.state, layout.backups):
                if fs.absent(base):
                    if base == layout.backups:
                        plan['observations'].append('No backup directory. Ordinary uninstall requires no backup.')
                        continue
                    raise Refusal('Required persistent boundary is unavailable.')
                records = fs.snapshot(base, content=False, exclude=('lifecycle',) if base == layout.state else (), preserved=True)
                private['preservation_roots'].append(str(base))
                plan['preserve'].append(resource(base, records, 'persistent-user-state', persistent=True))
            self.application_inventory(state, mappings, plan, private)
            for mapping in mappings:
                path = Path(mapping['path'])
                if not any(path == Path(p) or Path(p) in path.parents for p in private['preservation_roots']):
                    private['preservation_roots'].append(str(path))
                    if layout.root not in path.parents and layout.state not in path.parents:
                        private['external_roots'].append(str(path))
                    plan['preserve'].append(resource(path, fs.snapshot(path, content=False, preserved=True), 'persistent-user-state', persistent=True))
            version = release_path(layout, state).name
            if fs.safely_absent(layout.current):
                plan['preexisting_absent'].append(dict(type='filesystem', identity=str(layout.current),
                    reason_code='absent-before-plan', provenance='fixed-installation-current-link'))
            else:
                current = fs.inspect(layout.current)
                if current['type'] != 'link' or current['target'] != str(layout.root / 'releases' / version) or current['uid'] != 0 or current['gid'] != 0:
                    raise Refusal('current conflicts with the exact installed application mapping.')
                private['files'][str(layout.current)] = current
            system = private['system'] = self.system(state, legacy)
            for path, raw_hex in system['definitions'].items():
                record = fs.inspect(path)
                if record['sha256'] != digest(bytes.fromhex(raw_hex)):
                    raise Refusal('Unit/drop-in bytes changed during inventory.')
                private['files'][path] = record
                plan['remove'].append(resource(path, {'': record}, 'exclusive-application'))
            if fs.safely_absent(layout.launcher):
                plan['preexisting_absent'].append(dict(type='filesystem', identity=str(layout.launcher),
                    reason_code='absent-before-plan', provenance='fixed-installed-launcher'))
            else:
                launcher = fs.inspect(layout.launcher)
                expected = b'#!/bin/sh\nexec /usr/bin/python3 -I -B /opt/craftcore/current/scripts/craftcore "$@"\n'
                if 'settings' in state:
                    expected = render(expected,layout,state).replace(b' "$@"',(' --state-root '+str(layout.state)+' "$@"').encode())
                if launcher['sha256'] != digest(expected) or launcher['uid'] != 0 or launcher['gid'] != 0 or launcher['mode'] != 0o755:
                    raise Refusal('Installed launcher ownership/source differs; mandatory CLI deregistration is blocked.')
                private['files'][str(layout.launcher)] = launcher
            for path, record in system['activations'].items():
                private['files'][path] = record
                plan['remove'].append(resource(path, {'': record}, 'exclusive-application'))
            pg = private['postgres'] = self.infrastructure(state)
            from postgres.uninstall import stable
            private['plan_proofs']['postgres'] = stable(pg)
            for path in (layout.state_file, layout.config / 'backend.env', layout.config / 'postgres/.env.postgres', layout.config / 'postgres/.env.client', layout.config / 'credential_master_key'):
                if not fs.absent(path):
                    private['plan_proofs'][str(path)] = fs.inspect(path)
            plan['prerequisites']['database_mode'] = 'dedicated-docker-postgresql-16'
            for kind in ('container', 'network'):
                if pg[kind]:
                    # No labels/token or credential fingerprints escape.
                    plan['remove'].append(dict(type='docker-' + kind, identity=pg[kind]['identity']['id'], ownership='exclusive-disposable-runtime'))
            plan['preserve'].append(dict(type='docker-volume', identity=pg['volume']['identity']['name'], ownership='persistent-user-state'))
            for path in SHARED_PATHS:
                if Path(path).exists() or Path(path).is_symlink():
                    plan['shared'].append(dict(type='system-software', identity=path, ownership='shared-externally-managed'))
            plan['shared'].extend(dict(type='docker-shared', identity=name, ownership='shared-externally-managed') for name in ('engine', 'compose', 'images', 'unrelated-resources'))
            for raw in private['files']:
                fs.trusted_parents(Path(raw))
            fs.disjoint(private['files'], [*private['preservation_roots'], *private['residual_records']])
            plan['remove'] = [r for r in plan['remove'] if r['type'] != 'filesystem'] + [resource(Path(p), {'': r}, 'exclusive-application') for p, r in private['files'].items()]
            private['plan_proofs']['service_contracts'] = {name: services.contract(observed) for name, observed in system['states'].items()}
            private['plan_proofs']['anchors'] = fs.anchors(private['files'])
            private['plan_proofs']['persistent_directories'] = {str(Path(p) / name): {k: v for k, v in record.items() if k != 'nlink'}
                for p in private['preservation_roots'] if p not in private['external_roots']
                for name, record in fs.snapshot(p, content=False, exclude=('lifecycle',) if Path(p) == layout.state else (), preserved=True).items()
                if record['type'] == 'directory'}
            private['plan_proofs']['preservation_roots'] = {p: {k: v for k, v in fs.inspect(p, content=False).items() if k != 'nlink'} for p in private['preservation_roots']}
            self.writers(system['states'], pg)
            if shutil.disk_usage(layout.state).free < max(16 * 1024 * 1024, len(encoded(private)) * 4):
                raise Refusal('Insufficient space for durable lifecycle metadata; no backup copy is required.')
            private['legacy'] = legacy
            private['steps'] = make_steps(private)
            plan['scope']['steps'] = private['steps']
            if len(encoded(private)) > journal.LIMIT:
                raise Refusal('Exact protected evidence exceeds the bounded journal envelope; no effects authorized.')
            events_needed = 3 * len(private['steps']) + 3 * sum(s['kind'] in {'stop-unit', 'stop-container', 'remove-container', 'remove-network', 'daemon-reload'} for s in private['steps']) + 32
            if events_needed > journal.MAX_EVENTS:
                raise Refusal('Exact removal inventory exceeds the bounded journal capacity; no effects authorized.')
            filesystem = os.statvfs(layout.state)
            bytes_needed = (len(encoded(private)) + len(encoded(plan))) * 3 + events_needed * max(4096, filesystem.f_frsize)
            if shutil.disk_usage(layout.state).free < bytes_needed or (filesystem.f_files > 0 and filesystem.f_favail < events_needed + 8):
                raise Refusal('Insufficient bytes/inodes for the exact durable journal; no backup/runtime copy is required.')
            plan['prerequisites']['journal_capacity'] = dict(events=events_needed, policy='bounded-byte-and-inode-floor-v1')
            if legacy:
                plan['prerequisites']['nginx_policy'] = 'leave_packaged_nginx_stopped_disabled'
                # Scope matching ignores operation/adoption status, but binds all
                # source/runtime bytes, mappings, services and protected proofs.
                draft = finish(plan, private['plan_proofs'])
                adopted = self.adopted(draft['scope_id'])
                if operation == 'adopt' or not adopted:
                    plan['operation'] = 'adopt'
                    plan['prerequisites']['adoption'] = 'explicit-separate-approval-required'
                else:
                    plan['prerequisites']['adoption'] = adopted
            if plan['operation'] == 'uninstall':
                try:
                    maintenance.verify(layout, tool)
                except (Refusal, OSError):
                    plan['blockers'].append('Protected official maintenance bundle is not ready; separate trusted setup is required.')
        except (Refusal, OSError, KeyError, TypeError, ValueError) as error:
            message = str(error) if isinstance(error, Refusal) else 'Inventory unavailable/inconsistent; inspect protected inputs privately. No repair performed.'
            plan['blockers'].append(message)
            plan['unknown'].append(dict(type='unverified-boundary', identity=str(layout.root), ownership='unknown-conflict', reason=message))
        return finish(plan, private['plan_proofs'])

    def adopted(self, scope):
        matches = []
        for ident, plan, events in journal.journals(self.layout):
            if events[-1]['event'] == 'adopted' and plan['scope_id'] == scope:
                adoption = journal.read_component(journal.root(self.layout) / ident / 'adoption.json')
                if (adoption.get('format') != 'craftcore-legacy-adoption-v1' or adoption.get('scope_id') != scope
                        or adoption.get('tool_sha256') != plan['executor']):
                    raise Refusal('Unsupported or inconsistent legacy adoption evidence.')
                matches.append(ident)
        return sorted(matches)[-1] if matches else None


def merged_unit(fragment, dropin):
    # Supported systemd reset semantics for independently checked exact sources.
    values = {}
    for line in (fragment + b'\n' + dropin).decode().splitlines():
        if not line or line.startswith(('#', '[')) or '=' not in line:
            continue
        key, value = line.split('=', 1)
        if value == '':
            values[key] = []
        elif key.startswith('Exec') or key in {'After', 'Before', 'Wants', 'Requires', 'Environment', 'LoadCredential'}:
            values.setdefault(key, []).append(value)
        else:
            values[key] = [value]
    forbidden = {'ExecCondition', 'ExecStartPost', 'RootDirectory', 'RootImage', 'OnFailure', 'OnSuccess', 'BindsTo', 'PartOf', 'PropagatesStopTo'}
    if any(values.get(k) for k in forbidden):
        raise Refusal('Unsupported legacy packaged-unit execution/dependency contract.')
    return ('\n'.join(k + '=' + v for k, entries in values.items() for v in entries) + '\n').encode()


def make_steps(private):
    system, pg = private['system'], private['postgres']
    names = system['states']
    order = ['nginx.service' if private['legacy'] else 'craftcore-web.service', 'craftcore-mcp-remote.service', 'craftcore-backend.service']
    steps = []
    for path in sorted(system['activations']):
        steps.append(dict(kind='unlink', path=path, stage='shutdown_intent'))
    for name in order:
        if name in names:
            steps.append(dict(kind='stop-unit', unit=name, stage='shutdown_intent'))
    steps.append(dict(kind='preservation-baseline', stage='applications_stopped'))
    if 'craftcore-postgres.service' in names:
        steps.append(dict(kind='stop-unit', unit='craftcore-postgres.service', stage='runtime_removal'))
    if pg['container']:
        steps.extend([dict(kind='stop-container', stage='runtime_removal'), dict(kind='remove-container', stage='runtime_removal')])
    if pg['network']:
        steps.append(dict(kind='remove-network', stage='runtime_removal'))
    registration_paths = set(system['definitions'])
    for path in sorted(registration_paths):
        steps.append(dict(kind='unlink', path=path, stage='deregistration'))
    steps.append(dict(kind='daemon-reload', stage='deregistration'))
    files = set(private['files']) - set(system['activations']) - registration_paths
    # Deepest first, exact leaves only; retained-state ancestors never enter.
    for path in sorted(files, key=lambda p: (-len(Path(p).parts), p)):
        steps.append(dict(kind='unlink', path=path, stage='application_removal'))
    steps.append(dict(kind='terminal-verification', stage='verification'))
    return steps
