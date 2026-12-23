"""NUL filesystem boundary: read-only inventories and exact fd-relative unlink."""
from __future__ import annotations
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
from .common import Refusal, encoded, parse_json, trusted_parents

LIVE_BYTES = {'sha256', 'size', 'mtime_ns', 'ctime_ns'}
MAX_RECORDS = 200000
MAX_BYTES = 48 * 1024 * 1024


def canonical(raw):
    value = str(raw)
    path = Path(value)
    if (not path.is_absolute() or value != str(path) or '..' in path.parts
            or any(ord(c) < 32 or ord(c) == 127 for c in value) or '\\' in value):
        raise Refusal('Noncanonical lifecycle path.')
    return path


def mounts():
    result = set()
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        fields = line.split()
        if len(fields) < 6:
            raise Refusal('Mount visibility unavailable.')
        raw = fields[4]
        for a, b in (('\\040', ' '), ('\\011', '\t'), ('\\012', '\n'), ('\\134', '\\')):
            raw = raw.replace(a, b)
        result.add(Path(raw))
    return result


def no_mount(path):
    path = canonical(path)
    if any(p == path or path in p.parents for p in mounts()):
        raise Refusal('Unapproved mount or bind mount in lifecycle scope.')


def identity(st):
    return dict(dev=st.st_dev, ino=st.st_ino, mode=stat.S_IMODE(st.st_mode),
                uid=st.st_uid, gid=st.st_gid, nlink=st.st_nlink,
                type=('directory' if stat.S_ISDIR(st.st_mode) else
                      'file' if stat.S_ISREG(st.st_mode) else
                      'link' if stat.S_ISLNK(st.st_mode) else 'unsupported'))


@contextmanager
def parent_fd(path):
    path = canonical(path)
    if path == Path('/'):
        raise Refusal('Root is never a lifecycle resource.')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    descriptors, chain = [fd], []
    try:
        for part in path.parts[1:-1]:
            before = os.stat(part, dir_fd=fd, follow_symlinks=False)
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            descriptors.append(child)
            actual = os.fstat(child)
            if any(identity(before)[k] != identity(actual)[k] for k in ('dev', 'ino', 'mode', 'uid', 'gid', 'type')):
                raise Refusal('Changed path ancestor.')
            chain.append((fd, part, identity(actual)))
            fd = child
        def attached():
            for ancestor, name, expected in chain:
                actual = identity(os.stat(name, dir_fd=ancestor, follow_symlinks=False))
                # Child deletion changes directory link counts, never its inode.
                if any(actual[k] != expected[k] for k in ('dev', 'ino', 'mode', 'uid', 'gid', 'type')):
                    raise Refusal('Path ancestor replaced during lifecycle action.')
        attached()
        yield fd, path.name, attached
        attached()
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def record_at(fd, name, *, content=True, preserved=False):
    before = os.stat(name, dir_fd=fd, follow_symlinks=False)
    result = identity(before)
    if result['type'] == 'unsupported' or before.st_mode & 0o7000:
        if not preserved:
            raise Refusal('Special file or privileged mode in lifecycle scope.')
        result['file_kind'] = stat.S_IFMT(before.st_mode)
    if result['type'] == 'file':
        if before.st_nlink != 1 and not preserved:
            raise Refusal('Hardlinked lifecycle file.')
        stream = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            st = os.fstat(stream)
            if identity(st) != result:
                raise Refusal('File changed while opening.')
            if os.listxattr(stream) and not preserved:
                raise Refusal('Unclassified extended file metadata.')
            if content:
                result['size'] = st.st_size
                h = hashlib.sha256()
                while block := os.read(stream, 1024 * 1024):
                    h.update(block)
                result['sha256'] = h.hexdigest()
            after = os.fstat(stream)
            if (st.st_size, st.st_mtime_ns, st.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise Refusal('File changed during inspection.')
        finally:
            os.close(stream)
    elif result['type'] == 'directory' and not preserved:
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            if identity(os.fstat(child)) != result or os.listxattr(child):
                raise Refusal('Directory identity or ACL/xattrs are not removable.')
        finally:
            os.close(child)
    elif result['type'] == 'link':
        result['target'] = os.readlink(name, dir_fd=fd)
    if identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) != identity(before):
        raise Refusal('Resource identity changed during inspection.')
    return result


def snapshot(path, *, content=True, tree=True, exclude=(), preserved=False):
    path = canonical(path)
    boundaries = mounts()
    if not preserved:
        no_mount(path)
    result = {}
    with parent_fd(path) as (fd, name, attached):
        def collect(parent, leaf, relative, depth):
            if relative in exclude:
                return
            if depth > 128 or len(result) >= MAX_RECORDS:
                raise Refusal('Lifecycle inventory exceeds bounds.')
            rec = record_at(parent, leaf, content=content, preserved=preserved)
            result[relative] = rec
            if preserved and path / relative in boundaries:
                rec['boundary'] = 'preserved-mount-not-traversed'
                return
            if rec['type'] == 'directory' and tree:
                child = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if not preserved and os.listxattr(child):
                        raise Refusal('Unclassified removable directory ACL/xattrs.')
                    if identity(os.fstat(child)) != rec:
                        raise Refusal('Directory changed during inspection.')
                    names = sorted(os.listdir(child))
                    for item in names:
                        if item in ('.', '..') or '/' in item or any(ord(c) < 32 for c in item):
                            raise Refusal('Unsupported lifecycle filename.')
                        collect(child, item, relative + '/' + item if relative else item, depth + 1)
                    if names != sorted(os.listdir(child)):
                        raise Refusal('Directory membership changed during inspection.')
                finally:
                    os.close(child)
        collect(fd, name, '', 0)
    if len(encoded(result)) > MAX_BYTES:
        raise Refusal('Lifecycle inventory exceeds byte limit.')
    return result


def semantic(records, *, persistent=False):
    return {p: {k: v for k, v in r.items() if k not in
                ({'dev', 'ino', 'size', 'sha256', 'nlink'} if persistent else {'dev', 'ino', 'nlink'})}
            for p, r in records.items()}


def inspect(path, *, content=True):
    with parent_fd(path) as (fd, name, attached):
        return record_at(fd, name, content=content)


def remove_exact(path, expected):
    path = canonical(path)
    trusted_parents(path)
    no_mount(path)
    with parent_fd(path) as (fd, name, attached):
        if record_at(fd, name) != expected:
            raise Refusal('Removal object changed; new plan and approval required.')
        attached()
        if expected['type'] == 'directory':
            os.rmdir(name, dir_fd=fd)
        else:
            os.unlink(name, dir_fd=fd)
        os.fsync(fd)


def absent(path):
    try:
        inspect(path, content=False)
        return False
    except FileNotFoundError:
        return True


def disjoint(remove, preserve):
    for raw in remove:
        path = canonical(raw)
        for kept in preserve:
            other = canonical(kept)
            if path == other or path in other.parents or other in path.parents:
                raise Refusal('Removal and preservation scopes overlap.')


def anchors(paths):
    result = {}
    for raw in paths:
        for parent in canonical(raw).parents:
            if str(parent) not in result:
                record = identity(parent.lstat())
                if record['type'] != 'directory':
                    raise Refusal('Non-directory path anchor.')
                result[str(parent)] = {k: v for k, v in record.items() if k != 'nlink'}
    return result


def observe(path, *, tree=True, content=True, exclude=()):
    """No-follow residual inventory; opaque boundaries are never traversed.

    This collector grants NO deletion authority. Selected entries must still
    pass inspect/remove_exact, including the original hardlink/mount/ACL gates.
    """
    path = canonical(path)
    boundaries, result = mounts(), {}
    with parent_fd(path) as (fd, name, attached):
        def collect(parent, leaf, relative, depth):
            if relative in exclude:
                return
            if depth > 128 or len(result) >= MAX_RECORDS:
                raise Refusal('Residual inventory exceeds bounds.')
            before = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            rec = identity(before)
            rec.update(mtime_ns=before.st_mtime_ns, ctime_ns=before.st_ctime_ns)
            result[relative] = rec
            absolute = path / relative
            # A mount's contents and symlink targets are outside this evidence.
            if absolute in boundaries:
                rec['boundary'] = 'mount-not-traversed'
                return
            if rec['type'] == 'unsupported':
                rec.update(file_kind=stat.S_IFMT(before.st_mode), boundary='special-not-opened')
                return
            if rec['type'] == 'link':
                rec['target'] = os.readlink(leaf, dir_fd=parent)
                link = '/proc/self/fd/' + str(parent) + '/' + leaf
                attrs = {n: hashlib.sha256(os.getxattr(link, n, follow_symlinks=False)).hexdigest()
                         for n in sorted(os.listxattr(link, follow_symlinks=False))}
                if attrs:
                    rec['xattrs'] = attrs
            handle = None
            try:
                if rec['type'] in {'file', 'directory'}:
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    if rec['type'] == 'directory':
                        flags |= os.O_DIRECTORY
                    handle = os.open(leaf, flags, dir_fd=parent)
                    if identity(os.fstat(handle)) != identity(before):
                        raise Refusal('Residual changed during open.')
                    attrs = {n: hashlib.sha256(os.getxattr(handle, n)).hexdigest()
                             for n in sorted(os.listxattr(handle))}
                    if attrs:
                        rec['xattrs'] = attrs
                    if rec['type'] == 'file':
                        if content:
                            rec['size'] = before.st_size
                            h = hashlib.sha256()
                            while block := os.read(handle, 1024 * 1024):
                                h.update(block)
                            rec['sha256'] = h.hexdigest()
                    else:
                        # Permission/ACL uncertainty is an opaque preservation
                        # boundary, never permission to traverse for deletion.
                        if attrs:
                            rec['boundary'] = 'directory-metadata-not-traversed'
                        elif tree:
                            names = sorted(os.listdir(handle))
                            for child in names:
                                canonical(absolute / child)
                                collect(handle, child, relative + '/' + child if relative else child, depth + 1)
                            if names != sorted(os.listdir(handle)):
                                raise Refusal('Residual directory membership changed.')
            except PermissionError:
                rec['boundary'] = 'unreadable-not-traversed'
            finally:
                if handle is not None:
                    os.close(handle)
            after = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            if (identity(after) != identity(before)
                    or ((content or rec['type'] != 'file') and
                        (after.st_mtime_ns, after.st_ctime_ns, after.st_size) !=
                        (before.st_mtime_ns, before.st_ctime_ns, before.st_size))):
                raise Refusal('Residual changed during inspection.')
        collect(fd, name, '', 0)
    if mounts() != boundaries:
        raise Refusal('Mount boundaries changed during residual observation.')
    if len(encoded(result)) > MAX_BYTES:
        raise Refusal('Residual inventory exceeds byte limit.')
    return result


def safely_absent(path):
    """Prove absence using attached no-follow ancestry, not directory link counts."""
    path = canonical(path)
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    descriptors, chain = [fd], []
    fields = ('dev', 'ino', 'mode', 'uid', 'gid', 'type')
    def same(a, b):
        return all(identity(a)[key] == identity(b)[key] for key in fields)
    def attached():
        for parent, name, original in chain:
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not same(current, original):
                raise Refusal('Absence ancestry changed.')
    try:
        for index, part in enumerate(path.parts[1:]):
            try:
                st = os.stat(part, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                attached()
                return True
            if index == len(path.parts) - 2:
                attached()
                return False
            if not stat.S_ISDIR(st.st_mode):
                raise Refusal('Absence cannot be proved through a link/special ancestor.')
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            descriptors.append(child)
            if not same(os.fstat(child), st):
                raise Refusal('Absence ancestry changed.')
            chain.append((fd, part, st))
            fd = child
        return False
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def mount_identity(path):
    path = canonical(path)
    from postgres import provision as pg
    try:
        return parse_json(encoded(pg.storage_proof([path], pg.mount_table(pg.mountinfo_text()))))
    except pg.Refusal as error:
        raise Refusal(pg.safe_reason(error)) from None
