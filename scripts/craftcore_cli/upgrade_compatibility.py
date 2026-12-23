"""Bounded local exact-pair evidence, never executable update instructions."""
from __future__ import annotations
from pathlib import Path
import re
from .common import Refusal, digest, encoded, parse_json, read_file
from .release import metadata

HASH = re.compile('[0-9a-f]{64}')
BASENAME = re.compile('[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
IDENTITY_KEYS = {'release', 'archive_sha256', 'inputs_sha256'}
INVARIANTS = {'database_values', 'persistent_files', 'startup_reconciliation',
              'oauth_lineage_grants', 'vault', 'mtproto', 'services_configuration', 'dependencies'}


def identity(state):
    identity_keys = IDENTITY_KEYS | ({'package_sha256'} if 'package_sha256' in state else set())
    return {key: state[key] for key in identity_keys}


def version(value):
    return tuple(map(int, value.split('.')))


def transition(source, target):
    a, b = source['release'], target['release']
    if version(b['version']) <= version(a['version']) or version(a['version']) < version(b['min_upgrade_from']):
        raise Refusal('Unsupported release direction or min_upgrade_from.')
    if a['schema_level'] != b['schema_level']:
        raise Refusal('Schema transitions, including additive changes, are unsupported.')


def sums_entries(path):
    result = {}
    for line in read_file(path, 65536).decode('ascii').splitlines():
        match = re.fullmatch(r'([0-9a-f]{64}) [ *]([A-Za-z0-9][A-Za-z0-9._-]*)', line)
        if not match or match[2] in result:
            raise Refusal('Invalid or duplicate SHA256SUMS record.')
        result[match[2]] = match[1]
    return result


def checked_document(path, sums):
    if not path.is_absolute() or path.resolve() != path or not BASENAME.fullmatch(path.name):
        raise Refusal('Compatibility inputs require canonical absolute paths and bounded basenames.')
    raw = read_file(path, 1024 * 1024)
    if sums.get(path.name) != digest(raw):
        raise Refusal('Compatibility/evidence checksum mismatch or missing SHA256SUMS entry.')
    return raw


def load(path, sums_path, source, target):
    sums = sums_entries(sums_path)
    raw = checked_document(path, sums)
    data = parse_json(raw)  # checksum precedes parsing, including support reports
    attachments = {}
    if isinstance(data, dict) and data.get('format') in ('craftcore-transition-v1', 'craftcore-transition-v2'):
        from .deterministic import validate
        return validate(data,source,target),raw,{}
    try:
        if set(data) != {'format', 'source', 'target', 'directions', 'prerequisites', 'evidence', 'publisher', 'release_notes'} or data['format'] not in ('craftcore-pair-v1', 'craftcore-pair-v2'):
            raise ValueError()
        if data['source'] != identity(source) or data['target'] != identity(target):
            raise Refusal('Compatibility exact release/archive/source inventory identity mismatch.')
        for side in ('source', 'target'):
            item = data[side]
            observed = source if side=='source' else target
            if digest(encoded(observed['files'])) != item['inputs_sha256']:
                raise Refusal('Source inventory does not match the bound exact-pair hash.')
            if set(item) != IDENTITY_KEYS or any(not HASH.fullmatch(item[k]) for k in ('archive_sha256', 'inputs_sha256')):
                raise ValueError()
            metadata((item['release']['version']+'\n').encode(), encoded(item['release']))
        transition(source, target)
        if data['format'] == 'craftcore-pair-v2' and data['directions'] != ['forward']:
            raise Refusal('The rebaseline schema3 transition is forward-only.')
        if data['directions'] not in (['forward'], ['forward', 'reverse']):
            raise ValueError()
        p = data['prerequisites']
        v2 = data['format'] == 'craftcore-pair-v2'
        if v2:
            validate_v2_prerequisites(p)
        elif set(p) != {'catalog', 'source_dependencies', 'target_dependencies', 'runtime', 'file_contract', 'source_layout', 'target_layout', 'capacity_bytes', 'session_schema_sha256'}:
            raise ValueError()
        if not v2 and set(p['catalog']) != {'database', 'relations', 'columns', 'constraints', 'indexes', 'sequences'} or not v2 and not all(isinstance(v, list) for v in p['catalog'].values()):
            raise ValueError()
        if not v2 and p['session_schema_sha256'] is not None and not HASH.fullmatch(p['session_schema_sha256']):
            raise ValueError()
        if p['source_layout'] not in ('legacy', 'persistent-v1') or p['target_layout'] != 'persistent-v1':
            raise ValueError()
        if p['source_layout'] == 'legacy' and 'reverse' in data['directions']:
            raise Refusal('Legacy relocation is one-way; reverse to a legacy-only release is prohibited.')
        if 'reverse' in data['directions'] and target['release']['rollback_safe'] is not True:
            raise Refusal('Target rollback_safe does not allow reverse consideration.')
        # No new schema/file semantics or unchecked reconciliation is allowed.
        if p['file_contract'] != 'unchanged-public-core-v1':
            raise Refusal('Unsupported persistent-file or startup contract.')
        if set(p['capacity_bytes']) != {'release', 'state', 'backup'} or any(type(n) is not int or n < 1024**3 for n in p['capacity_bytes'].values()):
            raise ValueError()
        for key in ('source_dependencies', 'target_dependencies'):
            if set(p[key]) != {'backend', 'mcp'} or any(not isinstance(v, list) or not v for v in p[key].values()):
                raise ValueError()
        if set(p['runtime']) != {'python', 'node', 'npm', 'systemd', 'postgres_major'} or p['runtime']['postgres_major'] != 16:
            raise ValueError()
        if not isinstance(data['publisher'], str) or not data['publisher'] or not isinstance(data['release_notes'], str) or len(data['release_notes']) > 8192:
            raise ValueError()
        kinds = {'source-review', 'forward-fixtures', 'runtime-forward'}
        if 'reverse' in data['directions']:
            kinds |= {'reverse-fixtures', 'runtime-reverse'}
        if not isinstance(data['evidence'], dict) or set(data['evidence']) != kinds:
            raise Refusal('Independent source, fixture and disposable-runtime evidence is required for each allowed direction.')
        pair = digest(encoded({'source': data['source'], 'target': data['target']}))
        prerequisites_hash = digest(encoded(p))
        for kind, ref in data['evidence'].items():
            if set(ref) != {'file', 'sha256'} or not BASENAME.fullmatch(ref['file']) or not HASH.fullmatch(ref['sha256']):
                raise ValueError()
            if ref['file'] == path.name or ref['file'] in attachments:
                raise ValueError()
            report_raw = checked_document(path.parent/ref['file'], sums)
            if digest(report_raw) != ref['sha256']:
                raise Refusal('Supporting evidence digest mismatch.')
            report = parse_json(report_raw)
            if (set(report) != {'format', 'kind', 'pair_sha256', 'prerequisites_sha256', 'reviewer', 'independent', 'verdict', 'coverage', 'results', 'review', 'reviewed_changes', 'environment'}
                    or report['format'] != 'craftcore-pair-report-v1' or report['kind'] != kind
                    or report['pair_sha256'] != pair or report['prerequisites_sha256'] != prerequisites_hash
                    or report['independent'] is not True or report['verdict'] != 'PASS'
                    or not isinstance(report['reviewer'], str) or not report['reviewer'] or report['reviewer'] == data['publisher']
                    or set(report['coverage']) != (INVARIANTS | V2_INVARIANTS if v2 else INVARIANTS) or any(v is not True for v in report['coverage'].values())
                    or not isinstance(report['review'],str) or not 100 <= len(report['review']) <= 131072
                    or report['environment'] != ('source-only' if kind=='source-review' else 'synthetic' if kind.endswith('fixtures') else 'disposable-ubuntu-24.04')
                    or not isinstance(report['results'], list) or not report['results']):
                raise Refusal('Independent closing evidence is absent, stale, contradictory or incomplete.')
            changes = {n for n in source['files'].keys() | target['files'].keys() if source['files'].get(n) != target['files'].get(n)}
            if kind == 'source-review':
                reviewed = report['reviewed_changes']
                if not isinstance(reviewed,list) or len(reviewed)!=len(changes) or {c['path'] for c in reviewed}!=changes:
                    raise Refusal('Independent source review does not cover every exact source difference.')
                for change in reviewed:
                    name=change['path']
                    if (set(change)!={'path','source_sha256','target_sha256','assessment'}
                            or change['source_sha256'] != source['files'].get(name,{}).get('sha256')
                            or change['target_sha256'] != target['files'].get(name,{}).get('sha256')
                            or not isinstance(change['assessment'],str) or len(change['assessment'])<20):
                        raise Refusal('Independent source-diff assessment is missing or mismatched.')
            elif report['reviewed_changes'] != []:
                raise ValueError()
            for result in report['results']:
                if (set(result) != {'command', 'fixture', 'expected', 'actual'}
                        or not isinstance(result['command'], str) or not result['command']
                        or set(result['fixture'])!={'file','sha256'} or not result['expected']
                        or result['expected'] != result['actual']):
                    raise Refusal('Independent command/fixture expected-versus-actual evidence is incomplete.')
                fixture=result['fixture']
                if not BASENAME.fullmatch(fixture['file']) or not HASH.fullmatch(fixture['sha256']) or fixture['file'] in {path.name,ref['file']}:
                    raise ValueError()
                fixture_raw=checked_document(path.parent/fixture['file'],sums)
                if not fixture_raw or digest(fixture_raw)!=fixture['sha256']:
                    raise Refusal('Local fixture evidence is missing or its digest differs.')
                if fixture['file'] in attachments and attachments[fixture['file']]!=fixture_raw:
                    raise Refusal('Contradictory local evidence references.')
                attachments[fixture['file']]=fixture_raw
            attachments[ref['file']] = report_raw
        return data, raw, attachments
    except OSError:
        raise Refusal('Local independent evidence is unavailable; obtain the complete trusted exact-pair bundle before retrying preflight.') from None
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Refusal('Unsupported or malformed exact-pair compatibility evidence.') from None


def observe_dependencies(probe, release):
    result = {}
    for key, base in (('backend', release), ('mcp', release/'apps/mcp-adapter')):
        raw = probe.run([base/'.venv/bin/python', '-I', '-B', '-m', 'pip', 'list', '--format=json', '--disable-pip-version-check'])
        items = parse_json(raw)
        result[key] = sorted(items, key=lambda x: x['name'].lower())
    return result


def observe_runtime(probe):
    return dict(python=probe.run(['python3.12', '--version']), node=probe.run(['node', '--version']),
                npm=probe.run(['npm', '--version']),
                systemd=probe.run(['systemctl', 'show', '--property=Version', '--value']), postgres_major=16)


def service_contract(source_files, target_files):
    # Unsupported service/Compose/config changes are refused, never merged.
    names = {n for n in source_files.keys() | target_files.keys() if n.startswith(('templates/', 'scripts/postgres/')) or n == 'docker-compose.yml'}
    reviewed_transitions = {
        'templates/systemd/craftcore-backend.service', 'templates/systemd/craftcore-web.service',
        'templates/systemd/craftcore-mcp-remote.service', 'templates/nginx/web.conf', 'templates/nginx/mcp.conf',
        'scripts/postgres/provision.py', 'scripts/postgres/uninstall.py'}
    if any(source_files.get(n) != target_files.get(n) for n in names - reviewed_transitions):
        raise Refusal('Service, configuration, PostgreSQL or Compose source contract differs.')


V2_INVARIANTS = {'session_absent', 'session_present', 'database_unversioned_libc',
                 'database_versioned_libc', 'unsafe_environment_refusal'}
DATABASE_ENVIRONMENT = dict(postgres_major=16, encoding='UTF8', provider='c',
                            icu_locale=None, collation_versions='self-consistent')
RUNTIME_FAMILIES = dict(python='3.12', node=22, npm=10, systemd=255, postgres_major=16)


def validate_v2_prerequisites(p):
    if set(p) != {'structural_catalog', 'database_environment_contract', 'session_contract',
                  'source_dependencies', 'target_dependencies', 'runtime', 'file_contract',
                  'source_layout', 'target_layout', 'capacity_bytes'}:
        raise ValueError()
    catalog = p['structural_catalog']
    if (not isinstance(catalog, dict) or set(catalog) != {'relations','columns','constraints','indexes','sequences'}
            or not all(isinstance(rows, list) for rows in catalog.values())
            or p['database_environment_contract'] != DATABASE_ENVIRONMENT
            or p['runtime'] != RUNTIME_FAMILIES):
        raise ValueError()
    session = p['session_contract']
    if (not isinstance(session, dict) or set(session) != {'absent_allowed','supported_session_formats'}
            or session['absent_allowed'] is not True or not isinstance(session['supported_session_formats'], list)
            or not 1 <= len(session['supported_session_formats']) <= 8):
        raise ValueError()
    from .mtproto import SUPPORTED_SCHEMA_SHA256
    seen = set()
    for item in session['supported_session_formats']:
        if (set(item) != {'schema_sha256','user_version','telethon_session_version','source_dependency_version','target_dependency_version'}
                or not isinstance(item['schema_sha256'], str) or not HASH.fullmatch(item['schema_sha256'])
                or item['schema_sha256'] != SUPPORTED_SCHEMA_SHA256 or item['schema_sha256'] in seen or type(item['user_version']) is not int or item['user_version'] != 0
                or type(item['telethon_session_version']) is not int or item['telethon_session_version'] != 8
                or item['source_dependency_version'] != '1.44.0' or item['target_dependency_version'] != '1.44.0'):
            raise ValueError()
        seen.add(item['schema_sha256'])
    for side in ('source','target'):
        versions = {r['name'].lower():r['version'] for r in p[side+'_dependencies']['backend']}
        if versions.get('telethon') != '1.44.0':
            raise Refusal('Both releases must support the declared Telethon session format.')


def validate_runtime(observed, contract):
    if contract != RUNTIME_FAMILIES or observed.get('postgres_major') != 16:
        raise Refusal('Unsupported runtime family contract.')
    patterns = dict(python=r'Python 3\.12\.[0-9]+(?:[^\r\n]*)', node=r'v22\.[0-9]+\.[0-9]+',
                    npm=r'10(?:\.[0-9]+){1,2}', systemd=r'255(?:[. -][^\r\n]*)?')
    if set(observed) != set(RUNTIME_FAMILIES) or any(not isinstance(observed[k],str) or not re.fullmatch(pattern,observed[k]) for k,pattern in patterns.items()):
        raise Refusal('Runtime is outside the supported Python/Node/npm/systemd families.')


def validate_database_environment(rows):
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], list) or len(rows[0]) != 7:
        raise Refusal('PostgreSQL environment observation is incomplete.')
    encoding, collate, ctype, provider, icu, recorded, actual = rows[0]
    if (encoding != 'UTF8' or provider != 'c' or icu is not None
            or any(not isinstance(locale,str) or not 1 <= len(locale) <= 256 or any(ord(c)<32 for c in locale) for locale in (collate,ctype))
            or recorded != actual or recorded is not None and (not isinstance(recorded,str) or not recorded)):
        raise Refusal('Unsupported PostgreSQL environment or unsafe collation version mismatch.')
    return rows


def validate_session_fingerprint(fingerprint, contract):
    if fingerprint is None:
        if contract['absent_allowed'] is not True:
            raise Refusal('Absent Telegram session is unsupported by this pair.')
    elif fingerprint not in {item['schema_sha256'] for item in contract['supported_session_formats']}:
        raise Refusal('Unknown or incompatible Telegram session format.')
