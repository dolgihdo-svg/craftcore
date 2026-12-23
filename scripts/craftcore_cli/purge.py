"""Explicit, post-uninstall NUL Purge. No I/O on import."""
from __future__ import annotations
import os
from pathlib import Path
import shutil
from .common import LAYOUT, Refusal, digest, encoded, parse_json, read_file, postgres_values
from . import nul_files as fs, nul_inventory as inventory, nul_journal as journal
from . import nul_maintenance as maintenance, nul_services as services, uninstall
from .install import DIRECTORIES, lifecycle_lock

FORMAT = 'craftcore-purge-plan-v3'
POLICY = 'selective-purge-v2'
BASELINE = 'craftcore-purge-baseline-v3'
PRESERVATION = 'craftcore-purge-preservation-v3'
DESCRIPTOR = 'craftcore-purge-preserved-state-v3'
RESULT = 'craftcore-purge-result-v3'
VERIFICATION = 'craftcore-purge-verification-v3'
CATEGORIES = ('state', 'database')


def categories(raw=None):
    values = CATEGORIES if raw is None else tuple(raw.split(','))
    if not values or len(values) != len(set(values)) or any(v not in CATEGORIES for v in values):
        raise Refusal('Unsupported/duplicate Purge category; use state,database.')
    return [v for v in CATEGORIES if v in values]


def approve(plan, supplied, yes, acknowledge, *, input_fn=input):
    if plan.get('blockers') or plan.get('blocked_actions'):
        raise Refusal('Purge has unresolved mandatory safety actions; no executable consent is accepted.')
    if supplied is not None and supplied != plan['plan_id']:
        raise Refusal('Purge plan mismatch/stale approval; no effects authorized.')
    if supplied and yes and acknowledge:
        return dict(mechanism='explicit-cli-plan', data_loss=True, writers_stopped=True,
                    categories=plan['scope']['categories'])
    if yes:
        raise Refusal('Purge requires exact --plan, --yes and --acknowledge-data-loss.')
    if not (os.isatty(0) and os.isatty(1)):
        raise Refusal('Noninteractive Purge requires --plan, --yes and --acknowledge-data-loss.')
    try:
        if input_fn('Type PURGE ' + plan['plan_id'] + ': ') != 'PURGE ' + plan['plan_id']:
            return None
        if input_fn('Irreversible live data loss; affected writers must remain stopped. Type ACKNOWLEDGE DATA LOSS: ') != 'ACKNOWLEDGE DATA LOSS':
            return None
        return dict(mechanism='interactive-exact-plan', data_loss=True, writers_stopped=True,
                    categories=plan['scope']['categories'])
    except (EOFError, KeyboardInterrupt):
        return None


def envelopes(plan, baseline):
    steps = baseline.get('steps')
    valid_steps = isinstance(steps, list) and all(isinstance(s, dict) and s.get('stage') == 'data_removal'
        and s.get('kind') in {'unlink', 'remove-volume'} for s in steps)
    if valid_steps:
        paths = [s.get('path') for s in steps if s['kind'] == 'unlink']
        valid_steps = (len(paths) == len(set(paths)) and set(paths) == set(baseline.get('files', {}))
            and sum(s['kind'] == 'remove-volume' for s in steps) == int('database' in plan.get('scope', {}).get('categories', []))
            and (not paths or 'state' in plan.get('scope', {}).get('categories', [])))
    return (valid_steps and plan.get('operation') == 'purge' and plan.get('format') == FORMAT
            and plan.get('policy') == POLICY and baseline.get('format') == BASELINE
            and baseline.get('policy') == POLICY and baseline.get('preservation_format') == PRESERVATION
            and isinstance(baseline.get('backup_boundary'), dict)
            and baseline['backup_boundary'].get('status') in {'present', 'absent'}
            and baseline.get('plan_proofs', {}).get('backup_boundary') == baseline['backup_boundary']
            and isinstance(baseline.get('recovery_boundaries'), dict)
            and len(baseline['recovery_boundaries']) == 2
            and all(isinstance(p, dict) and p.get('status') in {'present', 'absent'}
                    for p in baseline['recovery_boundaries'].values())
            and baseline['plan_proofs'].get('recovery_boundaries') == baseline['recovery_boundaries']
            and all(isinstance(plan.get(k), list) for k in ('residuals', 'containing_directories', 'preexisting_absent', 'exclusions', 'blocked_actions'))
            and plan.get('scope', {}).get('categories') in (['state'], ['database'], ['state', 'database'])
            and baseline.get('steps') == plan.get('scope', {}).get('steps'))


def validate_records(plan, baseline, events):
    """Strict operation dispatch; never interprets a historical U1 v1 plan."""
    if not envelopes(plan, baseline):
        raise Refusal('Unsupported Purge operation/schema/policy.')
    if plan.get('blockers') or plan['blocked_actions']:
        raise Refusal('Mandatory blocked actions cannot become executable Purge authority.')
    protected = {r['identity'] for key in ('residuals', 'containing_directories', 'exclusions') for r in plan[key]}
    if set(baseline['files']) & protected:
        raise Refusal('Purge removal overlaps a preserved resource identity.')
    approval = events[0]['payload']
    if (approval.get('data_loss') is not True or approval.get('writers_stopped') is not True
            or approval.get('categories') != plan['scope']['categories']):
        raise Refusal('Separate Purge consent/category binding is missing.')
    allowed = {'authorized', 'preflight_verified', 'data_removal', 'verification', 'purged',
               'intent', 'command', 'result', 'blocked', 'partial', 'unknown_outcome'}
    steps = baseline['steps']
    done, pending = set(), None
    stage = 'authorized'
    for index, event in enumerate(events):
        kind, payload = event['event'], event['payload']
        if kind not in allowed or (index and kind == 'authorized'):
            raise Refusal('Ordinary Uninstall events cannot execute as Purge.')
        if kind in {'intent', 'command', 'result'}:
            if stage != 'data_removal':
                raise Refusal('Purge effect before authorized preflight/data-removal stage.')
            step = payload.get('step')
            if type(step) is not int or not 0 <= step < len(steps):
                raise Refusal('Purge effect outside the approved scope.')
            if kind == 'intent':
                if pending is not None or step != len(done):
                    raise Refusal('Purge original step ordering changed.')
                pending = step
            elif step != pending:
                raise Refusal('Purge command/result is not bound to its pending intent.')
            if kind == 'result':
                done.add(step)
                pending = None
        if kind in {'preflight_verified', 'data_removal', 'verification', 'purged'}:
            expected = {'preflight_verified': {'authorized'}, 'data_removal': {'preflight_verified', 'data_removal'},
                        'verification': {'preflight_verified', 'data_removal', 'verification'}, 'purged': {'verification'}}
            if stage not in expected[kind] or kind == 'purged' and len(done) != len(steps):
                raise Refusal('Invalid Purge lifecycle transition.')
            stage = kind
        if index < len(events)-1 and kind == 'purged':
            raise Refusal('Terminal Purge journal cannot acquire new effects.')


class Inventory(inventory.Inventory):
    """A single planner for read-only preview and locked execution preflight."""
    def prior(self):
        entries = journal.journals(self.layout)
        candidates = [(i, p, e) for i, p, e in entries if p['operation'] == 'uninstall']
        if len(candidates) != 1 or candidates[0][2][-1]['event'] != 'removed_preserved':
            raise Refusal('Purge requires one trustworthy completed ordinary Uninstall.')
        ident, plan, events = candidates[0]
        if plan['profile']['name'] != 'modern':
            raise Refusal('Legacy Purge compatibility is not supported.')
        self.predecessor = None
        purges = {i: journal.Journal(self.layout, i) for i, p, _ in entries if p['operation'] == 'purge'}
        if purges:
            parents = {r.baseline().get('predecessor') for r in purges.values()}
            leaves = set(purges)-parents
            if len(leaves) != 1:
                raise Refusal('Ambiguous Purge history; no successor approval may be inferred.')
            cursor, visited = next(iter(leaves)), set()
            while cursor is not None:
                if cursor in visited or cursor not in purges:
                    raise Refusal('Incomplete/cyclic Purge lineage.')
                r = purges[cursor]
                if r.baseline()['prior_id'] != ident or r.events[-1]['event'] != 'purged':
                    raise Refusal('Incomplete Purge requires original-scope verify/resume.')
                visited.add(cursor)
                cursor = r.baseline().get('predecessor')
            if visited != set(purges):
                raise Refusal('Disconnected Purge history.')
            self.predecessor = purges[next(iter(leaves))]
        verifier = self.predecessor or journal.Journal(self.layout, ident)
        launcher = maintenance.verify(self.layout, verifier.plan['executor'])
        # Execute the exact original verifier, never rebind its executor hash.
        value = parse_json(self.probe.run(['/usr/bin/python3', '-I', '-B', str(launcher),
            'uninstall', '--verify', verifier.ident, '--format', 'json']))
        if (value.get('status') != 'verified' or value.get('operation_id') != verifier.ident
                or value.get('plan_id') != verifier.plan['plan_id'] or value.get('removal_complete') is not True):
            raise Refusal('Original protected Uninstall verifier did not establish completion.')
        record = journal.Journal(self.layout, ident)
        descriptor = journal.read_component(record.path / 'descriptor.json')
        if (descriptor.get('status') != 'removed_preserved' or descriptor.get('operation_id') != ident
                or descriptor.get('plan_id') != plan['plan_id'] or descriptor.get('tool_sha256') != plan['executor']):
            raise Refusal('Ordinary Uninstall descriptor identity differs.')
        return record

    def runtime(self, base):
        """Reobserve U1 application postconditions without reading deleted config."""
        record = journal.Journal(self.layout, base['prior_id'])
        # Exact files, all original events and components are bound in Purge proofs.
        worker = uninstall.Executor(record, inventory.Inventory(self.layout, self.probe))
        worker.file_scope(worker.done)
        states = worker.states(worker.done)
        worker.collector.nginx_pid(False, states)
        worker.collector.writers(states, dict(container=None), stopped=True)
        worker.no_database_listener()
        definitions = {Path(p): bytes.fromhex(v) for p, v in worker.base['system']['definitions'].items()}
        links, extra = services.registrations(self.layout, list(states), definitions)
        if links or extra:
            raise Refusal('Application registrations/restart paths remain after Uninstall.')

    def database(self, values):
        from postgres import uninstall as a7, provision as pg
        try:
            return a7.purge_inventory(values, self.pg_adapter())
        except pg.Refusal as error:
            raise Refusal(pg.safe_reason(error)) from None

    def snapshots(self, base):
        result = {}
        for path in base['roots']:
            excluded = ('lifecycle',) if Path(path) == self.layout.state else ()
            # External Workspaces are boundaries, not traversed user trees.
            if path in base['external_roots']:
                result[path] = fs.observe(path, tree=False, content=False)
            else:
                result[path] = fs.observe(path, exclude=excluded)
        return result

    def state_consumers(self, values, paths):
        """A7's alias-aware consumer guard also applies to selected state.

        No foreign container is stopped to make a selected resource exclusive.
        Unselected state may have consumers; it is never granted to the remover.
        """
        if not paths:
            return
        from postgres import provision as pg
        docker = self.pg_adapter()
        try:
            first = docker.snapshot()
            pg.check_resources(values, first, None, port_probe=lambda port: None)
            for raw in paths:
                pg.storage_consumers(values, first, raw)
            second = docker.snapshot()
            if first != second:
                raise Refusal('State consumer evidence changed during Purge inspection.')
        except pg.Refusal as error:
            raise Refusal(pg.safe_reason(error)) from None

    def state_files(self, base, plan):
        layout = self.layout
        state = base['source_state']
        # Preserve installation/provenance/recovery evidence, not just lifecycle.
        protected = [(layout.state/'upgrade', 'recovery-evidence'), (layout.config/'install-logs', 'source-and-recovery-evidence')]
        protected += [(Path(p), 'external-workspace') for p in base['external_roots']]
        protected += [(Path(m['path']), 'unverified-workspace-ownership')
                      for m in base['original_plan']['scope']['workspace_mappings']]
        if base.get('database_blocked') or ('database' not in plan['scope']['categories'] and base['postgres']['volume']):
            protected += [(p, 'retained-database-dependency') for p in
                          (layout.state_file, layout.config/'credential_master_key', layout.config/'backend.env', layout.config/'postgres')]
        known = {str(layout.state_file): dict(sha256=digest(bytes.fromhex(base['original_metadata'])), mode=0o600)}
        # Installer artifact references are verified by original U1 source/state
        # provenance AND by exact current bytes/mode; arbitrary paths are rejected.
        for name in ('credential_master_key', 'backend.env', 'nginx.conf'):
            path = layout.config/name
            proof = state['artifacts'].get(str(path))
            if proof:
                known[str(path)] = proof
        from postgres import provision as pg
        for name, data in (('.env.postgres', pg.encode(base['values'])),
                           ('.env.client', pg.encode(pg.client_values(base['values'])))):
            known[str(layout.config/'postgres'/name)] = dict(sha256=digest(data), mode=0o400)
        # A7 locked() creates this exact empty 0600 regular file. Its name
        # alone is insufficient: nonempty, linked or changed files are unknown.
        known[str(layout.config/'postgres/.lock')] = dict(sha256=digest(b''), mode=0o600)
        # Static containers are not an ownership grant for their contents.
        dirs = {str(layout.state/n) for n in (*DIRECTORIES, 'telegram-mtproto', 'independent-console')}
        dirs.add(str(layout.config/'postgres'))
        remove, records = {}, {}
        base['exclusions'] = {}
        for root in (str(layout.config), str(layout.state)):
            for relative, record in base['trees'][root].items():
                path = Path(root)/relative
                raw = str(path)
                records[raw] = record
                reason = next((why for p, why in protected if path == p or p in path.parents), None)
                if reason:
                    base['exclusions'][raw] = reason
                    continue
                if not relative:
                    continue
                proof = known.get(raw)
                verified = (not record.get('boundary') and not record.get('xattrs')
                    and record['uid'] == record['gid'] == 0
                    and ((proof and record['type'] == 'file' and record['nlink'] == 1
                          and record.get('sha256') == proof['sha256'] and record['mode'] == proof['mode'])
                         or (raw in dirs and record['type'] == 'directory' and record['mode'] == 0o700)))
                if verified:
                    try:
                        fs.trusted_parents(path)
                        remove[raw] = fs.inspect(path)
                    except (Refusal, OSError):
                        self.block(plan, raw, 'unsafe-or-changing-removal-boundary')
                else:
                    reason = record.get('boundary') or ('modified-or-unverified-state' if proof else 'unverified-state-ownership')
                    plan['residuals'].append(dict(type='filesystem', identity=raw, entry_type=record['type'],
                        origin='state', ownership='preserved-unverified', reason_code=reason,
                        boundary=record.get('boundary', 'exact-entry'), disposition='preserved', provenance=None))
        # Preserve the exact parent closure of every retained entry. A parent
        # is an anchor, never a recursive grant or an outstanding rmdir step.
        retained = set(records)-set(remove)
        anchors = {str(p) for raw in retained for p in Path(raw).parents if str(p) in records}
        anchors |= {raw for raw in retained if records[raw]['type'] == 'directory' and not records[raw].get('boundary')}
        for raw in sorted(anchors):
            remove.pop(raw, None)
            plan['containing_directories'].append(dict(type='filesystem', identity=raw, origin='state',
                reason_code='contains-preserved-entry', boundary='containing-directory', disposition='containing-directory'))
        # Known contracts can describe an absent entry; absence grants no
        # deletion and must not be probed through an opaque residual boundary.
        opaque = [Path(p) for p, r in records.items() if r.get('boundary')]
        for raw in sorted(set(known) | dirs):
            path = Path(raw)
            if raw not in records and not any(path == p or p in path.parents for p in opaque) and fs.safely_absent(path):
                plan['preexisting_absent'].append(dict(type='filesystem', identity=raw,
                    reason_code='absent-before-plan', provenance='existing-instance-contract', origin='state'))
        # A directory which contains a verified selected leaf is only an
        # anchor; do not claim its subtree is wholly preserved while removing it.
        plan['residuals'] = [r for r in plan['residuals'] if not
            (r.get('origin') == 'state' and r['entry_type'] == 'directory'
             and any(Path(r['identity']) in Path(p).parents for p in remove))]
        plan['unknown'] = [dict(r) for r in plan['residuals'] if r.get('origin') == 'state']
        fs.disjoint(remove, [p for p, _ in protected])
        for raw in remove:
            try:
                fs.no_mount(raw)
            except (Refusal, OSError):
                self.block(plan, raw, 'unverified-removal-mount-boundary')
        self.residual_isolation(base, remove, plan)
        return remove

    @staticmethod
    def block(plan, identity, code, *, kind='filesystem'):
        item = dict(type=kind, identity=identity, reason_code=code, mandatory=True)
        if item not in plan['blocked_actions']:
            plan['blocked_actions'].append(item)
        plan['blockers'].append('Unsafe requested action: ' + identity + ' (' + code + ').')

    def residual_isolation(self, base, paths, plan=None):
        """Prove a retained mount cannot expose a selected sibling's storage."""
        boundaries = {str(Path(root)/name) for root, records in base['trees'].items()
                      for name, r in records.items() if r['type'] == 'directory' and r.get('boundary')}
        boundaries.update(base['external_roots'])
        boundaries.update(m['path'] for m in base['original_plan']['scope']['workspace_mappings'])
        boundaries.update(str(p) for p in (self.layout.backups, self.layout.state/'upgrade', self.layout.config/'install-logs')
                          if not fs.safely_absent(p))
        if not boundaries or not paths:
            return
        from postgres import provision as pg
        try:
            raw = pg.mountinfo_text()
            table = pg.mount_table(raw)
            preserved = [extent for p in sorted(boundaries) for extent in pg.storage_extents(pg.storage_path(p), table)]
            for p in paths:
                extents = pg.storage_extents(pg.storage_path(p), table)
                if any(d == other and pg.path_overlap(a, b) for d, a in extents for other, b in preserved):
                    if plan is None:
                        raise Refusal('Preserved mount exposes selected state storage.')
                    self.block(plan, p, 'preserved-mount-storage-overlap')
            if pg.storage_proof([Path(p) for p in sorted(set(boundaries)|set(paths))], table) != pg.storage_proof([Path(p) for p in sorted(set(boundaries)|set(paths))], pg.mount_table(pg.mountinfo_text())):
                raise Refusal('Residual mount evidence changed during inspection.')
        except (pg.Refusal, Refusal, OSError):
            if plan is None:
                raise Refusal('Residual storage isolation is unverified.') from None
            for p in paths:
                self.block(plan, p, 'residual-storage-isolation-unverified')

    def database_isolation(self, base):
        """The atomic volume cannot also be a protected Workspace/backup tree.

        Inspect only filesystem identities/mappings; no PGDATA traversal or SQL.
        Existing A7 extents include nested mounts and same-device aliases.
        """
        from postgres import provision as pg
        try:
            self.verify_backup_boundary(base)
            raw = pg.mountinfo_text()
            table = pg.mount_table(raw)
            target = pg.storage_path(base['postgres']['volume']['identity']['mountpoint'])
            owned = pg.storage_extents(target, table)
            roots = set(base['roots'])
            roots.update(p for p, proof in base['recovery_boundaries'].items() if proof['status'] == 'present')
            roots.update(m['path'] for m in base['original_plan']['scope']['workspace_mappings'])
            for root in sorted(roots):
                protected = pg.storage_extents(pg.storage_path(root), table)
                if any(d == other and pg.path_overlap(a, b) for d, a in owned for other, b in protected):
                    raise Refusal('Atomic database storage overlaps protected filesystem state.')
            if pg.storage_proof([target,*map(Path,sorted(roots))],table) != pg.storage_proof([target,*map(Path,sorted(roots))],pg.mount_table(pg.mountinfo_text())):
                raise Refusal('Database isolation mount evidence changed during inspection.')
        except (pg.Refusal, OSError):
            raise Refusal('Atomic database storage isolation is unverified.') from None

    def protected_boundary(self, path):
        """Freeze the optional recovery boundary, including proven absence.

        No backup contents are traversed here. Existing present-root snapshots
        retain their separate byte/membership contract. Missing ancestors are
        anchored at the first absent component, never followed through aliases.
        """
        from postgres import provision as pg
        proof = dict(identity=str(path), status='ambiguous')
        try:
            absent = fs.safely_absent(path)
            anchor = path
            while fs.safely_absent(anchor.parent):
                anchor = anchor.parent
            proof.update(anchors=fs.anchors([str(anchor)]), mounts=fs.mount_identity(path))
            if absent:
                if not fs.safely_absent(path):
                    raise Refusal('Backup boundary appeared during inspection.')
                proof['status'] = 'absent'
            else:
                record = fs.observe(path, tree=False, content=False)
                if record[''].get('boundary') == 'unreadable-not-traversed':
                    raise Refusal('Backup boundary visibility is ambiguous.')
                raw = pg.mountinfo_text()
                target = pg.storage_path(str(path))
                proof.update(record=record, target=str(target),
                    target_identity=fs.identity(target.stat()),
                    extents=[[d, str(p)] for d, p in pg.storage_extents(target, pg.mount_table(raw))])
                if (pg.storage_proof([target],pg.mount_table(pg.mountinfo_text())) != pg.storage_proof([target],pg.mount_table(raw)) or fs.observe(path, tree=False, content=False) != record
                        or pg.storage_path(str(path)) != target
                        or fs.identity(target.stat()) != proof['target_identity']):
                    raise Refusal('Backup boundary changed during inspection.')
                proof['status'] = 'present'
        except (Refusal, pg.Refusal, OSError, RuntimeError):
            proof['status'] = 'ambiguous'
        return proof

    def backup_boundary(self):
        return self.protected_boundary(self.layout.backups)

    def recovery_boundaries(self):
        return {str(p): self.protected_boundary(p) for p in
                (self.layout.state/'upgrade', self.layout.config/'install-logs')}

    def verify_backup_boundary(self, base):
        expected = base.get('backup_boundary')
        if (not expected or expected.get('status') == 'ambiguous'
                or self.backup_boundary() != expected
                or self.recovery_boundaries() != base.get('recovery_boundaries')
                or any(p['status'] == 'ambiguous' for p in base.get('recovery_boundaries', {}).values())):
            raise Refusal('Protected recovery boundary changed or is unverified; original approval cannot be rebased.')

    def plan(self, *, data=None):
        selected = categories(data)
        tool = maintenance.identity()['sha256']
        plan = dict(format=FORMAT, policy=POLICY, operation='purge', executor=tool,
            profile=dict(name='modern', revision=1), installation_identity=None,
            scope=dict(categories=selected, steps=[]), remove=[], preserve=[], shared=[], unknown=[],
            residuals=[], containing_directories=[], preexisting_absent=[], exclusions=[], blocked_actions=[], observations=[], blockers=[],
            prerequisites=dict(verified_ordinary_uninstall=True, separate_data_loss_consent=True,
                affected_writers_stopped=True, backup_required=False, maintenance_tool=tool),
            confirmation=dict(token='PURGE', exact_plan_id=True, data_loss=True, affected_writers_stopped=True),
            expected_postconditions=['exact_approved_resources_absent', 'residuals_and_exclusions_preserved', 'runtime_inactive', 'no_mandatory_action_unresolved'])
        base = self.private = dict(format=BASELINE, policy=POLICY, preservation_format=PRESERVATION,
                                  steps=[], files={}, plan_proofs={})
        try:
            journal.interlock(self.layout, allow_preserved=True)
            prior = self.prior()
            original = prior.baseline()
            state = original['source_state']
            if self.predecessor:
                values = self.predecessor.baseline()['values']
            else:
                _, values = postgres_values(self.layout, state['instance'], state['postgres_port'])
            base.update(prior_id=prior.ident, source_state=state, values=values,
                roots=list(original['preservation_roots']), external_roots=original['external_roots'],
                original_plan=prior.plan, system=original['system'],
                original_metadata=original['original_metadata'],
                predecessor=self.predecessor.ident if self.predecessor else None)
            base['backup_boundary'] = self.backup_boundary()
            base['plan_proofs']['backup_boundary'] = base['backup_boundary']
            base['recovery_boundaries'] = self.recovery_boundaries()
            base['plan_proofs']['recovery_boundaries'] = base['recovery_boundaries']
            if any(p['status'] == 'ambiguous' for p in [base['backup_boundary'], *base['recovery_boundaries'].values()]):
                raise Refusal('Protected backup boundary visibility is ambiguous.')
            if str(self.layout.backups) not in base['roots'] and base['backup_boundary']['status'] == 'present':
                base['roots'].append(str(self.layout.backups))
            plan['installation_identity'] = prior.plan['installation_identity']
            plan['scope']['prior_uninstall'] = prior.ident
            base['plan_proofs']['prior'] = {p.name: digest(read_file(p, journal.LIMIT, protected=True, mode=0o600))
                for p in sorted(prior.path.iterdir())}
            base['plan_proofs']['ancestry'] = {}
            for ident, p, _ in journal.journals(self.layout):
                if p['operation'] == 'purge':
                    base['plan_proofs']['ancestry'][ident] = {f.name: digest(read_file(f, journal.LIMIT, protected=True, mode=0o600))
                        for f in sorted((journal.root(self.layout)/ident).iterdir())}
            self.runtime(base)
            base['database_blocked'] = False
            try:
                base['postgres'] = self.database(values)
                if 'database' in selected and base['postgres']['volume']:
                    self.database_isolation(base)
            except Refusal:
                base['postgres'] = None
                base['database_blocked'] = True
                self.block(plan, values['CRAFTCORE_PG_VOLUME'],
                    'database-identity-or-consumers-unverified' if 'database' in selected else 'retained-database-boundary-unverified',
                    kind='docker-volume' if 'database' in selected else 'infrastructure')
            expected_pg = self.predecessor.baseline()['postgres'] if self.predecessor else original['postgres']
            database_removed = False
            if self.predecessor:
                # Each verified successor keeps original effect evidence. A
                # database removal in any ancestor cannot be undone by a name.
                database_removed = any('database' in p['scope']['categories'] for _,p,_ in journal.journals(self.layout) if p['operation']=='purge')
            if base['postgres'] is not None and not base['postgres']['volume'] and (not database_removed or 'database' in selected):
                raise Refusal('Database absence does not authorize a new database deletion scope.')
            if base['postgres'] is not None and database_removed and base['postgres']['volume']:
                raise Refusal('Database replacement after an earlier Purge is never owned by its name.')
            if base['postgres'] is not None and base['postgres']['volume'] and base['postgres']['volume']['identity'] != expected_pg['volume']['identity']:
                raise Refusal('Preserved volume was replaced after ordinary Uninstall.')
            if base['postgres'] is not None and self.predecessor and not database_removed and base['postgres'] != expected_pg:
                raise Refusal('Preserved database storage changed after prior Purge.')
            base['trees'] = self.snapshots(base)
            base['mounts'] = {p: fs.mount_identity(p) for p in base['roots']}
            if 'state' in selected:
                base['files'] = self.state_files(base, plan)
                for raw in base['files']:
                    try:
                        self.state_consumers(values, [raw])
                    except Refusal:
                        self.block(plan, raw, 'state-storage-consumer-unverified')
            base['plan_proofs'].update(files=base['files'], trees=base['trees'], mounts=base['mounts'],
                                      postgres=base['postgres'])
            base['plan_proofs']['anchors'] = fs.anchors(base['files'])
            # The volume goes first: state/credential removal cannot lose the
            # database's deletion proof or make its independent checks impossible.
            if 'database' in selected and not base['database_blocked']:
                base['steps'].append(dict(kind='remove-volume', stage='data_removal'))
                plan['remove'].append(dict(type='docker-volume', identity=values['CRAFTCORE_PG_VOLUME'], ownership='exclusive-instance-database'))
            for raw in sorted(base['files'], key=lambda p: (-len(Path(p).parts), p)):
                base['steps'].append(dict(kind='unlink', path=raw, stage='data_removal'))
                plan['remove'].append(dict(type='filesystem', identity=raw, ownership='verified-instance-state'))
            plan['scope']['steps'] = base['steps']
            for root, records in base['trees'].items():
                for name, record in records.items():
                    raw = str(Path(root)/name)
                    if raw not in base['files']:
                        reason = base.get('exclusions', {}).get(raw)
                        if not reason:
                            reason = ('external-workspace' if root in base['external_roots'] else
                                      'protected-backups' if Path(root) == self.layout.backups else
                                      'outside-selected-category' if 'state' not in selected else 'preserved-boundary')
                        item = dict(type='filesystem', identity=raw, ownership='protected-or-unselected', reason_code=reason)
                        plan['preserve'].append(item)
                        if reason != 'preserved-boundary':
                            plan['exclusions'].append(dict(item))
            if base['database_blocked'] or ('database' not in selected and base['postgres']['volume']):
                item = dict(type='docker-volume', identity=values['CRAFTCORE_PG_VOLUME'], ownership='retained-database',
                            reason_code='blocked-atomic-database' if base['database_blocked'] else 'outside-selected-category')
                plan['preserve'].append(item);plan['exclusions'].append(dict(item))
            item = dict(type='filesystem', identity=str(journal.root(self.layout)), ownership='protected-recovery-and-tools', reason_code='protected-recovery-and-tools')
            plan['preserve'].append(item);plan['exclusions'].append(dict(item))
            plan['shared'] = prior.plan['shared']
            plan['exclusions'].extend(dict(r, reason_code='shared-infrastructure') for r in plan['shared'])
            plan['residuals'].extend(dict(r, origin='application') for r in prior.plan['residuals'])
            plan['containing_directories'].extend(dict(r, origin='application') for r in prior.plan['containing_directories'])
            plan['observations'].append('Existing backups, journal/descriptor and tools are excluded from Purge; recovery material/keys may remain. Purge is not cryptographic erasure.')
            maintenance.verify(self.layout, tool)
            events = 8*len(base['steps'])+32
            stat = os.statvfs(self.layout.state)
            if (events > journal.MAX_EVENTS or len(encoded(base)) > journal.LIMIT
                    or shutil.disk_usage(self.layout.state).free < len(encoded(base))*4+events*max(4096,stat.f_frsize)
                    or stat.f_files and stat.f_favail < events+8):
                raise Refusal('Insufficient bounded Purge journal bytes/inodes.')
        except (Refusal, OSError, KeyError, TypeError, ValueError):
            # Paths are emitted only through typed resources, never raw secrets.
            plan['blockers'].append('Purge prerequisite/ownership/integrity evidence unavailable; no changes authorized.')
        for key in ('exclusions', 'blocked_actions'):
            plan[key].sort(key=lambda r: (r['type'], r['identity'], r['reason_code']))
        return inventory.finish(plan, base['plan_proofs'])


class Executor(uninstall.Executor):
    """Reuse bounded command guards and directory ledger, never U1 authority."""
    def __init__(self, record, collector=None):
        self.record, self.layout, self.plan = record, record.layout, record.plan
        self.base = record.baseline()
        if not envelopes(self.plan, self.base):
            raise Refusal('Not an executable Purge journal.')
        self.collector = collector or Inventory(self.layout)
        self.steps = self.base['steps']
        self.done = {e['payload']['step'] for e in record.events if e['event'] == 'result'}
        self.verification_failures = ['purge_preservation_verification_failed'] if any(
            e['payload'].get('reason') == 'purge_preservation_verification_failed'
            for e in record.events) else []

    def pending_step(self):
        pending = None
        for event in self.record.events:
            if event['event'] == 'intent':
                pending = event['payload']['step']
            elif event['event'] == 'result':
                pending = None
        return pending

    def check_preservation(self, done):
        # A recorded verification gap requires explicit reconciliation, even if
        # a boundary later happens to look like the original one again.
        if self.verification_failures:
            raise Refusal('Recorded Purge preservation failure requires reconciliation; no automatic success.')
        try:
            self.revalidate(done)
        except (Refusal, OSError, KeyError, ValueError):
            if done:
                self.verification_failures = ['purge_preservation_verification_failed']
            raise

    def publish_removal(self, step):
        """Called only after the original-scope independent effect proof.

        A failed preservation check cannot suppress the proven removal. Do
        not manufacture parent timestamp attribution when that check failed.
        """
        try:
            directories = {} if self.verification_failures else self.directory_result(step)
        finally:
            self.done.add(step)
        self.record.append('result', dict(step=step, directories=directories))

    def directory_result(self, step):
        if self.steps[step]['kind'] != 'unlink':
            return {}
        parent = self.steps[step]['path']
        parent = str(Path(parent).parent)
        return {} if fs.safely_absent(parent) else {parent: fs.observe(parent, tree=False)['']}

    def directory_expected(self, path, record, done):
        expected, _ = super().directory_expected(path, record, done)
        # Accounting can already include an independently proven effect whose
        # result write failed. Parent attribution still depends on the durable
        # ledger, not on that in-memory removal count.
        recorded = {e['payload']['step'] for e in self.record.events if e['event'] == 'result'}
        own_change = any(self.steps[i]['kind'] == 'unlink' and str(Path(self.steps[i]['path']).parent) == path
                         for i in done - recorded)
        return expected, own_change

    def snapshots(self, done):
        removed = {self.steps[i]['path'] for i in done if self.steps[i]['kind'] == 'unlink'}
        current = self.collector.snapshots(self.base)
        for root, original in self.base['trees'].items():
            expected = {name: record for name, record in original.items() if str(Path(root)/name) not in removed}
            if set(current[root]) != set(expected):
                raise Refusal('Purge membership drift; no new or smaller removal scope is inferred.')
            for name, record in expected.items():
                self.compare_record(str(Path(root)/name), record, current[root][name], done)
        for raw in removed:
            if not fs.safely_absent(raw):
                raise uninstall.UnknownOutcome('A replacement exists at a removed state path.')
        return current

    def prior_integrity(self):
        prior = journal.root(self.layout)/self.base['prior_id']
        actual = {p.name: digest(read_file(p, journal.LIMIT, protected=True, mode=0o600)) for p in sorted(prior.iterdir())}
        if actual != self.base['plan_proofs']['prior']:
            raise Refusal('Original Uninstall evidence changed after Purge authorization.')
        for ident, proof in self.base['plan_proofs']['ancestry'].items():
            root = journal.root(self.layout)/ident
            actual = {p.name: digest(read_file(p, journal.LIMIT, protected=True, mode=0o600)) for p in sorted(root.iterdir())}
            if actual != proof:
                raise Refusal('Prior Purge lineage changed after separate successor approval.')
            old_plan, _ = journal.read(self.layout, ident)
            maintenance.verify(self.layout, old_plan['executor'])
        maintenance.verify(self.layout, self.base['original_plan']['executor'])
        self.collector.runtime(self.base)

    def volume_receipt(self, step):
        commands = [e['payload'] for e in self.record.events
                    if e['event'] == 'command' and e['payload'].get('step') == step]
        return bool(commands and commands[-1].get('state') == 'settled'
                    and commands[-1].get('returncode') == 0)

    def guard_settled(self, step):
        if self.steps[step]['kind'] == 'remove-volume':
            commands = [e for e in self.record.events if e['event'] == 'command' and e['payload'].get('step') == step]
            # The Docker volume API exposes no job reconciliation primitive.
            # A failed/disconnected CLI may have delivered the request. Even
            # seeing the original volume still present is not proof that no
            # daemon effect remains pending; do not resend the request.
            if commands and not self.volume_receipt(step):
                raise uninstall.UnknownOutcome('Volume manager request lacks durable success settlement; no automatic retry.')
        super().guard_settled(step)

    def pg(self, done):
        current = self.collector.database(self.base['values'])
        original = self.base['postgres']
        if current['daemon'] != original['daemon'] or current['endpoint'] != original['endpoint']:
            raise Refusal('Purge daemon/context changed.')
        removed = [i for i in done if self.steps[i]['kind'] == 'remove-volume']
        if removed:
            if current['volume'] is not None:
                raise uninstall.UnknownOutcome('A volume exists under the removed name; replacement is never authorized.')
            if not self.volume_receipt(removed[0]):
                raise uninstall.UnknownOutcome('Absent volume lacks durable exact-command success evidence.')
            mountpoint = original['volume']['identity']['mountpoint']
            if not fs.safely_absent(mountpoint):
                raise uninstall.UnknownOutcome('Original volume storage path remains or was replaced.')
        elif current != original:
            raise Refusal('Original volume identity/ownership/storage changed before its approved effect.')
        elif 'database' in self.plan['scope']['categories']:
            self.collector.database_isolation(self.base)
        return current

    def authority(self):
        if (not envelopes(self.plan, self.base)
                or self.plan['plan_id'] != inventory.fingerprint(self.plan, self.base['plan_proofs'])):
            raise Refusal('Original approved Purge scope/policy changed; no rebaseline or reduced plan is accepted.')
        if self.plan['executor'] != maintenance.identity()['sha256']:
            raise Refusal('Purge executor differs from approved plan.')
        maintenance.verify(self.layout, self.plan['executor'])

    def revalidate(self, done):
        self.authority()
        self.prior_integrity()
        if self.plan['blocked_actions'] or self.plan['blockers']:
            raise Refusal('Mandatory Purge action is blocked; terminal success is forbidden.')
        self.collector.verify_backup_boundary(self.base)
        for item in self.plan['preexisting_absent']:
            if not fs.safely_absent(item['identity']):
                raise Refusal('An entry appeared at an approved initially absent path.')
        _, removed = self.expected_files(done)
        for raw, proof in self.base['plan_proofs']['anchors'].items():
            if raw in removed:
                continue
            if {k:v for k,v in fs.identity(Path(raw).lstat()).items() if k != 'nlink'} != proof:
                raise Refusal('Purge path ancestry was replaced.')
        for root, original in self.base['mounts'].items():
            if fs.mount_identity(root) != original:
                raise Refusal('Purge mount relationships changed.')
        expected, _ = self.expected_files(done)
        for raw, record in expected.items():
            fs.trusted_parents(Path(raw))
            fs.no_mount(raw)
            if fs.inspect(raw) != record:
                raise Refusal('Remaining original state resource was replaced/changed.')
        self.collector.state_consumers(self.base['values'], expected)
        self.collector.residual_isolation(self.base, expected)
        self.snapshots(done)
        self.pg(done)
        if shutil.disk_usage(self.layout.state).free < 4*1024*1024:
            raise Refusal('Insufficient durable Purge journal capacity.')

    def after(self, step, done):
        action = self.steps[step]
        if action['kind'] == 'unlink':
            return fs.safely_absent(action['path'])
        if action['kind'] == 'remove-volume':
            current = self.collector.database(self.base['values'])
            if current['volume'] is not None:
                if current != self.base['postgres']:
                    raise uninstall.UnknownOutcome('Volume replacement after removal intent; no retry.')
                if self.volume_receipt(step):
                    raise uninstall.UnknownOutcome('Manager success conflicts with a still-present volume; no repeat.')
                return False
            # Docker exposes names, not immutable volume IDs. Neither absence nor
            # a released CLI lock proves which command completed. A crash before
            # durable rc=0 settlement is intentionally NOT auto-reconciled.
            if not self.volume_receipt(step):
                raise uninstall.UnknownOutcome('Volume absent without durable command settlement; operator reconciliation required.')
            self.pg(done | {step})
            return True
        raise Refusal('Unknown Purge step.')

    def effect(self, step):
        # Also covers appearance after durable intent, before the actual effect.
        self.collector.verify_backup_boundary(self.base)
        action = self.steps[step]
        if action['kind'] == 'unlink':
            expected, _ = self.expected_files(self.done)
            fs.remove_exact(action['path'], expected[action['path']])
        else:
            from postgres import uninstall as a7
            # Recheck as close as possible to the manager call. Host-global/A7
            # locks plus the acknowledged maintenance window exclude concurrent
            # authorized lifecycle changes; hostile concurrent root is excluded.
            self.pg(self.done)
            self.run(['docker', '--context', 'default', *a7.purge_command(self.base['postgres'])], step)

    def verify_terminal(self, done):
        if done != set(range(len(self.steps))):
            raise Refusal('Original approved Purge steps are incomplete.')
        self.check_preservation(done)
        return True

    def result(self, status):
        removed = {self.steps[i].get('path', self.base['values']['CRAFTCORE_PG_VOLUME']) for i in self.done}
        incomplete = [dict(type='filesystem' if action['kind'] == 'unlink' else 'docker-volume',
                           identity=action.get('path', self.base['values']['CRAFTCORE_PG_VOLUME']),
                           reason_code='approved-step-incomplete')
                      for i, action in enumerate(self.steps) if i not in self.done]
        return dict(format=RESULT, operation='purge', policy=POLICY,
            status=status, operation_id=self.record.ident, plan_id=self.plan['plan_id'],
            categories=self.plan['scope']['categories'], completed_steps=len(self.done), required_steps=len(self.steps),
            removal_complete=status in {'purged', 'verified'}, preserve=self.plan['preserve'],
            removed=[dict(r) for r in self.plan['remove'] if r['identity'] in removed],
            preexisting_absent=self.plan['preexisting_absent'], exclusions=self.plan['exclusions'],
            containing_directories=self.plan['containing_directories'], blocked_actions=self.plan['blocked_actions'],
            incomplete_actions=incomplete, residuals=self.plan['residuals'],
            observations=self.plan['observations'] + (['Preservation verification incomplete; original-scope reconciliation required.']
                if self.verification_failures else []),
            verification_failures=list(self.verification_failures),
            pending_result_steps=sorted(self.done - {e['payload']['step'] for e in self.record.events if e['event'] == 'result'}),
            official_cli=str(maintenance.target(self.layout, self.plan['executor'])/'scripts/craftcore'))

    def execute(self):
        pending = self.pending_step()
        try:
            self.authority()
            for step, action in enumerate(self.steps):
                if step in self.done:
                    continue
                if pending is not None and pending != step:
                    raise uninstall.UnknownOutcome('Purge pending step differs from original ordering.')
                self.guard_settled(step)
                if pending == step and self.after(step, self.done):
                    pass
                else:
                    self.check_preservation(self.done)
                    if pending is None:
                        self.record.append('data_removal')
                        self.record.append('intent', dict(step=step))
                        pending = step
                    self.effect(step)
                    if not self.after(step, self.done):
                        raise uninstall.UnknownOutcome('Purge effect postcondition is unverified.')
                if action['kind'] == 'unlink':
                    # Keep the existing own-parent attribution check before
                    # accepting its ledger; volume results need no such ledger.
                    self.check_preservation(self.done | {step})
                self.publish_removal(step)
                pending = None
                self.check_preservation(self.done)
            self.record.append('verification')
            self.verify_terminal(self.done)
            summary = dict(format=DESCRIPTOR, operation='purge', policy=POLICY,
                operation_id=self.record.ident, plan_id=self.plan['plan_id'], prior_uninstall=self.base['prior_id'],
                status='purged', categories=self.plan['scope']['categories'], preserve=self.plan['preserve'],
                tool_sha256=self.plan['executor'], scope_id=self.plan['scope_id'], profile=self.plan['profile'],
                instance=self.base['source_state']['instance'], source_provenance=self.plan['installation_identity'],
                baseline_sha256=self.record.baseline_hash,
                residuals=self.plan['residuals'], containing_directories=self.plan['containing_directories'],
                exclusions=self.plan['exclusions'], preexisting_absent=self.plan['preexisting_absent'],
                removed=self.result('purged')['removed'], blocked_actions=self.plan['blocked_actions'],
                verification='independently-observed', recovery_material_retained=True)
            checksum = self.record.component('descriptor.json', summary)
            self.record.append('purged', {'descriptor.json': checksum})
            return self.result('purged'), 0
        except BaseException as error:
            status = ('unknown_outcome' if isinstance(error, uninstall.UnknownOutcome) and not self.verification_failures
                      else ('partial' if self.done else 'blocked'))
            # A signal can arrive after durable result publication but before
            # the in-memory cursor advances. Never append a second result.
            if pending is not None and any(e['event'] == 'result' and e['payload']['step'] == pending for e in self.record.events):
                self.done.add(pending)
                pending = None
                status = 'partial'
            if pending is not None:
                try:
                    self.authority()
                    self.guard_settled(pending)
                    if self.after(pending, self.done):
                        if self.steps[pending]['kind'] == 'unlink':
                            try:
                                self.check_preservation(self.done | {pending})
                            except (Refusal, OSError, KeyError, ValueError):
                                pass  # Publish removal without an unverified ledger.
                        self.publish_removal(pending)
                        status = 'partial'
                        self.check_preservation(self.done)
                    else:
                        self.check_preservation(self.done)
                except BaseException:
                    # A pending volume intent without ANY manager dispatch is
                    # not an ambiguous destructive effect. Boundary drift can
                    # block this action even after its durable intent exists.
                    undispatched_volume = (self.steps[pending]['kind'] == 'remove-volume'
                        and not any(e['event'] == 'command' and e['payload'].get('step') == pending
                                    for e in self.record.events))
                    status = ('partial' if self.done else 'blocked') if pending in self.done or undispatched_volume else 'unknown_outcome'
            try:
                self.record.append(status, dict(reason='purge_preservation_verification_failed' if self.verification_failures
                    else 'purge_effect_or_evidence_unsettled', completed_step_count=len(self.done), proven_steps=sorted(self.done)))
            except BaseException:
                pass
            return self.result(status), 1


def execute_plan(collector, plan, approval, *, resume=None):
    from postgres import provision as pg
    if plan.get('operation') != 'purge' or plan.get('policy') != POLICY or plan.get('blockers') or plan.get('blocked_actions'):
        raise Refusal('Ordinary approval cannot execute Purge.')
    with lifecycle_lock():
        journal.interlock(collector.layout, active=resume, allow_preserved=True)
        if resume:
            record = journal.Journal(collector.layout, resume)
            if record.plan != plan:
                raise Refusal('Resume differs from original Purge plan.')
            base = record.baseline()
        else:
            base = collector.private
        with pg.instance_lock(base['values']['CRAFTCORE_PG_PROJECT']):
            if not resume:
                fresh = collector.plan(data=','.join(plan['scope']['categories']))
                if fresh['plan_id'] != plan['plan_id'] or fresh['blockers']:
                    raise Refusal('Purge scope changed under lock; new preview/approval required.')
                record = journal.Journal.create(collector.layout, plan, approval, collector.private)
                record.append('preflight_verified')
            if record.events[-1]['event'] == 'purged':
                return verify(record.ident, layout=collector.layout, collector=collector)
            return Executor(record, collector).execute()


def verify(ident, *, layout=LAYOUT, collector=None):
    record = journal.Journal(layout, ident)
    worker = Executor(record, collector)
    try:
        worker.authority()
        pending = worker.pending_step()
        if pending is not None:
            worker.guard_settled(pending)
            if worker.after(pending, worker.done):
                # Read-only reconciliation reports a proven effect, but never
                # publishes a result or fabricates terminal journal settlement.
                worker.done.add(pending)
        for step in range(len(worker.steps)):
            worker.guard_settled(step)
        worker.verify_terminal(worker.done)
        descriptor = journal.read_component(record.path/'descriptor.json')
        if (record.events[-1]['event'] != 'purged' or descriptor.get('operation') != 'purge'
                or descriptor.get('format') != DESCRIPTOR
                or descriptor.get('policy') != POLICY or descriptor.get('status') != 'purged'
                or descriptor.get('plan_id') != record.plan['plan_id']
                or descriptor.get('operation_id') != ident
                or descriptor.get('tool_sha256') != record.plan['executor']
                or descriptor.get('scope_id') != record.plan['scope_id']
                or descriptor.get('prior_uninstall') != worker.base['prior_id']
                or descriptor.get('preserve') != record.plan['preserve']
                or descriptor.get('baseline_sha256') != record.baseline_hash
                or descriptor.get('verification') != 'independently-observed'
                or any(descriptor.get(key) != record.plan[key] for key in
                       ('residuals', 'containing_directories', 'exclusions', 'preexisting_absent', 'blocked_actions'))
                or descriptor.get('removed') != worker.result('verified')['removed']
                or descriptor.get('categories') != record.plan['scope']['categories']):
            raise Refusal('Purge terminal evidence missing.')
        result, code = worker.result('verified'), 0
    except uninstall.UnknownOutcome:
        result, code = worker.result('blocked' if worker.verification_failures else 'unknown_outcome'), 1
    except (Refusal, OSError, KeyError, ValueError):
        result, code = worker.result('blocked'), 1
    result['format'] = VERIFICATION
    return result, code


def command(args, argv, *, layout=LAYOUT):
    LAYOUT = layout
    collector = Inventory(layout)
    ident = args.resume
    if ident:
        plan, events = journal.read(LAYOUT, ident)
        if plan.get('operation') != 'purge':
            raise Refusal('Purge cannot resume an ordinary Uninstall operation.')
    else:
        plan = collector.plan(data=args.data)
        if args.format == 'text' or args.dry_run or plan['blockers']:
            uninstall.emit(plan, args.format)
        if plan['blockers']:
            return 1
        if args.dry_run:
            return 0
    consent = approve(plan, args.plan, args.yes, args.acknowledge_data_loss)
    if consent is None:
        uninstall.emit(dict(format=RESULT, operation='purge', policy=POLICY, status='cancelled'), args.format)
        return 1
    maintenance.ensure_executor(LAYOUT, plan['executor'], argv)
    value, code = execute_plan(collector, plan, consent, resume=ident)
    uninstall.emit(value, args.format)
    return code
