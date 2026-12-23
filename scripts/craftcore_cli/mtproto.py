"""Offline installed session layout and one-way stopped-writer relocation only."""
from __future__ import annotations
import os
from pathlib import Path
import sqlite3
from contextlib import closing
from .common import Refusal, digest, encoded, parse_json, read_file, secure
from .install import new_file, sync_directory, directory
from .backup_archive import entries, checksum

NAME = 'telegram_mtproto.session'
SUPPORTED_SCHEMA_SHA256 = '8d680383f62925cc18f3e9d32f933b831ec408f1cfbf42a0e571fa0207c2ad5c'
FILES = {NAME, NAME+'-wal', NAME+'-shm', NAME+'-journal'}


def snapshot(root, *, offline=False):
    secure(root, directory=True, mode=0o700)
    result = {}
    for path, rel, st in entries(root):
        if not rel:
            if st.st_gid != 0:
                raise Refusal('Session group differs from the verified root backend account.')
            continue
        if rel not in FILES:
            raise Refusal('Unsupported session SQLite sidecar or nested path.')
        secure(path, mode=0o600)
        if st.st_gid != 0:
            raise Refusal('Session group differs from the verified root backend account.')
        result[rel] = dict(sha256=checksum(path), size=st.st_size)
    if result and NAME not in result:
        raise Refusal('Partial session layout: authoritative SQLite file is missing.')
    if offline and result:
        # No recovery/checkpoint is attempted. immutable=1 cannot consume WAL;
        # refuse any state that could need recovery instead of silently losing it.
        if any(result.get(NAME+s, {}).get('size', 0) for s in ('-wal', '-journal')):
            raise Refusal('Session needs separately verified offline SQLite recovery; relocation refused.')
        before = dict(result)
        try:
            with closing(sqlite3.connect((root/NAME).as_uri()+'?mode=ro&immutable=1', uri=True)) as connection:
                if connection.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                    raise ValueError()
        except (sqlite3.Error, ValueError):
            raise Refusal('Offline session SQLite validation failed; no repair performed.') from None
        if snapshot(root) != before:
            raise Refusal('Session changed during offline validation.')
    return result


def _schema_fingerprint(root, *, supported=False):
    records = snapshot(root, offline=True)
    if not records:
        return None
    with closing(sqlite3.connect((root/NAME).as_uri()+'?mode=ro&immutable=1', uri=True)) as connection:
        schema = connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name").fetchall()
        user_version = connection.execute('PRAGMA user_version').fetchone()[0]
        if ({r[1] for r in schema if r[0]=='table'} != {'version','sessions','entities','sent_files','update_state'}
                or any(r[0] not in ('table','index') for r in schema)
                or connection.execute('SELECT version FROM version').fetchall() != [(8,)]):
            raise Refusal('Unsupported Telethon SQLite version/layout; no file migration is executed.')
    if snapshot(root) != records:
        raise Refusal('Session changed while reading its schema contract.')
    fingerprint = digest(encoded(dict(schema=schema, user_version=user_version)))
    if supported and fingerprint != SUPPORTED_SCHEMA_SHA256:
        raise Refusal('Unknown Telethon 1.44.0 session format; no migration or repair performed.')
    return fingerprint


def schema_fingerprint(root, *, supported=False):
    try:
        return _schema_fingerprint(root, supported=supported)
    except sqlite3.Error:
        raise Refusal('Session SQLite format is damaged or incompatible; no repair performed.') from None


def layout_check(layout, state, release):
    legacy = release/'apps/server/.telegram_mtproto_session'
    persistent = layout.state/'telegram-mtproto'
    record = layout.state/'upgrade/mtproto-relocation.json'
    if (layout.state/'upgrade/mtproto-relocation.next.json').exists() or (layout.state/'telegram-mtproto.stage').exists():
        raise Refusal('Partial session relocation exists; keep writers stopped and inspect private evidence. No retry.')
    if state.get('mtproto_retained_release') is not None and not (record.exists() or record.is_symlink()):
        raise Refusal('Retained session evidence is missing; no lifecycle continuation or fallback.')
    if state.get('mtproto_layout') == 'persistent-v1':
        snapshot(persistent)
        if legacy.exists() or legacy.is_symlink():
            if not record.exists():
                raise Refusal('Persistent/legacy session conflict without completed relocation evidence.')
        if record.exists():
            data = parse_json(read_file(record, protected=True, mode=0o600))
            if (type(data.get('format')) is not int or data['format'] != 1 or data.get('one_way') is not True
                    or data.get('status') != 'completed' or data.get('destination') != str(persistent)):
                raise Refusal('Session relocation is incomplete or inconsistent; no legacy fallback.')
            if 'mtproto_retained_release' in state and state['mtproto_retained_release'] != data['source_version']:
                raise Refusal('Retained session declaration differs from completion evidence.')
            source = Path(data['source'])
            if source != layout.root/'releases'/data['source_version']/'apps/server/.telegram_mtproto_session':
                raise Refusal('Session relocation source identity is invalid.')
            if (snapshot(source) if source.exists() else {}) != data['source_inventory']:
                raise Refusal('Preserved legacy session changed after relocation; unknown legacy writer.')
            if legacy.exists() and legacy != source:
                raise Refusal('Multiple legacy session sources conflict with persistent authority.')
        return 'persistent-v1', persistent
    if state.get('mtproto_layout') is not None or record.exists() or persistent.exists() or persistent.is_symlink():
        raise Refusal('Unknown or conflicting MTProto authority; no automatic adoption.')
    if legacy.exists() or legacy.is_symlink():
        snapshot(legacy)
    # Detect ambiguous copies from any other preserved release.
    for other in (layout.root/'releases').glob('*/apps/server/.telegram_mtproto_session'):
        if other != legacy:
            raise Refusal('Multiple legacy session sources; supported relocation is ambiguous.')
    return 'legacy', legacy


def relocate(layout, state, release, *, backup, stopped):
    if not backup.get('verified') or stopped is not True:
        raise Refusal('Relocation requires verified Backup and stopped-writer proof.')
    kind, source = layout_check(layout, state, release)
    if kind != 'legacy':
        record = layout.state/'upgrade/mtproto-relocation.json'
        if 'mtproto_retained_release' not in state and record.exists():
            # A pre-correction completion record was already fully validated by
            # layout_check. Publish its declaration through the existing caller
            # handoff; no session relocation or overwrite is repeated.
            evidence = parse_json(read_file(record,protected=True,mode=0o600))
            state['mtproto_retained_release'] = evidence['source_version']
            return evidence
        return None
    source_inventory = snapshot(source, offline=True) if source.exists() else {}
    if source_inventory:
        schema_fingerprint(source)
    destination, stage = layout.state/'telegram-mtproto', layout.state/'telegram-mtproto.stage'
    evidence = dict(format=1, status='intent', source=str(source), destination=str(destination),
                    source_version=state['release']['version'], source_inventory=source_inventory,
                    source_identity={k: state[k] for k in ('release', 'archive_sha256', 'inputs_sha256')},
                    backup_sha256=backup['sha256'], one_way=True)
    directory(layout.state/'upgrade',0o700)
    pending = layout.state/'upgrade/mtproto-relocation.next.json'
    new_file(pending, encoded(evidence), 0o600)
    stage.mkdir(mode=0o700)
    sync_directory(layout.state)
    for name in source_inventory:
        data = read_file(source/name, 64*1024*1024, protected=True, mode=0o600)
        if digest(data) != source_inventory[name]['sha256']:
            raise Refusal('Legacy session changed; relocation remains partial and writers must stay stopped.')
        new_file(stage/name, data, 0o600)
    if snapshot(stage, offline=True) != source_inventory:
        raise Refusal('Staged session inventory differs; no publication.')
    # Linux renameat2 RENAME_NOREPLACE: a racing populated/empty root is never
    # overwritten. No portability fallback that silently replaces a directory.
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(stage), -100, os.fsencode(destination), 1):
        raise Refusal('Session no-replace publication failed; preserve partial state and do not retry.')
    sync_directory(layout.state)
    if snapshot(destination, offline=True) != source_inventory:
        raise Refusal('Published session verification failed; keep applications stopped.')
    if source.exists() and snapshot(source) != source_inventory:
        raise Refusal('Legacy source changed after publication; keep applications stopped.')
    evidence['status'] = 'completed'
    # Preserve the intent inside the operation evidence; publish completion last.
    record = layout.state/'upgrade/mtproto-relocation.json'
    new_file(record, encoded(evidence), 0o600)
    pending.rename(layout.state/'upgrade/mtproto-relocation.intent.json')
    sync_directory(layout.state/'upgrade')
    sync_directory(layout.state)
    # The trusted caller publishes this same state with persistent-v1 before
    # startup. It is preserved by subsequent release switches and Rollback.
    state['mtproto_retained_release'] = state['release']['version']
    return evidence
