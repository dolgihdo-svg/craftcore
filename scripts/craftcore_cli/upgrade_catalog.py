"""Read-only PostgreSQL 16 structural contract for U/R R1, without app imports."""
from __future__ import annotations

# Catalog values are compared in full (not counts or source filenames). Unknown
# supported-schema objects remain subject to Backup's stricter ownership gates.
QUERIES = {
    'database': "SELECT pg_encoding_to_char(encoding),datcollate,datctype,datlocprovider,daticulocale,datcollversion,pg_database_collation_actual_version(oid) FROM pg_database WHERE datname=current_database()",
    'relations': "SELECT c.relname,c.relkind,c.relpersistence,c.relreplident,c.reloptions FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' ORDER BY c.relname",
    'columns': "SELECT c.relname,a.attnum,a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attidentity,a.attgenerated,pg_get_expr(d.adbin,d.adrelid),co.collname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum LEFT JOIN pg_collation co ON co.oid=a.attcollation WHERE n.nspname='public' AND a.attnum>0 AND NOT a.attisdropped ORDER BY c.relname,a.attnum",
    'constraints': "SELECT c.relname,k.conname,k.contype,k.condeferrable,k.condeferred,k.convalidated,pg_get_constraintdef(k.oid,true) FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' ORDER BY c.relname,k.conname",
    'indexes': "SELECT c.relname,i.relname,x.indisvalid,x.indisready,x.indisunique,x.indisprimary,pg_get_indexdef(x.indexrelid) FROM pg_index x JOIN pg_class c ON c.oid=x.indrelid JOIN pg_class i ON i.oid=x.indexrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' ORDER BY c.relname,i.relname",
    'sequences': "SELECT sequencename,data_type,start_value,min_value,max_value,increment_by,cycle,cache_size FROM pg_sequences WHERE schemaname='public' ORDER BY sequencename",
}


def inspect_catalog(connection):
    # Additional executable schema objects are unsupported even if a publisher
    # includes them in a declaration. No SQL from a declaration is executed.
    for query in (
        "SELECT count(*) FROM pg_event_trigger",
        "SELECT count(*) FROM pg_publication",
        "SELECT count(*) FROM pg_collation c JOIN pg_namespace n ON n.oid=c.collnamespace WHERE n.nspname='public'",
        "SELECT count(*) FROM pg_database WHERE datname=current_database() AND datcollversion IS DISTINCT FROM pg_database_collation_actual_version(oid)",
        "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT t.tgisinternal",
        "SELECT count(*) FROM pg_rewrite r JOIN pg_class c ON c.oid=r.ev_class JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public'",
        "SELECT count(*) FROM pg_policy p JOIN pg_class c ON c.oid=p.polrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public'",
        "SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace WHERE n.nspname='public' AND t.typtype IN ('e','d','r','m')",
        "SELECT count(*) FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND a.attisdropped",
    ):
        if connection.execute(query).fetchone()[0]:
            raise ValueError('unsupported catalog object')
    result = {name: [list(row) for row in connection.execute(query).fetchall()]
              for name, query in QUERIES.items()}
    if any(row[1] not in ('r', 'i', 'S') for row in result['relations']):
        raise ValueError('unsupported relation kind')
    return result
