"""Streaming I/O for canonical, uncompressed package components."""
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import PurePosixPath
import shutil
import stat
import tarfile

from .common import Refusal, secure, trusted_parents

BLOCK = 1024 * 1024
# These cap parser metadata, independently of the size of regular file bodies.
MAX_MEMBERS = 100_000
MAX_METADATA = 16 * 1024 * 1024
MAX_INLINE = 16 * 1024 * 1024


@contextmanager
def opened(path, *, protected=True, mode=None):
    before = secure(path, mode=mode) if protected else path.lstat()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info != before:
            raise Refusal('Package input changed or is not a regular file.')
        yield stream, info
        after = os.fstat(stream.fileno())
        if (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise Refusal('Package input changed while reading it.')


def consume(stream, size, output=None, *, whole=None):
    digest = hashlib.sha256()
    while size:
        data = stream.read(min(BLOCK, size))
        if not data:
            raise Refusal('Truncated package input.')
        size -= len(data)
        digest.update(data)
        if whole is not None:
            whole.update(data)
        if output is not None:
            output.write(data)
    return digest.hexdigest()


def file_hash(path, *, protected=True, mode=None):
    with opened(path, protected=protected, mode=mode) as (stream, info):
        return consume(stream, info.st_size)


def check_space(path, required, *, files=0):
    while not path.exists():
        path = path.parent
    available = shutil.disk_usage(path).free
    if required > available:
        raise Refusal(f'Insufficient space on package filesystem: {required} bytes required, {available} available.')
    fs = os.statvfs(path)
    if fs.f_files and files > fs.f_favail:
        raise Refusal(f'Insufficient filesystem entries: {files} required, {fs.f_favail} available.')


@dataclass(frozen=True)
class Member:
    mode: int
    size: int
    offset: int
    sha256: str


class ArchiveFiles(Mapping):
    def __init__(self, path, members, checksum, packed_size, *, protected=True):
        self.path = path
        self.protected = protected
        self.members = members
        self.checksum = checksum
        self.packed_size = packed_size
        self.unpacked_size = sum(member.size for member in members.values())

    def __iter__(self):
        return iter(self.members)

    def __len__(self):
        return len(self.members)

    def __contains__(self, name):
        return name in self.members

    def __getitem__(self, name):
        member = self.members[name]
        if member.size > MAX_INLINE:
            raise Refusal('Large package members require the streaming interface.')
        with opened(self.path, protected=self.protected) as (stream, _):
            stream.seek(member.offset)
            data = stream.read(member.size)
        if len(data) != member.size or hashlib.sha256(data).hexdigest() != member.sha256:
            raise Refusal('Package member changed after verification.')
        return member.mode, data

    def copy(self, name, destination):
        member = self.members[name]
        if destination.exists() or destination.is_symlink():
            if file_hash(destination, mode=member.mode) != member.sha256:
                raise Refusal('Existing managed package member differs.')
            return
        trusted_parents(destination)
        with opened(self.path) as (source, _):
            source.seek(member.offset)
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as output:
                if consume(source, member.size, output) != member.sha256:
                    raise Refusal('Package member changed during staging.')
                os.fchmod(output.fileno(), member.mode)
                output.flush()
                os.fsync(output.fileno())


def index_tar(path, *, expected=None, prefix=None, protected=True):
    """Strict USTAR, one pass, no compression or extended headers to expand."""
    members = {}
    folded = set()
    whole = hashlib.sha256()
    metadata_bytes = 0
    with opened(path, protected=protected) as (stream, info):
        while True:
            raw = stream.read(512)
            whole.update(raw)
            if raw == bytes(512):
                break
            if len(raw) != 512:
                raise Refusal('Truncated package archive header.')
            try:
                header = tarfile.TarInfo.frombuf(raw, 'utf-8', 'strict')
                canonical = header.tobuf(tarfile.USTAR_FORMAT, 'utf-8', 'strict')
            except (tarfile.TarError, UnicodeError, ValueError, OverflowError):
                raise Refusal('Invalid package archive header.') from None
            name = header.name
            normalized = PurePosixPath(name)
            if (raw != canonical or header.type != tarfile.REGTYPE or header.linkname
                    or header.mode not in (0o644, 0o755) or header.uid or header.gid
                    or header.uname or header.gname or header.mtime or header.size < 0
                    or not normalized.parts or normalized.is_absolute() or normalized.as_posix() != name
                    or '..' in normalized.parts or '\\' in name or ':' in name
                    or any(ord(char) < 32 or ord(char) == 127 for char in name)
                    or name.casefold() in folded or prefix and not name.startswith(prefix + '/')):
                raise Refusal('Unsafe or duplicate package member.')
            metadata_bytes += len(name.encode('utf-8')) + 128
            if len(members) >= MAX_MEMBERS or metadata_bytes > MAX_METADATA:
                raise Refusal('Package archive exceeds the file count or metadata budget.')
            offset = stream.tell()
            pad = (-header.size) % 512
            if offset + header.size + pad + 1024 > info.st_size:
                raise Refusal('Package member exceeds actual archive length.')
            body_hash = consume(stream, header.size, whole=whole)
            padding = stream.read(pad)
            if padding != bytes(pad):
                raise Refusal('Invalid package member padding.')
            whole.update(padding)
            members[name] = Member(header.mode, header.size, offset, body_hash)
            folded.add(name.casefold())
        # tarfile writes two zero blocks and pads to a 10 KiB record.
        trailing = info.st_size - stream.tell()
        if not 512 <= trailing <= 10240 or info.st_size % 10240:
            raise Refusal('Invalid package archive terminator.')
        ending = stream.read(trailing)
        if ending != bytes(trailing):
            raise Refusal('Unexpected bytes after package archive terminator.')
        whole.update(ending)
    # These archives are materialized only on Linux, where LICENSE and
    # license/index.html can coexist as a file and directory.
    if any(str(parent) in members for name in members for parent in PurePosixPath(name).parents):
        raise Refusal('Package archive contains a file/directory collision.')
    checksum = whole.hexdigest()
    if not members or expected is not None and checksum != expected:
        raise Refusal('Empty package component or checksum mismatch.')
    return ArchiveFiles(path, members, checksum, info.st_size, protected=protected)
