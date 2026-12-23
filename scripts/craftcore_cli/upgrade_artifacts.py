"""Bounded prepared runtime inventory; only venv interpreter links may escape."""
from __future__ import annotations
import os
import stat
from pathlib import Path
from .common import Refusal, digest, encoded, secure
from .backup_archive import checksum

ROOTS = ('.venv', 'apps/mcp-adapter/.venv', 'node_modules',
         'apps/codex-acp-bridge/node_modules', 'apps/web/dist-public')


def snapshot(release):
    records = {}
    for name in ROOTS:
        base = release/name
        secure(base, directory=True)
        for parent, directories, files in os.walk(base, followlinks=False):
            for path in [Path(parent), *(Path(parent)/n for n in directories+files)]:
                relative = path.relative_to(release).as_posix()
                st = path.lstat()
                if st.st_uid != 0 or st.st_gid != 0 or (not stat.S_ISLNK(st.st_mode) and st.st_mode & 0o022) or st.st_mode & 0o7000:
                    raise Refusal('Prepared runtime ownership/mode differs; no artifact adoption.')
                if stat.S_ISLNK(st.st_mode):
                    target = path.resolve(strict=True)
                    if release not in target.parents and not (path.name in ('python','python3','python3.12') and target == Path('/usr/bin/python3.12')):
                        raise Refusal('Prepared runtime link escapes its release.')
                    record = dict(link=str(path.readlink()))
                elif stat.S_ISDIR(st.st_mode):
                    record = dict(directory=True)
                elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                    record = dict(sha256=checksum(path), size=st.st_size)
                else:
                    raise Refusal('Unsupported prepared runtime object.')
                record['mode'] = stat.S_IMODE(st.st_mode)
                records[relative] = record
                if len(records)>200000:
                    raise Refusal('Prepared runtime inventory exceeds supported bounds.')
    if len(encoded(records))>32*1024*1024:
        raise Refusal('Prepared runtime evidence exceeds supported byte bounds.')
    return records
