"""Private backup envelope. Streaming file bytes, bounded metadata, no extractall.

Version 3 preserves standard Workspace links, case-distinct paths and user/ACL
metadata; special files/security capabilities and mount crossings refuse before
interruption. Links are created after regular extraction. No root extraction.
"""
from __future__ import annotations
import hashlib
import base64
import io
import os
import re
import pwd
import grp
from datetime import datetime
from pathlib import Path, PurePosixPath
import stat
import struct
import tarfile
from .common import Refusal, digest, encoded, parse_json, secure, trusted_parents
from .install import sync_directory
from .backup_database import PUBLIC_VAULT_TABLES, validate_public_tables

FORMAT = 'craftcore-local-backup'
VERSION = 3
MAX_ENTRIES = 1000000
MAX_MANIFEST = 64 * 1024 * 1024
MAX_INVENTORY = 48 * 1024 * 1024
BLOCK = 1024 * 1024


def name_check(name):
    try:
        name.encode('utf-8')
    except UnicodeError:
        raise Refusal('Archive names must be valid UTF-8.') from None
    p = PurePosixPath(name)
    if (not p.parts or p.is_absolute() or p.as_posix() != name or
            any(x in ('.', '..') for x in p.parts) or '\\' in name or
            any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise Refusal('Unsupported archive path; no extraction permitted.')


def fingerprint(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid,
            st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)


def entries(root):
    """Canonical root + descendants. Parents are checked before opening children.

    Operator maintenance excludes concurrent privileged namespace changes.
    O_NOFOLLOW on every leaf, mountinfo, lstat and repeat inventories detect
    observable drift; this is not a sandbox against a hostile host root.
    """
    root = Path(root)
    if root.resolve() != root:
        raise Refusal('Source must be canonical without symlink ancestors.')
    device = root.lstat().st_dev
    # st_dev alone misses bind mounts on the same filesystem.
    mounts = []
    for line in Path('/proc/self/mountinfo').read_text(errors='surrogateescape').splitlines():
        raw = line.split()[4]
        for a, b in (('\\040', ' '), ('\\011', '\t'), ('\\012', '\n'), ('\\134', '\\')):
            raw = raw.replace(a, b)
        mount = Path(raw)
        if mount == root or root in mount.parents:
            mounts.append(mount)
    if mounts:
        raise Refusal('Source is or contains a mount boundary; explicitly supported mount capture is unavailable.')
    def children(path,rel):
        with os.scandir(path) as stream:
            for entry in stream:
                yield Path(entry.path), (rel+'/' if rel else '')+entry.name
    stack=[iter([(root,'')])]
    seen=0
    try:
        while stack:
            try:
                path,rel=next(stack[-1])
            except StopIteration:
                stack.pop()
                continue
            seen+=1
            if seen>MAX_ENTRIES or len(stack)>256:
                raise Refusal('Persistent tree exceeds supported entry/depth bounds.')
            st=path.lstat()
            if st.st_dev!=device or st.st_mode&stat.S_ISUID or (not stat.S_ISDIR(st.st_mode) and st.st_mode&0o7000):
                raise Refusal('Mount crossing or privileged mode in persistent data.')
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                raise Refusal('Unsupported socket, device or FIFO in persistent data; stop its owner and inspect offline.')
            metadata_xattrs(path)  # Refuse unsupported essential metadata before stop.
            if rel:name_check(rel)
            yield path,rel,st
            if stat.S_ISDIR(st.st_mode):stack.append(children(path,rel))
    finally:
        for stream in stack:
            if hasattr(stream,'close'):stream.close()


def link_check(value):
    if not isinstance(value, str) or not value or len(value.encode('utf-8')) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Refusal('Unsupported symbolic link text.')


def metadata_xattrs(path):
    result = {}
    for name in sorted(os.listxattr(path, follow_symlinks=False)):
        if not (name.startswith('user.') or name in {'system.posix_acl_access', 'system.posix_acl_default'}):
            raise Refusal('Unsupported security/capability metadata in persistent data; no silent omission.')
        raw = os.getxattr(path, name, follow_symlinks=False)
        result[name] = base64.b64encode(raw).decode('ascii')
    if len(encoded(result)) > 65536:
        raise Refusal('Persistent extended metadata exceeds bounds.')
    return result


def acl_principals(attrs):
    identities = set()
    for name in ('system.posix_acl_access', 'system.posix_acl_default'):
        if name not in attrs:
            continue
        raw = base64.b64decode(attrs[name], validate=True)
        if len(raw) < 4 or (len(raw)-4) % 8 or struct.unpack('<I',raw[:4])[0] != 2:
            raise Refusal('Unsupported POSIX ACL encoding; no metadata discarded.')
        for offset in range(4,len(raw),8):
            tag, permissions, ident = struct.unpack('<HHI',raw[offset:offset+8])
            if tag not in (1,2,4,8,16,32) or permissions > 7:
                raise Refusal('Unsupported POSIX ACL entry; no metadata discarded.')
            if tag in (2,8):
                identities.add(('user' if tag==2 else 'group',ident))
    return sorted(identities)


def acl_accounts(attrs):
    try:
        return [dict(kind=kind,id=ident,name=pwd.getpwuid(ident).pw_name if kind=='user' else grp.getgrgid(ident).gr_name)
                for kind,ident in acl_principals(attrs)]
    except KeyError:
        raise Refusal('ACL principal identity unavailable; no portable recovery claim.') from None


def inventory(roots):
    records, hardlinks = {}, {}
    metadata_bytes=0
    for label, root in roots.items():
        name_check(label)
        for path, rel, st in entries(root):
            name = 'files/' + label + ('/' + rel if rel else '')
            if name in records or len(records) >= MAX_ENTRIES:
                raise Refusal('Archive aliases or excessive inventory; no partial backup accepted.')
            kind = 'directory' if stat.S_ISDIR(st.st_mode) else 'symlink' if stat.S_ISLNK(st.st_mode) else 'file'
            records[name] = dict(type=kind,
                size=st.st_size if stat.S_ISREG(st.st_mode) else 0,
                mode=stat.S_IMODE(st.st_mode), uid=st.st_uid, gid=st.st_gid,
                mtime_ns=st.st_mtime_ns,user=pwd.getpwuid(st.st_uid).pw_name,
                group=grp.getgrgid(st.st_gid).gr_name,fingerprint=list(fingerprint(st)), xattrs=metadata_xattrs(path))
            records[name]['acl_accounts'] = acl_accounts(records[name]['xattrs'])
            if kind == 'symlink':
                records[name]['link'] = str(path.readlink())
                link_check(records[name]['link'])
            if kind == 'file' and st.st_nlink > 1:
                hardlinks.setdefault((st.st_dev, st.st_ino), []).append(name)
            metadata_bytes+=len(encoded({name:records[name]}))+96
            if metadata_bytes>MAX_INVENTORY:
                raise Refusal('Persistent inventory exceeds supported metadata byte bounds.')
    for names in hardlinks.values():
        if len(names) != records[names[0]]['fingerprint'][8]:
            raise Refusal('Hardlink membership escapes the complete capture set.')
        for name in names[1:]:
            records[name].update(type='hardlink', size=0, link=names[0])
    return records


class HashReader:
    def __init__(self, stream):
        self.stream, self.hash = stream, hashlib.sha256()
    def read(self, size=-1):
        data = self.stream.read(size)
        self.hash.update(data)
        return data


def checksum(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise Refusal('Archive is not a regular file.')
        h = hashlib.sha256()
        while data := stream.read(BLOCK):
            h.update(data)
        return h.hexdigest()


def write_archive(path, roots, manifest):
    records = inventory(roots)
    manifest = dict(manifest, format=FORMAT, format_version=VERSION, files=records)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as output:
        os.fchmod(output.fileno(), 0o600)
        with tarfile.open(fileobj=output, mode='w|', format=tarfile.PAX_FORMAT) as archive:
            for name, record in records.items():
                parts = PurePosixPath(name).parts
                source = roots[parts[1]].joinpath(*parts[2:])
                item = tarfile.TarInfo(name)
                # Owners are evidence only; runbook never blindly chowns target.
                item.mode, item.size = record['mode'], record['size']
                if record['type'] == 'directory':
                    item.type = tarfile.DIRTYPE
                    archive.addfile(item)
                    archive.members.clear()
                    continue
                if record['type'] in {'symlink', 'hardlink'}:
                    if list(fingerprint(source.lstat())) != record['fingerprint']:
                        raise Refusal('Link identity changed before capture.')
                    item.type = tarfile.SYMTYPE if record['type'] == 'symlink' else tarfile.LNKTYPE
                    item.linkname = record['link']
                    archive.addfile(item)
                    archive.members.clear()
                    continue
                fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    if list(fingerprint(os.fstat(stream.fileno()))) != record['fingerprint']:
                        raise Refusal('Persistent file changed before capture.')
                    reader = HashReader(stream)
                    archive.addfile(item, reader)
                    if list(fingerprint(os.fstat(stream.fileno()))) != record['fingerprint']:
                        raise Refusal('Persistent file changed during capture.')
                    record['sha256'] = reader.hash.hexdigest()
                    archive.members.clear()
            raw = encoded(manifest)
            if len(raw) > MAX_MANIFEST:
                raise Refusal('Backup manifest exceeds supported metadata bounds.')
            item = tarfile.TarInfo('manifest.json')
            item.mode, item.size = 0o600, len(raw)
            archive.addfile(item, io.BytesIO(raw))
        output.flush()
        os.fsync(output.fileno())
    after = inventory(roots)
    if {k: {a:b for a,b in v.items() if a != 'sha256'} for k,v in records.items()} != after:
        raise Refusal('Persistent tree changed during capture; incomplete archive retained privately.')
    verify_archive(path)
    return manifest


def session_layout_check(manifest):
    """The collector's persistent SQLite family for archive v2/v3.

    Source paths are evidence only; this never opens an installed session.
    Imports are lazy because the offline collector also uses archive helpers.
    """
    from .mtproto import NAME, FILES
    prefix = 'files/telegram_persistent'
    source = manifest['roots']['telegram_persistent']
    installation = Path(manifest['roots']['installation'])
    if (not isinstance(source,str) or any(c == '\\' or ord(c) < 32 or ord(c) == 127 for c in source)
            or installation.name != 'install-state.json' or str(installation) != manifest['roots']['installation']
            or source != str(installation.parent/'telegram-mtproto')):
        raise ValueError('unsupported session source path')
    members = {name: record for name,record in manifest['files'].items()
               if name == prefix or name.startswith(prefix+'/')}
    root = members.pop(prefix)
    if root['type'] != 'directory' or root['size'] != 0:
        raise ValueError('session root must be a directory')
    for name,record in [(prefix,root),*members.items()]:
        directory = name == prefix
        if (not directory and (name.removeprefix(prefix+'/') not in FILES or record['type'] != 'file')):
            raise ValueError('unsupported session member')
        mode = 0o700 if directory else 0o600
        fp = record['fingerprint']
        if (type(record['mode']) is not int or record['mode'] != mode
                or (record['uid'],record['gid'],record['user'],record['group']) != (0,0,'root','root')
                or type(record['size']) is not int or record['size'] < 0
                or not isinstance(fp,list) or len(fp) != 9 or any(type(v) is not int for v in fp)
                or fp[2] != ((stat.S_IFDIR if directory else stat.S_IFREG) | mode)
                or fp[3:5] != [0,0] or fp[5] < 0 or fp[6] != record['mtime_ns']
                or fp[8] < 1 or (not directory and (fp[8] != 1 or fp[5] != record['size']))):
            raise ValueError('unsupported session metadata')
    if members and prefix+'/'+NAME not in members:
        raise ValueError('partial SQLite session family')


def manifest_check(manifest):
    required={'format','format_version','backup_id','created_utc','edition','release','source_files',
        'source_inventory_sha256','source_archive_sha256','instance','schema_level','toolchains','roots',
        'workspaces','postgres','dump_versions','exclusions','evidence','previous_services','files'}
    try:
        from .release import metadata
        if manifest.get('format_version') == 2 or manifest.get('format_version') == 3 and 'session_layout' in manifest:
            required.add('session_layout')
            if manifest.get('session_layout') != 'persistent-v1' or 'telegram_persistent' not in manifest['roots'] or any(k.startswith('telegram_') and k != 'telegram_persistent' for k in manifest['roots']):
                raise ValueError()
            session_layout_check(manifest)
        elif manifest.get('format_version') not in (1, 3) or 'telegram_persistent' in manifest.get('roots', {}):
            raise ValueError()
        if set(manifest)!=required or manifest['edition']!='community':
            raise ValueError()
        if not re.fullmatch(r'[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}',manifest['backup_id']):
            raise ValueError()
        timestamp=datetime.fromisoformat(manifest['created_utc'])
        if timestamp.utcoffset() is None or timestamp.utcoffset().total_seconds()!=0:
            raise ValueError()
        metadata((manifest['release']['version']+'\n').encode(),encoded(manifest['release']))
        if (type(manifest['schema_level']) is not int or manifest['schema_level']!=manifest['release']['schema_level']
                or manifest['toolchains']!={} or not isinstance(manifest['source_files'],dict)
                or digest(encoded(manifest['source_files']))!=manifest['source_inventory_sha256']
                or not re.fullmatch('[0-9a-f]{64}',manifest['source_archive_sha256'])):
            raise ValueError()
        required_roots={'config','platform','products','home','agent_state','installation','database','database_toc'}
        if not isinstance(manifest['roots'],dict) or not required_roots <= set(manifest['roots']):
            raise ValueError()
        for label,path in manifest['roots'].items():
            name_check(label)
            if '/' in label or not isinstance(path,str) or not Path(path).is_absolute() or '..' in Path(path).parts:
                raise ValueError()
            if 'files/'+label not in manifest['files']:
                raise ValueError()
        if any(manifest['files']['files/'+label]['type']!='file' for label in ('database','database_toc','installation')) or any(manifest['files']['files/'+label]['type']!='directory' for label in ('config','platform','products','home','agent_state')):
            raise ValueError()
        evidence={'application_services_stopped','postgresql_kept_running','operator_external_writers_stopped',
            'host_process_scan','dump_native_full_read','stable_database_inventory','all_vault_records_decrypted'}
        if set(manifest['evidence'])!=evidence or any(v is not True for v in manifest['evidence'].values()):
            raise ValueError()
        if set(manifest['previous_services'])!={'craftcore-web.service','craftcore-mcp-remote.service','craftcore-backend.service'} or any(v not in ('active','inactive') for v in manifest['previous_services'].values()):
            raise ValueError()
        if set(manifest['dump_versions'])!={'database','pg_dump'} or any(not re.fullmatch(r'16\.[0-9]+[^\n]*',v) for v in manifest['dump_versions'].values()):
            raise ValueError()
        pg=manifest['postgres']
        if 'structural_catalog' in pg:
            structural=pg['structural_catalog']
            if not isinstance(structural,dict) or set(structural)!={'relations','columns','constraints','indexes','sequences'} or not all(isinstance(rows,list) for rows in structural.values()):
                raise ValueError()
        if 'environment' in pg:
            from .upgrade_compatibility import validate_database_environment
            validate_database_environment(pg['environment'])
        if not 160000<=pg['server_version_num']<170000 or not pg['database'] or not pg['owner']:
            raise ValueError()
        if not isinstance(pg['objects'],list) or not isinstance(pg['row_counts'],dict) or any(type(v)is not int or v<0 for v in pg['row_counts'].values()):
            raise ValueError()
        if not {'runs','peo','notifications','connections','prepared_transactions','subscriptions','provider_attempts','peo_unknown','terminal_cleanup'} <= set(pg['lifecycle']) or any(v!=0 for v in pg['lifecycle'].values()):
            raise ValueError()
        tables=[obj['name'] for obj in pg['objects'] if obj['kind']=='r']
        names=set(tables)
        validate_public_tables(names)
        if len(tables)!=len(names) or set(pg['row_counts'])!=names:
            raise ValueError()
        if set(pg['vault']['verified_records'])!=PUBLIC_VAULT_TABLES:
            raise ValueError()
        for name in PUBLIC_VAULT_TABLES:
            if type(pg['vault']['verified_records'][name]) is not int or pg['vault']['verified_records'][name]!=pg['row_counts'][name]:
                raise ValueError()
        key=manifest['files']['files/config/credential_master_key']
        if pg['vault']['key_sha256']!=key['sha256'] or key['mode']!=0o400:
            raise ValueError()
        for mapping in manifest['workspaces']:
            if set(mapping)!={'project_id','workspace_id','path','member'} or not isinstance(mapping['path'],str) or not Path(mapping['path']).is_absolute():
                raise ValueError()
            if manifest['files'][mapping['member']]['type']!='directory':
                raise ValueError()
        for name,record in manifest['files'].items():
            if (record.get('type') not in {'file','directory','symlink','hardlink'} or type(record.get('size')) is not int or record['size'] < 0
                    or type(record.get('mode')) is not int or not 0 <= record['mode'] <= 0o7777):
                raise ValueError()
            if manifest['format_version'] != 3 and (record['type'] not in {'file','directory'} or record['mode'] & ~0o777 or any(key in record for key in ('xattrs','acl_accounts','link'))):
                raise ValueError()
            if record['type']=='file' and not re.fullmatch('[0-9a-f]{64}',record.get('sha256','')):
                raise ValueError()
            if manifest['format_version'] == 3:
                if record.get('type') not in {'file', 'directory', 'symlink', 'hardlink'}:
                    raise ValueError()
                attrs = record['xattrs']
                if not isinstance(attrs, dict) or len(encoded(attrs)) > 65536:
                    raise ValueError()
                accounts = record.get('acl_accounts')
                if not isinstance(accounts,list) or any(set(account) != {'kind','id','name'} or account['kind'] not in ('user','group') or type(account['id']) is not int or not isinstance(account['name'],str) for account in accounts):
                    raise ValueError()
                if sorted((account['kind'],account['id']) for account in accounts) != acl_principals(attrs):
                    raise ValueError()
                for key, value in attrs.items():
                    if not (key.startswith('user.') or key in {'system.posix_acl_access', 'system.posix_acl_default'}):
                        raise ValueError()
                    base64.b64decode(value, validate=True)
                if record['type'] in {'symlink', 'hardlink'}:
                    link_check(record['link'])
                if record['type'] == 'hardlink':
                    target = manifest['files'].get(record['link'], {})
                    if target.get('type') != 'file' or record['fingerprint'][:2] != target['fingerprint'][:2]:
                        raise ValueError()
                    if any(record[k] != target[k] for k in ('mode', 'uid', 'gid', 'xattrs', 'acl_accounts', 'mtime_ns')):
                        raise ValueError()
            if PurePosixPath(name).parts[1] not in manifest['roots']:
                raise ValueError()
            if (type(record['uid']) is not int or record['uid']<0 or type(record['gid']) is not int or record['gid']<0
                    or not isinstance(record['user'],str) or not isinstance(record['group'],str)
                    or type(record['mtime_ns']) is not int or not isinstance(record['fingerprint'],list) or len(record['fingerprint'])!=9):
                raise ValueError()
    except (KeyError,TypeError,ValueError,IndexError,AttributeError):
        raise Refusal('Incomplete or unsupported recovery identity/consistency evidence.') from None


def verify_archive(path, expected_sha256=None):
    secure(path,mode=0o600)
    if expected_sha256 is not None and checksum(path) != expected_sha256:
        raise Refusal('Backup checksum mismatch.')
    observed, names = {}, set()
    metadata_bytes=0
    archive_size = path.stat().st_size
    manifest = None
    # Stream both content and metadata; tarfile streaming iterator discards members.
    with tarfile.open(path, 'r|') as archive:
        for item in archive:
            name_check(item.name)
            if (item.name in names or len(observed) >= MAX_ENTRIES or
                    item.mode & ~0o7777 or item.mode & stat.S_ISUID or (not item.isdir() and item.mode & 0o7000) or item.uid or item.gid or item.uname or item.gname or
                    item.mtime != 0 or item.type not in (tarfile.REGTYPE,tarfile.DIRTYPE,tarfile.SYMTYPE,tarfile.LNKTYPE) or
                    set(item.pax_headers) - {'path', 'size', 'linkpath'}):
                raise Refusal('Unsafe or ambiguous backup member metadata.')
            names.add(item.name)
            if manifest is not None:
                raise Refusal('Manifest must be the last member.')
            if item.name == 'manifest.json':
                if not item.isfile() or item.size > MAX_MANIFEST:
                    raise Refusal('Invalid backup manifest.')
                manifest = parse_json(archive.extractfile(item).read(MAX_MANIFEST + 1))
            else:
                parts = PurePosixPath(item.name).parts
                if len(parts) < 2 or parts[0] != 'files':
                    raise Refusal('Unexpected backup layout.')
                for parent in PurePosixPath(item.name).parents:
                    if str(parent) in observed and observed[str(parent)]['type'] != 'directory':
                        raise Refusal('File/directory alias collision.')
                kind = 'directory' if item.isdir() else 'symlink' if item.issym() else 'hardlink' if item.islnk() else 'file'
                record = dict(type=kind, size=item.size, mode=item.mode)
                if kind in {'symlink', 'hardlink'}:
                    link_check(item.linkname)
                    if item.size != 0:
                        raise Refusal('Link member carries unexpected bytes.')
                    record['link'] = item.linkname
                if item.isfile():
                    reader = HashReader(archive.extractfile(item))
                    while reader.read(BLOCK):
                        pass
                    record['sha256'] = reader.hash.hexdigest()
                    archive.members.clear()
                observed[item.name] = record
                metadata_bytes+=len(encoded({item.name:record}))+200
                if metadata_bytes>MAX_INVENTORY:
                    raise Refusal('Backup metadata exceeds supported byte bounds.')
            # Avoid tarfile retaining the full TarInfo tree in supported Python.
            archive.members.clear()
        end = archive.offset
    # Only the zero-padded tar terminator is permitted after the final member.
    # This bounds and rejects concatenated archives and concealed trailing data.
    if archive_size % tarfile.RECORDSIZE or archive_size != ((end + 1024 + tarfile.RECORDSIZE - 1)//tarfile.RECORDSIZE)*tarfile.RECORDSIZE:
        raise Refusal('Noncanonical backup termination.')
    with open(path, 'rb') as raw:
        raw.seek(end)
        if any(raw.read(tarfile.RECORDSIZE)):
            raise Refusal('Trailing backup payload.')
    for name in observed:
        for parent in PurePosixPath(name).parents:
            if str(parent) not in ('.','files') and (str(parent) not in observed or observed[str(parent)]['type']!='directory'):
                raise Refusal('Missing directory or file/directory alias collision.')
    if (not isinstance(manifest, dict) or manifest.get('format') != FORMAT or
            type(manifest.get('format_version')) is not int or manifest['format_version'] not in (1, 2, 3) or
            not isinstance(manifest.get('files'), dict) or set(manifest['files']) != set(observed)):
        raise Refusal('Unsupported or incomplete backup manifest.')
    manifest_check(manifest)
    for name, record in observed.items():
        if any(manifest['files'][name].get(k) != v for k,v in record.items()):
            raise Refusal('Backup content or checksum differs from manifest.')
    return manifest


def publish(partial, destination):
    secure(partial, mode=0o600)
    # Same filesystem hardlink is an atomic no-replace publication. Staging is
    # retained; remove its link only after the completed name is durably synced.
    os.link(partial, destination, follow_symlinks=False)
    sync_directory(destination.parent)
    partial.unlink()
    sync_directory(partial.parent)


def extract_private(path, target, expected_sha256, *, preserve_metadata=False):
    """Explicit trusted-origin operator action; only into a new private directory.

    This never writes original absolute paths, SQL, config or installation state.
    """
    secure(path, mode=0o600)
    before = fingerprint(path.lstat())
    manifest = verify_archive(path, expected_sha256)
    if fingerprint(path.lstat()) != before:
        raise Refusal('Backup input changed during verification.')
    if preserve_metadata:
        for record in manifest['files'].values():
            for account in record.get('acl_accounts',[]):
                actual = pwd.getpwuid(account['id']).pw_name if account['kind']=='user' else grp.getgrgid(account['id']).gr_name
                if actual != account['name']:
                    raise Refusal('ACL principal identity differs on the target; no metadata adoption permitted.')
            if (pwd.getpwuid(record['uid']).pw_name!=record['user'] or
                    grp.getgrgid(record['gid']).gr_name!=record['group']):
                raise Refusal('Source/target numeric owner identity differs; no relocation/adoption permitted.')
    trusted_parents(target)
    from .package_io import check_space
    check_space(target.parent, sum(item['size'] for item in manifest['files'].values()),
                files=len(manifest['files']) + 2)
    target.mkdir(mode=0o700)  # Must not exist, including on interrupted retry.
    secure(target, directory=True, mode=0o700)
    links = []
    with tarfile.open(path, 'r|') as archive:
        for item in archive:
            name_check(item.name)
            if item.name != 'manifest.json':
                record = manifest['files'].get(item.name)
                if (record is None or item.size != record['size'] or
                        {'directory':tarfile.DIRTYPE,'file':tarfile.REGTYPE,'symlink':tarfile.SYMTYPE,'hardlink':tarfile.LNKTYPE}.get(record['type']) != item.type or
                        item.mode != record['mode'] or item.linkname != record.get('link', '') or item.pax_headers.keys() - {'path','size','linkpath'}):
                    raise Refusal('Backup changed before extraction; private partial stage retained.')
            elif not item.isfile() or item.size > MAX_MANIFEST:
                raise Refusal('Manifest changed before extraction.')
            out = target / item.name
            out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if item.isdir():
                out.mkdir(mode=0o700, exist_ok=True)
            elif item.issym() or item.islnk():
                links.append((out, item.linkname, item.issym()))
            else:
                fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as output:
                    reader = archive.extractfile(item)
                    while data := reader.read(BLOCK):
                        output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
            archive.members.clear()
    if fingerprint(path.lstat()) != before or checksum(path) != expected_sha256:
        raise Refusal('Backup changed during extraction; do not use private partial stage.')
    for out, link, symbolic in sorted(links, key=lambda entry: entry[2]):
        if symbolic:
            os.symlink(link, out)
        else:
            source = target/link
            if not source.is_file() or source.is_symlink():
                raise Refusal('Hardlink target is not a verified captured file.')
            os.link(source, out, follow_symlinks=False)
    if preserve_metadata:
        for name in sorted(manifest['files'],key=lambda n:n.count('/'),reverse=True):
            record=manifest['files'][name]
            out=target/name
            os.chown(out,record['uid'],record['gid'],follow_symlinks=False)
            for key in os.listxattr(out,follow_symlinks=False):
                if (key.startswith('user.') or key in {'system.posix_acl_access','system.posix_acl_default'}) and key not in record.get('xattrs',{}):
                    os.removexattr(out,key,follow_symlinks=False)
            if record['type'] != 'symlink':
                os.chmod(out,record['mode'],follow_symlinks=False)
            for key, value in record.get('xattrs', {}).items():
                os.setxattr(out, key, base64.b64decode(value, validate=True), follow_symlinks=False)
            os.utime(out,ns=(record['mtime_ns'],record['mtime_ns']),follow_symlinks=False)
    sync_directory(target)
