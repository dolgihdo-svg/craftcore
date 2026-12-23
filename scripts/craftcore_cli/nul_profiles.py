"""Fixed-profile source and generated-artifact classification, never execution."""
from __future__ import annotations
from pathlib import Path
import re
from .common import Refusal, digest, parse_json, read_file, secure
from . import nul_files as fs

# Public releases do not carry operator-specific legacy compatibility data.
LEGACY = 'legacy'
GENERATED = ('.venv', 'apps/mcp-adapter/.venv', '.build-venv', 'node_modules',
             'apps/codex-acp-bridge/node_modules', 'apps/web/dist-public',
             'apps/mcp-adapter/build', 'apps/mcp-adapter/craftcore_mcp_adapter.egg-info')
SESSION = 'apps/server/.telegram_mtproto_session'
GENERATED_RECEIPT_LIMIT = 48 * 1024 * 1024


def legacy_state(layout):
    raise Refusal('Legacy native compatibility is unsupported in public releases; use a separately approved exact-scope manual procedure.')


def workspace_mappings(layout):
    path = layout.state / 'platform/projects.json'
    if not path.exists() and not path.is_symlink():
        return []
    registry = parse_json(read_file(path, 16 * 1024 * 1024))
    if not isinstance(registry, dict) or set(registry) != {'projects'} or not isinstance(registry['projects'], list):
        raise Refusal('Unsupported Projects/Workspace registry; preserve it unchanged.')
    result, identities, paths = [], set(), []
    for project in registry['projects']:
        if not isinstance(project, dict) or not isinstance(project.get('id'), str) or not isinstance(project.get('workspaces'), list):
            raise Refusal('Unknown Project mapping.')
        for workspace in project['workspaces']:
            if not isinstance(workspace, dict) or not isinstance(workspace.get('id'), str):
                raise Refusal('Unknown Workspace mapping.')
            raw = workspace.get('path')
            if not isinstance(raw, str):
                raise Refusal('Unknown Workspace path.')
            target = fs.canonical(raw)
            if target.resolve(strict=True) != target or not target.is_dir():
                raise Refusal('Workspace has missing/aliased storage; mapping must be resolved independently.')
            ident = (project['id'], workspace['id'])
            if ident in identities or target in paths:
                raise Refusal('Duplicate Workspace identity or storage mapping.')
            if any(target == p or target in p.parents or p in target.parents for p in (layout.config, layout.backups, layout.state / 'lifecycle')):
                raise Refusal('Workspace overlaps protected lifecycle/configuration storage.')
            identities.add(ident)
            paths.append(target)
            result.append(dict(project_id=ident[0], workspace_id=ident[1], path=str(target)))
    return sorted(result, key=lambda r: (r['project_id'], r['workspace_id']))



def source_identity(state):
    fields = ('release', 'archive_sha256', 'inputs_sha256')
    if 'package_sha256' in state:
        fields += ('package_sha256',)
    return {k: state[k] for k in fields}


def membership_path(layout, state):
    # Fixed protected location; never selected by release contents or argv.
    from .common import encoded
    return layout.config / 'install-logs' / ('generated-' + digest(encoded(source_identity(state))) + '.json')


def partial_membership_path(layout, state):
    return membership_path(layout, state).with_suffix('.partial.json')


def artifact_limit(layout, state, path):
    if path in (membership_path(layout, state), partial_membership_path(layout, state)):
        return GENERATED_RECEIPT_LIMIT
    # Upgrade retains prior immutable receipts. Their existing protected hash
    # reference authorizes a bounded read, never adoption or active membership.
    reference = state.get('artifacts', {}).get(str(path))
    if (path.parent == layout.config / 'install-logs'
            and re.fullmatch(r'generated-[0-9a-f]{64}(?:\.partial)?\.json', path.name)
            and isinstance(reference, dict) and set(reference) == {'mode', 'sha256'}
            and type(reference['mode']) is int and reference['mode'] == 0o600
            and isinstance(reference['sha256'], str)
            and re.fullmatch(r'[0-9a-f]{64}', reference['sha256'])):
        return GENERATED_RECEIPT_LIMIT
    return 1024 * 1024


def source_records(release, state, records):
    expected = state['files']
    from .common import encoded
    if digest(encoded(expected)) != state.get('inputs_sha256'):
        raise Refusal('Source inventory does not match its installation identity.')
    for name, proof in expected.items():
        record = records.get(name, {})
        if (record.get('type') != 'file' or record.get('sha256') != proof['sha256']
                or record.get('mode') != proof['mode']):
            raise Refusal('Source bytes/mode differ from the independently mapped source inventory.')
    return expected


def owned_record(release, name, record, uid):
    fs.canonical(release / name)
    if record['uid'] != uid or record['gid'] != uid or (record['type'] != 'link' and record['mode'] & 0o022):
        raise Refusal('Application ownership or writable permissions drift.')
    if record['type'] == 'link':
        path = release / name
        target = path.resolve(strict=True)
        if release not in target.parents and not (path.name in {'python', 'python3', 'python3.12'} and target == Path('/usr/bin/python3.12')):
            raise Refusal('Unverified generated link; external Python/modules remain outside removal scope.')


def generated_receipt(release, state, layout, proofs=None, *, partial=False):
    path = partial_membership_path(layout, state) if partial else membership_path(layout, state)
    reference = state.get('artifacts', {}).get(str(path))
    if reference is None:
        return {}  # Absence is not permission to snapshot/adopt existing output.
    raw = read_file(path, GENERATED_RECEIPT_LIMIT, protected=True, mode=0o600)
    if reference != dict(sha256=digest(raw), mode=0o600):
        raise Refusal('Generated membership receipt differs from the installation artifact reference.')
    receipt = parse_json(raw)
    if (not isinstance(receipt, dict) or set(receipt) != {'format', 'origin', 'source', 'members'}
            or receipt['format'] != ('craftcore-generated-partial-v1' if partial else 'craftcore-generated-membership-v1')
            or receipt['origin'] != 'exclusive-installer-build-v1'
            or receipt['source'] != source_identity(state) or not isinstance(receipt['members'], dict)):
        raise Refusal('Unsupported or source-mismatched generated membership evidence.')
    source_parents = {str(p) for n in state['files'] for p in Path(n).parents} | {''}
    for name, record in receipt['members'].items():
        if (not isinstance(name, str) or not name or str(Path(name)) != name
                or Path(name).is_absolute() or '..' in Path(name).parts
                or name in state['files'] or name in source_parents
                or not isinstance(record, dict) or record.get('type') not in {'file', 'directory', 'link'}):
            raise Refusal('Invalid generated membership record.')
        fs.canonical(release / name)
    if proofs is not None:
        proofs[str(path)] = fs.inspect(path)
    return receipt['members']


def begin_generated(installer):
    """Producer boundary, called BEFORE the first build/install command.

    This is not an adoption API: unknown occupied trees cannot be recaptured.
    Installer/Upgrade already hold their lifecycle lock and verify source/tools.
    """
    if getattr(installer, '_generated_started', False):
        return True
    release, state = installer.release, installer.state
    if not getattr(installer, '_generated_upgrade', False):
        from .install import load_state
        if state.get('phase') != 'installing' or state.get('pending') != 'dependencies' or load_state(installer.layout) != state:
            raise Refusal('Generated membership can only originate in the active dependency installation step.')
    path = membership_path(installer.layout, state)
    if str(path) in state.get('artifacts', {}):
        strict_classify_release(release, state, layout=installer.layout)
        return False  # Retry after durable receipt publication: no rebuild.
    if path.exists() or path.is_symlink():
        raise Refusal('Unsettled generated receipt publication; no recapture or overwrite.')
    partial = partial_membership_path(installer.layout, state)
    has_partial = str(partial) in state.get('artifacts', {})
    if not has_partial and (partial.exists() or partial.is_symlink()):
        raise Refusal('Unsettled partial build evidence; no recapture or overwrite.')
    records = fs.snapshot(release)
    expected = source_records(release, state, records)
    parents = {str(p) for name in expected for p in Path(name).parents if str(p) != '.'} | {''}
    members = generated_receipt(release, state, installer.layout, partial=True) if has_partial else {}
    actual = fs.semantic({n: r for n, r in records.items() if n not in expected and n not in parents})
    if actual != members:
        raise Refusal('Dependency output is not pristine; unknown/pre-existing files cannot become build-owned.')
    for name, record in records.items():
        owned_record(release, name, record, 0)
    installer._generated_started = True
    installer._generated_source = source_identity(state)
    return True


def checkpoint_generated(installer):
    """Record a settled interruption of this process's verified clean build.

    Never called to adopt existing outputs on entry. An unknown command outcome
    keeps its guard and cannot publish recovery evidence. Hard crashes between
    publications fail closed; neither stale nor missing proofs are recaptured.
    """
    if (not getattr(installer, '_generated_started', False)
            or getattr(installer, '_generated_upgrade', False)
            or installer.state.get('command_guard') is not None):
        return
    if installer._generated_source != source_identity(installer.state):
        raise Refusal('Partial build source identity changed.')
    from .common import encoded
    from .install import new_file, save_state, sync_directory
    import os
    records = fs.snapshot(installer.release)
    expected = source_records(installer.release, installer.state, records)
    parents = {str(p) for name in expected for p in Path(name).parents if str(p) != '.'} | {''}
    for name, record in records.items():
        owned_record(installer.release, name, record, 0)
    members = fs.semantic({n: r for n, r in records.items() if n not in expected and n not in parents})
    raw = encoded(dict(format='craftcore-generated-partial-v1', origin='exclusive-installer-build-v1',
                       source=source_identity(installer.state), members=members))
    if len(raw) > GENERATED_RECEIPT_LIMIT:
        raise Refusal('Partial generated membership evidence exceeds its bound.')
    path = partial_membership_path(installer.layout, installer.state)
    if str(path) in installer.state.get('artifacts', {}):
        generated_receipt(installer.release, installer.state, installer.layout, partial=True)
    elif path.exists() or path.is_symlink():
        raise Refusal('Unsettled partial evidence publication; no overwrite.')
    temporary = path.with_suffix('.next.json')
    new_file(temporary, raw, 0o600)
    os.replace(temporary, path)
    sync_directory(path.parent)
    installer.state['artifacts'][str(path)] = dict(sha256=digest(raw), mode=0o600)
    save_state(installer.layout, installer.state)
    installer._generated_started = False


def finish_generated(installer):
    """Publish exact output of the exclusive, verified build before activation.

    Not callable against an existing installation without the in-process clean
    start proof. No CLI flag, adoption or mutable RECORD grants this authority.
    Normal Install persists the artifact reference with its step result;
    Upgrade carries it to target-state only at its existing switch boundary.
    """
    if (not getattr(installer, '_generated_started', False)
            or installer._generated_source != source_identity(installer.state)
            or installer.state.get('command_guard') is not None):
        raise Refusal('Generated membership lacks a settled exclusive build origin.')
    records = fs.snapshot(installer.release)
    expected = source_records(installer.release, installer.state, records)
    parents = {str(p) for name in expected for p in Path(name).parents if str(p) != '.'} | {''}
    for name, record in records.items():
        owned_record(installer.release, name, record, 0)
    members = fs.semantic({n: r for n, r in records.items() if n not in expected and n not in parents})
    from .common import encoded
    from .install import new_file
    receipt = dict(format='craftcore-generated-membership-v1', origin='exclusive-installer-build-v1',
                   source=source_identity(installer.state), members=members)
    raw = encoded(receipt)
    if len(raw) > GENERATED_RECEIPT_LIMIT:
        raise Refusal('Generated membership evidence exceeds its bound.')
    path = membership_path(installer.layout, installer.state)
    new_file(path, raw, 0o600)
    installer.state.setdefault('artifacts', {})[str(path)] = dict(sha256=digest(raw), mode=0o600)
    installer._generated_started = False
    return path


def strict_classify_release(release, state, *, legacy=False, preserve=(), layout=None, membership_proofs=None):
    from .common import LAYOUT
    layout = layout or LAYOUT
    records = fs.snapshot(release)
    uid = 1000 if legacy else 0
    if records['']['uid'] != uid or records['']['gid'] != uid:
        raise Refusal('Release ownership differs from the exact profile.')
    if legacy:
        # No fabricated modern install receipt or mutable local manifest for the
        # legacy profile. Only its independent source mapping is authority.
        expected = state['files']
        for name, proof in expected.items():
            record = records.get(name, {})
            if record.get('type') != 'file' or record.get('sha256') != proof['sha256'] or record.get('mode') != proof['mode']:
                raise Refusal('Legacy source mapping differs.')
        members = {}
    else:
        expected = source_records(release, state, records)
        members = generated_receipt(release, state, layout, membership_proofs)
    kept = set()
    for path in preserve:
        path = Path(path)
        if path == release:
            raise Refusal('A whole application release cannot also be a Workspace.')
        if release in path.parents:
            relative = path.relative_to(release).as_posix()
            if any(n == relative or n.startswith(relative + '/') for n in expected):
                raise Refusal('Workspace/source ownership conflict inside the release.')
            kept.add(relative)
    if SESSION in records:
        kept.add(SESSION)
    if any(n.startswith(SESSION + '.') for n in records):
        raise Refusal('Ambiguous release-local session storage; inspect it without deletion.')
    for root in GENERATED:
        if root in records and records[root]['type'] != 'directory':
            raise Refusal('External virtual environment or generated-root link; never adopted as application storage.')
    # A build copy has independent, source-bound membership ONLY at this exact
    # transformation, with identical bytes; extensions and metadata names do not.
    copies = set()
    for name, record in records.items():
        prefix = 'apps/mcp-adapter/build/lib/'
        if name.startswith(prefix) and record['type'] == 'file':
            original = 'apps/mcp-adapter/' + name[len(prefix):]
            proof = expected.get(original)
            if proof and record['sha256'] == proof['sha256'] and record['mode'] == proof['mode']:
                copies.add(name)
    parents = {str(p) for name in set(expected) | set(members) | copies | kept for p in Path(name).parents if str(p) != '.'} | {''}
    removable, retained = {}, {}
    for name, record in records.items():
        if any(name == k or name.startswith(k + '/') for k in kept):
            retained[str(release / name)] = record
            continue
        if record['type'] == 'directory' and any(k.startswith(name + '/') or name == '' for k in kept):
            continue
        if name in members:
            if fs.semantic({name: record})[name] != members[name]:
                raise Refusal('Generated file differs from its trusted build/install membership evidence.')
        elif name not in expected and name not in copies and not (name in parents and record['type'] == 'directory'):
            raise Refusal('Unknown release entry without independent build/install membership; removal blocked.')
        owned_record(release, name, record, uid)
        removable[str(release / name)] = record
    # A missing item is not silently reinterpreted as an originally smaller build.
    for name in members:
        if name not in records:
            raise Refusal('Generated membership item is missing; no new smaller ownership scope.')
    for root in ('.venv', 'apps/mcp-adapter/.venv', '.build-venv'):
        if root in records:
            config = read_file(release / root / 'pyvenv.cfg', 16384).decode()
            if not re.search(r'^include-system-site-packages\s*=\s*false\s*$', config, re.M):
                raise Refusal('Application venv must not include global site packages.')
    return removable, retained


def classify_release(release, state, *, legacy=False, preserve=(), layout=None,
                     membership_proofs=None, details=None):
    """Selective consumer; producer/retry retains the original strict validator."""
    from .common import LAYOUT
    layout = layout or LAYOUT
    if legacy:
        raise Refusal('Legacy native compatibility is deferred under NUL R2; no adoption or retrospective receipt.')
    records = {} if fs.safely_absent(release) else fs.observe(release, content=False)
    expected = state['files']
    from .common import encoded
    if digest(encoded(expected)) != state.get('inputs_sha256'):
        raise Refusal('Source inventory does not match protected installation identity.')
    members = generated_receipt(release, state, layout, membership_proofs)
    kept = set()
    for raw in preserve:
        path = Path(raw)
        if path == release:
            raise Refusal('A whole application release cannot also be a Workspace.')
        if release in path.parents:
            name = path.relative_to(release).as_posix()
            if any(n == name or n.startswith(name + '/') for n in expected):
                raise Refusal('Workspace/source ownership conflict inside the release.')
            kept.add(name)
    if SESSION in records:
        kept.add(SESSION)
    # Ambiguous session sidecars are state, never disposable application bytes.
    kept.update(n for n in records if n.startswith(SESSION + '.'))
    source_parents = {str(p) for n in expected for p in Path(n).parents if str(p) != '.'} | {''}
    membership = dict(members, **expected)
    removable, retained, residuals, containing, absent, residual_membership = {}, {}, {}, {}, [], {}
    unsafe = set()
    for name, record in records.items():
        if record['type'] == 'directory' and (record.get('boundary') or record['uid'] != 0
                or record['gid'] != 0 or record['mode'] & 0o022):
            unsafe.add(name)
    def underneath(name, roots):
        return any(name == k or name.startswith(k + '/') or k == '' for k in roots)
    def description(name, reason, record, proof=None):
        return dict(type=record['type'], identity=str(release / name), reason_code=reason,
                    disposition='preserved', boundary=record.get('boundary', 'exact-entry'),
                    provenance=proof)
    for name, record in records.items():
        path = str(release / name)
        if underneath(name, kept):
            retained[path] = record
            continue
        proof = membership.get(name)
        prefix = 'apps/mcp-adapter/build/lib/'
        copy_proof = expected.get('apps/mcp-adapter/' + name[len(prefix):]) if name.startswith(prefix) else None
        if record['type']=='file' and (proof is not None or copy_proof is not None):
            try:
                checked = fs.inspect(release / name)
                if any(checked[k] != record[k] for k in ('dev','ino','type','mode','uid','gid','nlink')):
                    raise Refusal('Application entry identity changed during membership inspection.')
                record.update(sha256=checked['sha256'], size=checked['size'])
            except (Refusal, OSError):
                pass  # Unproven live bytes are never deletion authority.
        reference = ('source:' + state['inputs_sha256'] if name in expected else
                     'generated:' + str(membership_path(layout, state)) if name in members else None)
        matches = proof is not None and all(record.get(k) == v for k, v in proof.items())
        # Exact source-derived MCP build transformation remains independent proof.
        prefix = 'apps/mcp-adapter/build/lib/'
        if proof is None and name.startswith(prefix):
            original = copy_proof
            if original and all(record.get(k) == v for k, v in original.items()):
                matches, reference = True, 'source-copy:' + state['inputs_sha256']
        candidate = matches or (name in source_parents and record['type'] == 'directory')
        if candidate and not underneath(name, unsafe) and not record.get('xattrs') and not record.get('boundary'):
            try:
                fs.trusted_parents(release / name)
                strict = fs.inspect(release / name)
                evidence = proof or copy_proof
                if evidence and any(strict.get(k)!=v for k,v in evidence.items()):
                    raise Refusal('Application bytes changed between membership and exact selection.')
                fs.no_mount(release / name)
                if strict['type'] == 'link':
                    # Trusted raw target membership permits exact unlink without
                    # resolving even a dangling target; producer remains strict.
                    if strict['uid'] != 0 or strict['gid'] != 0:
                        raise Refusal('Application symlink ownership drift.')
                else:
                    owned_record(release, name, strict, 0)
                removable[path] = strict
                continue
            except (Refusal, OSError):
                reason = 'unsafe-application-boundary'
        elif proof is not None:
            reason = 'modified-application-entry'
        else:
            reason = 'unknown-entry'
        residuals[path] = description(name, reason, record, reference)
        if proof is not None:
            residual_membership[path] = dict(proof)
    for name in membership:
        if name not in records:
            opaque = bool(records.get('', {}).get('boundary')) or any((str(p) in records and (records[str(p)].get('boundary') or records[str(p)]['type'] != 'directory'))
                         for p in Path(name).parents if str(p) != '.')
            if not opaque and fs.safely_absent(release / name):
                absent.append(dict(type='filesystem', identity=str(release / name), reason_code='absent-before-plan',
                                   provenance='source' if name in expected else 'generated'))
            # A live opaque ancestor accounts for inaccessible membership instead
            # of inventing absence beneath a symlink/mount/ACL boundary.
    # Every ancestor of a preserved entry is a container, not a removable tree.
    protected = set(residuals) | set(retained)
    parents = {str(p) for raw in protected for p in Path(raw).parents if p == release or release in p.parents}
    # An unverified directory containing a proven removable leaf remains an
    # exact directory anchor, never a preserved subtree overlapping deletion.
    directory_anchors = {raw for raw,item in residuals.items() if item['type']=='directory'
                         and any(Path(raw) in Path(selected).parents for selected in removable)}
    parents.update(directory_anchors)
    for path in parents:
        name = Path(path).relative_to(release).as_posix()
        name = '' if name == '.' else name
        record = records.get(name)
        if record and record['type'] == 'directory':
            removable.pop(path, None)
            residuals.pop(path, None)
            containing[path] = dict(type='directory', identity=path,
                reason_code='unverified-directory-anchor' if path in directory_anchors else 'contains-preserved-entry',
                disposition='containing-directory')
    if details is not None:
        details.update(records=records, residuals=residuals, containing_directories=containing, preexisting_absent=absent,
                       residual_membership={p:r for p,r in residual_membership.items() if p in residuals})
    return removable, retained
