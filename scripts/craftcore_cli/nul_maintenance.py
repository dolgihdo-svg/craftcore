"""Explicit setup and verification of the inactive, release-independent CLI."""
from __future__ import annotations
import os
from pathlib import Path
import re
import sys
from .common import ENV, LAYOUT, Refusal, digest, encoded, parse_json, read_file, secure
from .install import directory, new_file, lifecycle_lock, sync_directory
from . import nul_files as fs


def sources():
    scripts = Path(__file__).resolve().parents[1]
    names = ['scripts/craftcore', 'scripts/postgres/provision.py', 'scripts/postgres/uninstall.py',
             'scripts/postgres/init-installation.sh', 'scripts/postgres/installation.override.yml',
             *('scripts/craftcore_cli/' + p.name for p in sorted((scripts / 'craftcore_cli').glob('*.py')) if p.name != 'nul_legacy_source.py')]
    return scripts.parent, names


def identity():
    base, names = sources()
    records = {n: digest(read_file(base / n, 2 * 1024 * 1024)) for n in names}
    return dict(format='craftcore-maintenance-tool-v1', sha256=digest(encoded(records)), files=records)


def target(layout, tool):
    if not re.fullmatch('[0-9a-f]{64}', tool):
        raise Refusal('Invalid maintenance tool identity.')
    return layout.state / 'lifecycle/tools' / tool


def verify(layout, tool):
    base = target(layout, tool)
    secure(base, directory=True, mode=0o700)
    manifest = parse_json(read_file(base / 'manifest.json', 1024 * 1024, protected=True, mode=0o600))
    if (set(manifest) != {'format', 'sha256', 'files', 'provenance'}
            or manifest['format'] != 'craftcore-maintenance-tool-v1' or manifest['sha256'] != tool
            or digest(encoded(manifest['files'])) != tool):
        raise Refusal('Maintenance manifest identity mismatch.')
    provenance = manifest['provenance']
    if (set(provenance) != {'format', 'tool_sha256', 'source_revision', 'review_reference', 'publisher'}
            or provenance['format'] != 'craftcore-maintenance-provenance-v1' or provenance['tool_sha256'] != tool
            or not re.fullmatch('[0-9a-f]{40}', provenance['source_revision'])
            or any(not isinstance(provenance[k], str) or not 1 <= len(provenance[k]) <= 1024 for k in ('review_reference', 'publisher'))):
        raise Refusal('Maintenance provenance/review reference is incomplete.')
    observed = fs.snapshot(base)
    allowed = {'manifest.json', ''}
    for raw, checksum in manifest['files'].items():
        path = Path(raw)
        if (path.is_absolute() or str(path) != raw or '..' in path.parts
                or not raw.startswith('scripts/') or not re.fullmatch('[0-9a-f]{64}', checksum)):
            raise Refusal('Unsafe maintenance manifest member.')
        allowed.add(raw)
        allowed.update(str(p) for p in path.parents if str(p) != '.')
        record = observed.get(raw, {})
        mode = 0o700 if raw == 'scripts/craftcore' else 0o600
        if (record.get('type') != 'file' or record.get('sha256') != checksum or record.get('mode') != mode
                or record.get('uid') != 0 or record.get('gid') != 0):
            raise Refusal('Maintenance code integrity/permissions failed.')
    if set(observed) != allowed or any(r['uid'] != 0 or r['gid'] != 0 or r['type'] == 'link' for r in observed.values()):
        raise Refusal('Unknown or unsafe maintenance bundle member.')
    for name, record in observed.items():
        if record['type'] == 'directory' and record['mode'] != 0o700:
            raise Refusal('Maintenance directory permissions failed.')
    return base / 'scripts/craftcore'


def prepare(provenance_file, checksum, *, confirmed=False, layout=LAYOUT):
    if os.geteuid() != 0 or not confirmed:
        raise Refusal('Maintenance setup requires root and separate explicit --yes authorization.')
    raw = read_file(fs.canonical(provenance_file), 65536, protected=True)
    if digest(raw) != checksum:
        raise Refusal('Maintenance provenance checksum mismatch; publisher trust must be checked independently.')
    provenance = parse_json(raw)
    tool = identity()
    if provenance.get('tool_sha256') != tool['sha256']:
        raise Refusal('Provenance does not bind this exact official tool.')
    # Validate the entire provenance before any mkdir or publication.
    if (set(provenance) != {'format', 'tool_sha256', 'source_revision', 'review_reference', 'publisher'}
            or provenance['format'] != 'craftcore-maintenance-provenance-v1'
            or not re.fullmatch('[0-9a-f]{40}', provenance.get('source_revision', ''))
            or any(not isinstance(provenance.get(k), str) or not 1 <= len(provenance[k]) <= 1024 for k in ('review_reference', 'publisher'))):
        raise Refusal('Explicit trusted provenance and review reference are required; SHA-256 is not publisher authentication.')
    source, names = sources()
    for name in names:
        secure(source / name)
    from . import nul_journal as journal
    with lifecycle_lock():
        journal.interlock(layout, allow_preserved=True)
        secure(layout.state, directory=True, mode=0o700)
        directory(layout.state / 'lifecycle', 0o700)
        directory(layout.state / 'lifecycle/tools', 0o700)
        base = target(layout, tool['sha256'])
        if base.exists() or base.is_symlink():
            return verify(layout, tool['sha256'])
        directory(base, 0o700)
        for name in names:
            path = base / name
            for parent in reversed(path.relative_to(base).parents):
                directory(base / parent, 0o700)
            data = read_file(source / name, 2 * 1024 * 1024, protected=True)
            if digest(data) != tool['files'][name]:
                raise Refusal('Source tool changed during setup; incomplete bundle retained for inspection.')
            new_file(path, data, 0o700 if name == 'scripts/craftcore' else 0o600)
        new_file(base / 'manifest.json', encoded(dict(tool, provenance=provenance)), 0o600)
        return verify(layout, tool['sha256'])


def ensure_executor(layout, tool, argv):
    launcher = verify(layout, tool)
    if Path(__file__).resolve() == launcher.parent / 'craftcore_cli/nul_maintenance.py':
        if identity()['sha256'] != tool:
            raise Refusal('Running maintenance code differs from approved plan.')
        os.chdir('/')
        return launcher
    # No journal/effect has been created before this trusted handoff.
    os.execve('/usr/bin/python3', ['/usr/bin/python3', '-I', '-B', str(launcher), *argv], ENV)
    raise Refusal('Protected executor handoff did not complete.')
