"""Versioned release inputs: checksum before parsing, no tar extraction API."""
from __future__ import annotations
import io
from pathlib import Path, PurePosixPath
import re
import tarfile
import zlib
from .common import Refusal, digest, encoded, parse_json, read_file

MAX_ARCHIVE = 128 * 1024 * 1024
MAX_TREE = 512 * 1024 * 1024
VERSION = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)')
REQUIRED = ('apps/server/app/installation_config.py', 'scripts/craftcore_cli/configure.py', 'scripts/craftcore_cli/admission.py', 'scripts/craftcore_cli/admission_guard.py', 'scripts/craftcore_cli/upgrade_recovery.py', 'scripts/postgres/init-installation.sh', 'scripts/postgres/installation.override.yml',
            'scripts/craftcore_cli/filesystem_identity.py', 'scripts/craftcore_cli/settings.py', 'templates/nginx/mcp.conf', 'scripts/postgres/uninstall.py',
            'scripts/craftcore_cli/uninstall.py', 'scripts/craftcore_cli/nul_database.py',
            'scripts/craftcore_cli/nul_files.py', 'scripts/craftcore_cli/nul_inventory.py',
            'scripts/craftcore_cli/nul_journal.py',
            'scripts/craftcore_cli/nul_maintenance.py', 'scripts/craftcore_cli/nul_profiles.py',
            'scripts/craftcore_cli/nul_services.py', 'scripts/craftcore_cli/upgrade_artifacts.py', 'scripts/craftcore_cli/upgrade.py', 'scripts/craftcore_cli/upgrade_compatibility.py',
            'scripts/craftcore_cli/upgrade_catalog.py', 'scripts/craftcore_cli/mtproto.py', 'scripts/craftcore', 'scripts/craftcore_cli/common.py', 'scripts/craftcore_cli/__init__.py',
            'scripts/craftcore_cli/cli.py', 'scripts/craftcore_cli/install.py',
            'scripts/craftcore_cli/backup.py', 'scripts/craftcore_cli/backup_archive.py',
            'scripts/craftcore_cli/backup_database.py', 'scripts/craftcore_cli/doctor.py', 'scripts/craftcore_cli/release.py', 'scripts/postgres/provision.py',
            'apps/server/requirements.txt', 'apps/mcp-adapter/pyproject.toml',
            'apps/codex-acp-bridge/package-lock.json', 'package-lock.json', 'docker-compose.yml',
            'templates/systemd/craftcore-backend.service', 'templates/systemd/craftcore-postgres.service',
            'templates/systemd/craftcore-web.service', 'templates/systemd/craftcore-mcp-remote.service',
            'templates/nginx/web.conf')


def metadata(version_bytes, json_bytes):
    try:
        version = version_bytes.decode('ascii').strip()
        data = parse_json(json_bytes)
        if not VERSION.fullmatch(version) or not isinstance(data, dict):
            raise ValueError()
        if set(data) != {'version', 'min_upgrade_from', 'schema_level', 'rollback_safe'}:
            raise ValueError()
        minimum = data['min_upgrade_from']
        if (data['version'] != version or not isinstance(minimum, str) or not VERSION.fullmatch(minimum)
                or tuple(map(int, minimum.split('.'))) > tuple(map(int, version.split('.')))
                or type(data['schema_level']) is not int or data['schema_level'] < 0
                or type(data['rollback_safe']) is not bool):
            raise ValueError()
        return data
    except (ValueError, UnicodeError):
        raise Refusal('Invalid VERSION/release.json: require matching SemVer X.Y.Z and the four ADR fields.') from None


def archive_input(archive, sums, *, prepared=False):
    if any(not p.is_absolute() or p.resolve() != p or len(str(p)) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in str(p)) for p in (archive, sums)):
        raise Refusal('Use an absolute regular release archive path.')
    archive_limit=512*1024*1024 if prepared else MAX_ARCHIVE
    tree_limit=1024*1024*1024 if prepared else MAX_TREE
    member_limit=128*1024*1024 if prepared else 16*1024*1024
    raw = read_file(archive, archive_limit)
    lines = read_file(sums, 65536).decode('ascii').splitlines()
    entries = {}
    for line in lines:
        match = re.fullmatch(r'([0-9a-f]{64}) [ *]([A-Za-z0-9][A-Za-z0-9._-]*)', line)
        if not match or match[2] in entries:
            raise Refusal('Invalid or duplicate SHA256SUMS record.')
        entries[match[2]] = match[1]
    checksum = digest(raw)
    if entries.get(archive.name) != checksum:
        raise Refusal('Release checksum mismatch; nothing was extracted or installed.')
    # Match the existing exporter's canonical USTAR / single-member gzip envelope.
    if raw[:2] == b'\x1f\x8b':
        if len(raw) < 18 or raw[2] != 8 or raw[3] or raw[4:8] != bytes(4):
            raise Refusal('Noncanonical gzip metadata.')
        decoder = zlib.decompressobj(wbits=31)
        try:
            raw = decoder.decompress(raw, tree_limit + 12000 * 2048 + 1)
        except zlib.error:
            raise Refusal('Invalid gzip stream.') from None
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise Refusal('Incomplete, excessive or concatenated gzip stream.')
    if len(raw) > tree_limit + 12000 * 2048:
        raise Refusal('Archive expansion limit exceeded.')
    files, total, folded = {}, 0, set()
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as stream:
            for member in stream:
                path = PurePosixPath(member.name)
                if (not member.isfile() or member.name != path.as_posix() or path.is_absolute()
                        or any(p in {'.', '..'} for p in path.parts) or not path.parts
                        or '\\' in member.name or any(ord(c) < 32 for c in member.name)
                        or member.name.casefold() in folded or member.size > member_limit
                        or member.mode not in (0o644, 0o755)
                        or member.pax_headers or member.uid or member.gid or member.uname or member.gname
                        or member.mtime != 0 or member.size < 0):
                    raise Refusal('Unsafe archive member, metadata, link or duplicate; no extraction performed.')
                total += member.size
                if total > tree_limit or len(files) >= 12000:
                    raise Refusal('Release archive exceeds installation limits.')
                data = stream.extractfile(member).read(member.size + 1)
                if len(data) != member.size:
                    raise Refusal('Truncated release member.')
                files[member.name] = (member.mode, data)
                folded.add(member.name.casefold())
        if any(parent.as_posix() in files for p in files for parent in PurePosixPath(p).parents if str(parent) != '.'):
            raise Refusal('File/directory archive collision.')
        if any(p not in files for p in (*REQUIRED, 'VERSION', 'release.json')):
            raise Refusal('Incomplete public release; required installation inputs are missing.')
        release = metadata(files['VERSION'][1], files['release.json'][1])
        canonical = io.BytesIO()
        with tarfile.open(fileobj=canonical, mode='w', format=tarfile.USTAR_FORMAT) as output:
            for name, (mode, data) in sorted(files.items()):
                member = tarfile.TarInfo(name)
                member.size, member.mode, member.mtime = len(data), mode, 0
                output.addfile(member, io.BytesIO(data))
        if raw != canonical.getvalue():
            raise Refusal('Noncanonical archive envelope, padding or trailing data.')
    except (tarfile.TarError, EOFError, KeyError):
        raise Refusal('Invalid release archive; nothing installed.') from None
    inventory = {p: {'sha256': digest(b), 'mode': m} for p, (m, b) in files.items()}
    return files, dict(release=release, archive_sha256=checksum, inputs_sha256=digest(encoded(inventory)), files=inventory)


def validate_state_readers(files, state, layout):
    """Execute only the approved stdlib configuration reader over explicit bytes.

    No application import, initialization, live state substitution or effect.
    This reader belongs to the exact verified target source inventory.
    """
    import sys
    import types
    name='apps/server/app/installation_config.py'
    try:
        mode,raw=files[name]
        if mode!=0o644:raise ValueError()
        module_name='craftcore_prospective_reader_'+digest(raw)
        module=types.ModuleType(module_name)
        module.__file__=name
        previous=sys.modules.get(module_name)
        sys.modules[module_name]=module
        try:
            exec(compile(raw,name,'exec'),module.__dict__)
            observed=module._read_state(layout.state_file,prospective_bytes=encoded(state))
            if observed!=state:raise ValueError()
        finally:
            if previous is None:sys.modules.pop(module_name,None)
            else:sys.modules[module_name]=previous
    except Exception:
        raise Refusal('Verified target backend configuration reader cannot consume the composed state.') from None
