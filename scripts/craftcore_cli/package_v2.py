"""Verified components used by the normal Install and Upgrade executors."""
from pathlib import Path

from .common import Refusal, digest, encoded, parse_json, read_file
from .package_io import check_space, index_tar

COMPONENTS = {
    'payload.tar': None,
    'components/frontend.tar': 'apps/web/dist-public',
    'components/bridge.tar': 'apps/codex-acp-bridge/node_modules',
    'components/python.tar': 'artifacts',
}


class PackageInputs:
    def __init__(self, path, manifest, *, protected=True):
        if set(manifest['components']) != COMPONENTS.keys():
            raise Refusal('Package component inventory is incomplete or unsupported.')
        self.checksum = digest(read_file(path/'manifest.json', 4 * 1024 * 1024, protected=protected))
        self.components = {}
        for name, prefix in COMPONENTS.items():
            expected = manifest['files'][name]
            archive = index_tar(path/name, expected=expected['sha256'], prefix=prefix, protected=protected)
            if expected['size'] != archive.packed_size or manifest['components'][name] != {
                    'size': archive.unpacked_size, 'files': len(archive)}:
                raise Refusal('Package component accounting differs from actual bytes.')
            self.components[name] = archive
        self.files = self.components['payload.tar']
        from .release import REQUIRED, metadata
        from .deterministic import SUPPORT, MODERN_SUPPORT
        if (manifest['support'] != [SUPPORT, MODERN_SUPPORT]
                or set(manifest['platform']) != {'os', 'architecture'}
                or manifest['platform'] != {'os': 'ubuntu-24.04', 'architecture': 'x86_64'}):
            raise Refusal('Unsupported package platform or transition descriptors.')
        if any(name not in self.files for name in (*REQUIRED, 'VERSION', 'release.json',
                                                   'python/dependency-freeze.json')):
            raise Refusal('Package source is missing required installation inputs.')
        release = metadata(self.files['VERSION'][1], self.files['release.json'][1])
        if release != manifest['release']:
            raise Refusal('Package release does not match the payload.')
        records = {name: {'mode': record.mode, 'sha256': record.sha256}
                   for name, record in self.files.members.items()}
        self.identity = dict(release=release, files=records, inputs_sha256=digest(encoded(records)),
                             archive_sha256=self.files.checksum, package_sha256=self.checksum, package_kind=manifest['kind'])
        extra = {'scripts/craftcore', *('scripts/postgres/'+name for name in (
            'provision.py', 'uninstall.py', 'init-installation.sh', 'installation.override.yml'))}
        extra.update(name for name in records if name.startswith('scripts/craftcore_cli/') and name.endswith('.py'))
        declared = {name.removeprefix('executor/') for name in manifest['files'] if name.startswith('executor/')}
        if declared != extra:
            raise Refusal('Package maintenance executor inventory is incomplete.')
        for name in extra:
            runner = manifest['files']['executor/'+name]
            if (runner['sha256'], runner['mode']) != (records[name]['sha256'], records[name]['mode']):
                raise Refusal('Package executor and installed maintenance code differ.')
        freeze = parse_json(self.files['python/dependency-freeze.json'][1])
        python = self.components['components/python.tar']
        for artifact in freeze['artifacts']:
            member = python.members.get('artifacts/'+artifact['filename'])
            if member is None or (member.size, member.sha256) != (artifact['size'], artifact['sha256']):
                raise Refusal('Packaged Python input differs from its frozen identity.')
        if len(python) != len(freeze['artifacts']):
            raise Refusal('Unexpected Python dependencies in package.')
        if ('apps/web/dist-public/index.html' not in self.components['components/frontend.tar']
                or 'apps/codex-acp-bridge/node_modules/@agentclientprotocol/sdk/package.json'
                not in self.components['components/bridge.tar']):
            raise Refusal('Prepared frontend or ACP bridge is incomplete.')
        for component in ('components/frontend.tar', 'components/bridge.tar'):
            if self.files.members.keys() & self.components[component].members.keys():
                raise Refusal('Prepared component overlaps immutable source files.')

    def source(self):
        return self.files, dict(self.identity)

    def required_space(self):
        source, web, bridge, python = (self.components[name].unpacked_size for name in COMPONENTS)
        # Two local venvs plus wheel staging. Inspect wheel inventories for
        # expansion in the dependency installer as well as this preflight.
        return source + web + bridge + python + 2 * self.python_unpacked_size()

    def python_unpacked_size(self):
        """Use measured wheel metadata rather than compressed wheel bytes."""
        import io
        import zipfile
        from .package_io import opened

        class Window(io.RawIOBase):
            def __init__(self, stream, member):
                self.stream, self.member, self.offset = stream, member, 0

            def seekable(self):
                return True

            def tell(self):
                return self.offset

            def seek(self, offset, whence=0):
                position = (0, self.offset, self.member.size)[whence] + offset
                if position < 0:
                    raise ValueError('negative offset')
                self.offset = position
                return position

            def read(self, size=-1):
                remaining = max(0, self.member.size - self.offset)
                size = remaining if size < 0 else min(remaining, size)
                if size > 16 * 1024 * 1024:
                    raise Refusal('Wheel metadata exceeds supported parser budget.')
                self.stream.seek(self.member.offset + self.offset)
                data = self.stream.read(size)
                self.offset += len(data)
                return data

        archive = self.components['components/python.tar']
        total = 0
        with opened(archive.path, protected=archive.protected) as (stream, _):
            for name, member in archive.members.items():
                if name.endswith('.whl'):
                    with zipfile.ZipFile(Window(stream, member)) as wheel:
                        total += sum(item.file_size for item in wheel.infolist())
                else:
                    # Installation already permits only the small pinned pyaes sdist.
                    total += member.size * 16
        return total

    def validate_space(self, root):
        check_space(root, self.required_space(), files=2 * sum(map(len, self.components.values())))

    def materialize_assets(self, release):
        for name in ('components/frontend.tar', 'components/bridge.tar'):
            self.extract(self.components[name], release)

    @staticmethod
    def extract(archive, root):
        from .install import directory, sync_directory
        check_space(root, archive.unpacked_size, files=len(archive))
        for name in archive:
            dest = root/name
            for parent in reversed(dest.relative_to(root).parents):
                if parent != Path('.'):
                    directory(root/parent, 0o755)
            archive.copy(name, dest)
            sync_directory(dest.parent)
