"""Prepared package inputs: bounded assets and offline, hash-locked Python inputs."""
from pathlib import Path, PurePosixPath
import io
import tarfile
from .common import Refusal, read_file, parse_json, digest
from .install import directory, new_file


def prepared_locks(release, locks, package_inputs=None):
    freeze=parse_json(read_file(locks/'dependency-freeze.json',512*1024))
    indexed={(a['package'],a['version']):a for a in freeze['artifacts']}
    target=release/'.build-home/offline-locks'
    directory(target.parent, 0o700)
    directory(target,0o700)
    if package_inputs is not None:
        package_inputs.extract(package_inputs.components['components/python.tar'], target)
    for label,packages in freeze['environments'].items():
        rows=[]
        for p in packages:
            a=indexed[p['name'],p['version']]
            path = (target/'artifacts' if package_inputs is not None else release/'_prepared/python')/a['filename']
            from .package_io import file_hash
            if file_hash(path) != a['sha256']:
                raise Refusal('Prepared Python dependency hash differs from the frozen source contract.')
            name=p['name']+('['+','.join(p['extras'])+']' if p['extras'] else '')
            rows.append(name+' @ '+path.as_uri()+' --hash=sha256:'+a['sha256'])
        new_file(target/(label+'.lock'),('\n'.join(rows)+'\n').encode(),0o600)
    return target


def assets(release, name, prefix):
    """Never extractall: regular, unique bounded members in one expected output."""
    raw=read_file(release/'_prepared'/name,128*1024*1024,protected=True)
    if name.endswith('.gz'):
        import zlib
        decoder=zlib.decompressobj(wbits=31)
        try:raw=decoder.decompress(raw,512*1024*1024+1)
        except zlib.error:raise Refusal('Invalid prepared gzip component.') from None
        if len(raw)>512*1024*1024 or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise Refusal('Prepared gzip expansion exceeds the finite component bound.')
    members={};total=0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw),mode='r:') as stream:
            for m in stream:
                p=PurePosixPath(m.name)
                if (not m.isfile() or m.name!=p.as_posix() or p.is_absolute() or '..' in p.parts
                        or not m.name.startswith(prefix+'/') or '\\' in m.name
                        or any(ord(c)<32 for c in m.name) or m.name.casefold() in members
                        or m.size<0 or m.size>320*1024*1024 or len(members)>=12000
                        or m.mode not in (0o644,0o755) or m.uid or m.gid or m.pax_headers):
                    raise Refusal('Unsafe prepared asset member.')
                total+=m.size
                if total>512*1024*1024:raise Refusal('Prepared asset expansion limit exceeded.')
                data=stream.extractfile(m).read(m.size+1)
                if len(data)!=m.size:raise Refusal('Truncated prepared asset.')
                members[m.name.casefold()]=(m.name,m.mode,data)
        if not members:raise Refusal('Empty prepared component.')
        names={v[0] for v in members.values()}
        if any(p.as_posix() in names for n in names for p in PurePosixPath(n).parents):
            raise Refusal('Prepared file/directory collision.')
        for name,mode,data in sorted(members.values()):
            p=release/name
            for parent in reversed(p.relative_to(release).parents):directory(release/parent,0o755)
            new_file(p,data,mode)
    except tarfile.TarError:
        raise Refusal('Invalid prepared asset archive.') from None
