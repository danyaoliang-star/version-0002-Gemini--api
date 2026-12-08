"""Plan or rehearse the additive family-health schema migration on a stopped installation's clone."""

import argparse
import json
import os
import re
from pathlib import Path
from tempfile import gettempdir

from sqlalchemy import UniqueConstraint, create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from backend.health_facts import HealthFact, HealthFactRevision
from backend.health_memory_foundation import MemoryExtractionConsent
from backend.main import Base


VERSION = 'family-health-1'
ADDITIONS = {
    'report_subject_check', 'report_investigation_scope', 'knowledge_clinical_reviews',
    'observation_session', 'member_grant_revocation',
}
STAGE_TWO = 'family-health-2'
STAGE_TWO_ADDITIONS = {'followup_revision', 'plan_adjustment_event'}
STAGE_THREE_A = 'family-health-3a'
STAGE_THREE_A_ADDITIONS = {HealthFact.__tablename__, HealthFactRevision.__tablename__}
STAGE_THREE_B = 'family-health-3b'
STAGE_THREE_B_ADDITIONS = {MemoryExtractionConsent.__tablename__}
STAGES = {'1': VERSION, '2': STAGE_TWO, '3a': STAGE_THREE_A, '3b': STAGE_THREE_B}
ELIGIBLE_ADDITIONS = {
    VERSION: ADDITIONS,
    STAGE_TWO: ADDITIONS | STAGE_TWO_ADDITIONS,
    STAGE_THREE_A: STAGE_THREE_A_ADDITIONS,
    STAGE_THREE_B: STAGE_THREE_B_ADDITIONS,
}
FUTURE_TABLES = {
    VERSION: STAGE_TWO_ADDITIONS | STAGE_THREE_A_ADDITIONS | STAGE_THREE_B_ADDITIONS,
    STAGE_TWO: STAGE_THREE_A_ADDITIONS | STAGE_THREE_B_ADDITIONS,
    STAGE_THREE_A: STAGE_THREE_B_ADDITIONS,
    STAGE_THREE_B: set(),
}


def column_type(column, dialect):
    compiled = str(column.compile(dialect=dialect)).upper()
    compiled = re.sub(r'\s+(?:CHARACTER SET|COLLATE)\s+[A-Z0-9_]+', '', compiled)
    return 'BOOLEAN' if compiled in ('BOOL', 'BOOLEAN', 'TINYINT(1)') else compiled


def schema_plan(connection, version=VERSION):
    schema = inspect(connection)
    modeled = {name: table for name, table in Base.metadata.tables.items()
               if name not in FUTURE_TABLES[version]}
    additions = ELIGIBLE_ADDITIONS[version]
    actual = set(schema.get_table_names())
    missing = set(modeled) - actual
    differences = {}
    for name in sorted(actual & set(modeled)):
        actual_columns = {column['name']: column for column in schema.get_columns(name)}
        expected_columns = {column.name: column for column in modeled[name].columns}
        shared = actual_columns.keys() & expected_columns.keys()
        changed = {}
        for column in sorted(shared):
            present = (column_type(actual_columns[column]['type'], connection.dialect), actual_columns[column]['nullable'])
            expected = (column_type(expected_columns[column].type, connection.dialect), expected_columns[column].nullable)
            if present != expected:
                changed[column] = {'actual': present, 'expected': expected}
        missing_columns = sorted(expected_columns.keys() - actual_columns.keys())
        extra_columns = sorted(actual_columns.keys() - expected_columns.keys())
        primary_key = schema.get_pk_constraint(name)['constrained_columns']
        expected_key = [column.name for column in modeled[name].primary_key]
        if missing_columns or extra_columns or changed or primary_key != expected_key:
            differences[name] = {'missing_columns': missing_columns, 'extra_columns': extra_columns,
                                 'column_type_or_nullability': changed, 'primary_key_changed': primary_key != expected_key}
        if name in STAGE_THREE_A_ADDITIONS | STAGE_THREE_B_ADDITIONS:
            constraints = fact_constraint_differences(schema, name, modeled[name])
            if constraints:
                differences.setdefault(name, {}).update(constraints)
    return {'version': version, 'existing_tables': len(actual), 'model_tables': len(modeled),
            'additive_tables': sorted(missing & additions), 'unplanned_missing': sorted(missing - additions),
            'unmodeled_tables': sorted(actual - set(modeled)), 'column_differences': differences}


def fact_constraint_differences(schema, name, modeled):
    actual_fks = {(tuple(key['constrained_columns']), key['referred_table'], tuple(key['referred_columns']))
                  for key in schema.get_foreign_keys(name)}
    expected_fks = {(tuple(element.parent.name for element in key.elements), key.referred_table.name,
                     tuple(element.column.name for element in key.elements)) for key in modeled.foreign_key_constraints}
    actual_unique = {tuple(key['column_names']) for key in schema.get_unique_constraints(name)}
    expected_unique = {tuple(key.columns.keys()) for key in modeled.constraints if isinstance(key, UniqueConstraint)}
    expected_unique.update(tuple(index.columns.keys()) for index in modeled.indexes if index.unique)
    return {label: {'actual': sorted(actual), 'expected': sorted(expected)}
            for label, actual, expected in (('foreign_keys', actual_fks, expected_fks),
                                            ('unique_constraints', actual_unique, expected_unique))
            if actual != expected}


def baseline_rows(connection, names):
    result = {}
    for name in sorted(names):
        identifier = connection.dialect.identifier_preparer.quote_identifier(name)
        count = connection.scalar(text(f'SELECT COUNT(*) FROM {identifier}'))
        _, checksum = connection.execute(text(f'CHECKSUM TABLE {identifier} EXTENDED')).one()
        if checksum is None:
            raise ValueError(f'MySQL did not provide a checksum for {name}.')
        result[name] = {'rows': count, 'checksum': str(checksum)}
    return result


def verify_original_tables(connection, manifest):
    observed = baseline_rows(connection, manifest['original_tables'])
    changed = [name for name in observed if observed[name] != manifest['original_tables'][name]]
    if changed:
        raise ValueError('Original table row counts or checksums changed: ' + ', '.join(changed))
    return observed


def verify_plan(plan):
    if plan['unplanned_missing'] or plan['unmodeled_tables'] or plan['column_differences']:
        raise ValueError('Schema has differences outside this additive migration. Review the dry-run output first.')


def change_schema(connection, action, manifest, datadir, version=VERSION):
    database = connection.scalar(text('SELECT DATABASE()'))
    lock = f'family-health-1:{database}'[:64]
    if connection.scalar(text('SELECT GET_LOCK(:lock, 10)'), {'lock': lock}) != 1:
        raise ValueError('Could not acquire the schema migration lock.')
    try:
        planned = schema_plan(connection, version)
        actual = set(inspect(connection).get_table_names())
        if action == 'snapshot':
            verify_plan(planned)
            return {**planned, 'database': database, 'datadir': str(datadir),
                    'original_tables': baseline_rows(connection, actual)}
        if (manifest['version'], manifest['database'], manifest['datadir']) != (version, database, str(datadir)):
            raise ValueError('Snapshot receipt does not match this schema and clone directory.')
        names = set(manifest['additive_tables'])
        originals = set(manifest['original_tables'])
        additions = ELIGIBLE_ADDITIONS[version]
        if (not names.issubset(additions) or names & originals or actual - originals - names
                or originals - actual):
            raise ValueError('The live schema differs from the snapshot receipt.')
        verify_plan(planned)
        verify_original_tables(connection, manifest)
        if action == 'apply':
            # MySQL DDL commits implicitly. Each table is independently
            # retryable and the snapshot is checked again after each run.
            for table in Base.metadata.sorted_tables:
                if table.name in names:
                    table.create(connection, checkfirst=True)
        if action == 'rollback':
            existing = names & actual
            if any(item['rows'] for item in baseline_rows(connection, existing).values()):
                raise ValueError('A new table has data. Keep all tables and restore or reconcile from a verified backup.')
            for table in reversed(Base.metadata.sorted_tables):
                if table.name in existing:
                    table.drop(connection, checkfirst=True)
        current = schema_plan(connection, version)
        verify_plan(current)
        verify_original_tables(connection, manifest)
        missing = set(current['additive_tables'])
        if action in ('apply', 'verify') and missing:
            raise ValueError('Migration is incomplete.')
        if action == 'rollback' and missing != names:
            raise ValueError('Rollback did not restore the snapshot schema.')
        return {**current, 'original_tables_verified': len(originals),
                'original_rows_verified': sum(item['rows'] for item in manifest['original_tables'].values())}
    finally:
        connection.execute(text('SELECT RELEASE_LOCK(:lock)'), {'lock': lock})


def isolated_datadir(connection, expected, url, version):
    active, port, database = connection.execute(text('SELECT @@datadir, @@port, DATABASE()')).one()
    datadir = Path(active).resolve(strict=True)
    if datadir != expected.resolve(strict=True) or not datadir.parent.name.startswith('xiaokang-family-health-rehearsal-'):
        raise ValueError('Write or snapshot operations require the verified isolated rehearsal directory.')
    if version in (STAGE_THREE_A, STAGE_THREE_B) and (datadir.name != 'data' or not datadir.is_relative_to(Path(gettempdir()).resolve())
                                     or database != url.database or int(port) != url.port):
        raise ValueError('Stage 3 requires the exact isolated temporary MySQL instance and schema.')
    return datadir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['plan', 'snapshot', 'apply', 'verify', 'verify-backup', 'rollback'])
    parser.add_argument('--expect-datadir', type=Path)
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--stage', choices=STAGES, default='1')
    args = parser.parse_args()
    version = STAGES[args.stage]
    raw_url = os.getenv('FAMILY_HEALTH_MIGRATION_URL')
    if not raw_url:
        parser.error('Set FAMILY_HEALTH_MIGRATION_URL for the isolated instance.')
    url = make_url(raw_url)
    if url.get_backend_name() != 'mysql' or url.host not in ('127.0.0.1', 'localhost', '::1'):
        parser.error('FAMILY_HEALTH_MIGRATION_URL must refer to a local MySQL server.')
    if version in (STAGE_THREE_A, STAGE_THREE_B) and (not args.expect_datadir or not url.port or not (url.database or '').endswith('_qa')
                                     or url.database == '_qa' or set(url.query) - {'charset'}):
        parser.error('Stage 3 requires --expect-datadir, an explicit loopback port and an isolated _qa schema.')
    if args.action != 'plan' and (not args.receipt or not args.expect_datadir):
        parser.error('Use --receipt and --expect-datadir with the isolated clone.')
    engine = create_engine(url, hide_parameters=True)
    try:
        with engine.connect() as connection:
            if args.expect_datadir and (args.action != 'plan' or version in (STAGE_THREE_A, STAGE_THREE_B)):
                datadir = isolated_datadir(connection, args.expect_datadir, url, version)
            if args.action == 'plan':
                result = schema_plan(connection, version)
            else:
                if args.action == 'snapshot':
                    result = change_schema(connection, args.action, {}, datadir, version)
                    with args.receipt.open('x', encoding='utf-8') as output:
                        json.dump(result, output, ensure_ascii=False, indent=2)
                    result = {key: value for key, value in result.items() if key not in ('datadir', 'original_tables')}
                else:
                    manifest = json.loads(args.receipt.read_text(encoding='utf-8'))
                    if args.action == 'verify-backup':
                        if (manifest['version'] != version or manifest['database'] != connection.scalar(text('SELECT DATABASE()'))
                                or set(inspect(connection).get_table_names()) != set(manifest['original_tables'])):
                            raise ValueError('The restored schema differs from the isolated migration baseline.')
                        verified = verify_original_tables(connection, manifest)
                        result = {**schema_plan(connection, version), 'original_tables_verified': len(verified),
                                  'original_rows_verified': sum(table['rows'] for table in verified.values())}
                    else:
                        result = change_schema(connection, args.action, manifest, datadir, version)
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (SQLAlchemyError, OSError, ValueError, KeyError) as exc:
        details = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        parser.exit(1, f'Migration stopped: {details}\n')
    finally:
        engine.dispose()


if __name__ == '__main__':
    main()
