"""Code-owned historical A012 transition; no report-based operational authority."""
from .common import release_path
from pathlib import Path
import ast
from .common import Refusal, digest, encoded, parse_json, read_file
from . import upgrade_compatibility as compat

FORMAT = 'craftcore-transition-v1'
SOURCE_ARCHIVE = 'e3815445f8868c3fbfd46811a7e387a1398e8714effb93e9d655de031e63ce3f'
SUPPORT = dict(id='historical-a012-schema2-to-schema3-v1', source_version='0.1.2',
               source_archive_sha256=SOURCE_ARCHIVE, source_state=2, target_state=3,
               application_schema=0, database_migration='none', filesystem_conversion='legacy-ext4-v1')


MODERN_SUPPORT = dict(id='community-schema3-unchanged-db-v1', source_state=3, target_state=3,
                      application_schema=0, database_migration='none', filesystem_conversion='none')

def ddl_contract(files):
    result = []
    for name in sorted(files):
        if name.startswith('apps/server/app/') and name.endswith('.py'):
            _, raw = files[name]
            for node in ast.walk(ast.parse(raw, filename=name)):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    import re
                    if re.search(r'\b(?:CREATE|ALTER|DROP)\s+(?:TABLE|INDEX|SEQUENCE|TYPE|EXTENSION)', node.value, re.I):
                        result.append((name, ' '.join(node.value.split())))
    return sorted(result)


def transition(source, target, kind):
    if source['release']['version'] == target['release']['version']:
        if (source.get('schema') != 3 or kind != 'development'
                or source.get('package_kind') != 'development' or target.get('package_kind') != 'development'
                or not source.get('package_sha256') or not target.get('package_sha256')
                or source['package_sha256'] == target['package_sha256']
                or source['release']['schema_level'] != target['release']['schema_level']):
            raise Refusal('Same-version correction requires distinct verified development packages for schema 3.')
    else:
        compat.transition(source, target)


def declaration(upgrader, source_files, files, target):
    source=upgrader.state
    modern = source['schema'] == 3
    if (source['release']['schema_level'] != 0 or not modern and
            (source['schema'] != 2 or source['release']['version'] != '0.1.2' or source['archive_sha256'] != SOURCE_ARCHIVE)):
        raise Refusal('Unsupported source installation format; no adoption or application DB migration is available.')
    if modern and (not source.get('directory_filesystem_identity') or not source.get('database_structural_catalog')):
        raise Refusal('Schema 3 requires verified filesystem and structural database metadata.')
    transition(source, target, upgrader.package['kind'])
    if target['release']['schema_level'] != 0 or ddl_contract(source_files) != ddl_contract(files):
        raise Refusal('This transition has no application DB migration; schema-producing application inputs differ.')
    for name in ('python/dependency-freeze.json','python/backend.lock','python/mcp.lock','python/build.lock'):
        if source_files.get(name) != files.get(name):
            raise Refusal('This historical path requires the implemented unchanged Python dependency contract.')
    from .upgrade import catalog
    from .mtproto import layout_check, SUPPORTED_SCHEMA_SHA256
    observed=catalog(upgrader.probe,release_path(upgrader.layout, source),upgrader.layout,source)
    compat.validate_database_environment(observed['database'])
    if modern and source['database_structural_catalog'] != {k:v for k,v in observed.items() if k != 'database'}:
        raise Refusal('Source database structural contract differs from installed schema 3 state.')
    deps=compat.observe_dependencies(upgrader.probe,release_path(upgrader.layout, source))
    p=dict(structural_catalog={k:v for k,v in observed.items() if k!='database'},
        database_environment_contract=compat.DATABASE_ENVIRONMENT,
        session_contract=dict(absent_allowed=True,supported_session_formats=[dict(schema_sha256=SUPPORTED_SCHEMA_SHA256,
            user_version=0,telethon_session_version=8,source_dependency_version='1.44.0',target_dependency_version='1.44.0')]),
        source_dependencies=deps,target_dependencies=deps,runtime=compat.RUNTIME_FAMILIES,
        file_contract='unchanged-public-core-v1',source_layout=layout_check(upgrader.layout,source,release_path(upgrader.layout, source))[0],
        target_layout='persistent-v1',capacity_bytes=dict(release=2*1024**3,state=1024**3,backup=1024**3))
    value=dict(format='craftcore-transition-v2' if modern or upgrader.package_inputs else FORMAT,
        source=compat.identity(source),target=compat.identity(target),directions=['forward'],
        prerequisites=p,support=MODERN_SUPPORT if modern else SUPPORT,build=upgrader.package,
        release_notes='Supported control metadata transition with unchanged application DB.')
    validate(value,source,target)
    return value,encoded(value),{}


def validate(value,source,target):
    try:
        if (set(value)!={'format','source','target','directions','prerequisites','support','build','release_notes'}
                or value['format'] not in (FORMAT, 'craftcore-transition-v2')
                or value['support'] not in (SUPPORT, MODERN_SUPPORT)
                or value['support'] == MODERN_SUPPORT and (value['format'] == FORMAT or source.get('schema') != 3)
                or value['support'] == SUPPORT and (value['source']['archive_sha256'] != SOURCE_ARCHIVE
                                                  or value['source']['release']['version'] != '0.1.2')
                or value['source']!=compat.identity(source) or value['target']!=compat.identity(target)
                or value['directions']!=['forward'] or value['build']['kind'] not in ('development', 'release')
                or value['format'] == FORMAT and value['build']['kind'] != 'development'
                or target.get('package_sha256', value['build']['sha256']) != value['build']['sha256']
                or not compat.HASH.fullmatch(value['build']['sha256'])
                or not isinstance(value['build']['instance'],str) or not value['build']['instance']
                or len(encoded(value))>900000):
            raise ValueError()
        for s in (source,target):
            if digest(encoded(s['files']))!=s['inputs_sha256']:raise ValueError()
        transition(source, target, value['build']['kind'])
        compat.validate_v2_prerequisites(value['prerequisites'])
    except (KeyError,ValueError,TypeError):
        raise Refusal('Unsupported deterministic transition or bound content identity.') from None
    return value
