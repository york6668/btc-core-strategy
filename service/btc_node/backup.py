"""Recover only current business uses, with a single consistent source clock."""
from __future__ import annotations

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import os
from pathlib import Path
import re
import tempfile

from .codec import Blobs, Conflict, encode, fingerprint_file, millis, sync_directory
from .database import Database
from .retention import Scope, pages, BATCH
from .lifecycle import checkpoint
from . import schema

FORMAT = 'BTC_LIVE_RECOVERY_V2'


def identifier(value):
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', value):
        raise ValueError('invalid SQL identifier in recovery set')
    return '`' + value + '`'


@contextmanager
def content_lock(db):
    """Exclude physical collection, not trading, throughout snapshot and copy."""
    lock = 'btc-content:' + db.settings['mysql']['database']
    if db.one('SELECT GET_LOCK(%s,0) AS ok', (lock,))['ok'] != 1:
        raise Conflict('another content operation is active')
    try:
        yield
    finally:
        if db.connection.open:
            db.one('SELECT RELEASE_LOCK(%s)', (lock,))


def tables(db):
    return {next(iter(r.values())) for r in db.rows('SHOW TABLES')}


@contextmanager
def snapshot(db, *, now=None):
    reader = Database(db.settings)
    try:
        reader.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        reader.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        yield Scope(reader, millis(now))
    finally:
        reader.close()


def create(db, destination):
    with content_lock(db), snapshot(db) as scope:
        return write(scope, destination)


def _copy(source, destination, digest):
    # Both directories are private and immutable. Only a fresh name can be
    # linked. A different mount still uses the durable streaming copy.
    original, target = source.path(digest), destination.path(digest)
    if original.is_symlink() or original.parent.is_symlink() or target.parent.is_symlink() or target.is_symlink():
        raise Conflict('content store link is not trusted')
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.link(original, target)
    except FileExistsError:
        if not target.samefile(original):
            raise Conflict('another recovery already occupies the target')
    except OSError:
        source.materialize(digest, target)
        return
    if fingerprint_file(target) != digest:
        raise Conflict('damaged recovery object')


def _copy_page(pool, source, target, digests):
    for _ in pool.map(lambda d: _copy(source, target, d), digests):
        pass


def _discard_interrupted(scope, destination):
    """A killed recovery writer cannot run TemporaryDirectory's cleanup."""
    from .collection import identity_of
    attempt = scope.db.metadata('maintenance.attempt') or {}
    if (attempt.get('stage') != 'RECOVERY' or attempt.get('state') != 'RUNNING'
            or destination.name != 'live-' + attempt.get('generation', '')
            or destination.parent != Path(scope.db.settings['backup_directory'])):
        return
    for stage in destination.parent.glob('.building-*'):
        marker = stage / 'building.json'
        if (stage.is_symlink() or not stage.is_dir() or marker.is_symlink() or not marker.is_file()
                or marker.stat().st_size > 4096):
            continue
        try:
            header = json.loads(marker.read_bytes())
        except ValueError:
            continue
        if (not isinstance(header, dict) or header.get('destination') != destination.name
                or header.get('database') != identity_of(scope.db) or header.get('format') != FORMAT
                or header.get('schema') != schema.VERSION or type(header.get('created_ms')) is not int
                or not attempt['preview']['at_ms'] <= header['created_ms'] <= scope.at):
            continue
        # Only this interrupted generation, under the original content lock.
        # Leave foreign names and links alone. The prior live set is elsewhere.
        objects = stage / 'objects'
        if objects.is_dir() and not objects.is_symlink():
            for bucket in objects.iterdir():
                if bucket.is_symlink() or not bucket.is_dir() or not re.fullmatch('[a-f0-9]{2}', bucket.name):
                    continue
                for index, path in enumerate(bucket.iterdir()):
                    if index % BATCH == 0:
                        checkpoint()
                    if re.fullmatch('[a-f0-9]{62}', path.name) and not path.is_symlink() and path.is_file():
                        path.unlink()
                if not any(bucket.iterdir()):
                    bucket.rmdir()
            if not any(objects.iterdir()):
                objects.rmdir()
        for name in ('database.jsonl.gz', 'manifest.json'):
            file = stage / name
            if not file.is_symlink() and file.is_file():
                file.unlink()
        if all(path == marker for path in stage.iterdir()):
            marker.unlink()
            stage.rmdir()


def write(scope, destination):
    """Copy immutable bytes after projection, never back up an expired store."""
    if scope.runs or scope.db.one("SELECT 1 FROM operations WHERE status<>'COMMITTED' LIMIT 1"):
        raise Conflict('wait for the original active operation before freezing recovery data')
    if not scope.supported:
        raise Conflict('migrate revision identities before publishing a recovery set')
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    checkpoint(force=True)
    _discard_interrupted(scope, destination)
    with tempfile.TemporaryDirectory(prefix='.building-', dir=destination.parent) as temporary:
        return _build(scope, Path(temporary), destination)


def _build(scope, stage, destination):
    from .collection import identity_of
    header = {'format': FORMAT, 'created_ms': scope.at, 'schema': schema.VERSION,
              'database': identity_of(scope.db)}
    (stage / 'building.json').write_bytes(encode({**header, 'destination': destination.name}))
    counts = {}
    database = stage / 'database.jsonl.gz'
    with gzip.open(database, 'wb', compresslevel=2) as stream:
        stream.write(encode(header))
        for table in sorted(tables(scope.db)):
            counts[table] = 0
            for row in scope.rows(table):
                if counts[table] % BATCH == 0:
                    checkpoint()
                stream.write(encode({'table': table, 'row': row}))
                counts[table] += 1
    if counts['blobs'] != len(scope.blobs) or counts['entity_versions'] != len(scope.versions):
        raise Conflict('recovery projection refers to missing content')
    objects = Blobs(stage / 'objects')
    with ThreadPoolExecutor(max_workers=4) as pool:
        for group in pages(sorted(scope.blobs)):
            checkpoint()
            _copy_page(pool, scope.db.blobs, objects, group)
    manifest = {**header, 'completed_ms': millis(), 'tables': counts,
                'database_sha256': fingerprint_file(database)}
    (stage / 'manifest.json').write_bytes(encode(manifest))
    for path in (stage / 'manifest.json', database):
        with path.open('rb') as handle:
            os.fsync(handle.fileno())
    for directory in objects.root.iterdir():
        sync_directory(directory)
    sync_directory(objects.root)
    (stage / 'building.json').unlink()
    sync_directory(stage)
    os.rename(stage, destination)
    sync_directory(destination.parent)
    return {'backup': str(destination), **manifest}


def verify(source, *, deep=True):
    source = Path(source)
    if source.is_symlink() or (source / 'manifest.json').is_symlink():
        raise Conflict('unexpected recovery link')
    manifest = json.loads((source / 'manifest.json').read_bytes())
    database = source / 'database.jsonl.gz'
    if (manifest.get('format') != FORMAT or manifest.get('schema') != schema.VERSION
            or database.is_symlink() or fingerprint_file(database) != manifest['database_sha256']):
        raise Conflict('unrecognized, stale or damaged recovery set')
    if deep:
        counts = dict.fromkeys(manifest['tables'], 0)
        for table, row in rows(database, manifest):
            if counts[table] % BATCH == 0:
                checkpoint()
            counts[table] += 1
            if table == 'blobs':
                digest = row['digest']
                path = source / 'objects' / digest[:2] / digest[2:]
                if (not re.fullmatch('[0-9a-f]{64}', digest) or path.is_symlink()
                        or path.stat().st_size != row['byte_length'] or fingerprint_file(path) != digest):
                    raise Conflict('damaged recovery content')
        if counts != manifest['tables']:
            raise Conflict('recovery table counts differ')
    return manifest


def rows(path, manifest):
    with gzip.open(path, 'rb') as stream:
        header = json.loads(next(stream))
        if header != {k: manifest[k] for k in ('format', 'schema', 'created_ms', 'database')}:
            raise Conflict('recovery header changed')
        for line in stream:
            item = json.loads(line)
            table = item['table']
            if table not in manifest['tables']:
                raise Conflict('unregistered recovery table')
            yield table, item['row']


def _insert(db, table, batch):
    columns = tuple(batch[0])
    sql = ('INSERT INTO ' + identifier(table) + ' (' + ','.join(map(identifier, columns))
           + ') VALUES (' + ','.join('%s' for _ in columns) + ')')
    with db.connection.cursor() as cursor:
        cursor.executemany(sql, [tuple(row[k] for k in columns) for row in batch])


def check(db):
    """MySQL does not validate earlier inserts when FK checking resumes."""
    keys = db.rows('SELECT TABLE_NAME AS child, REFERENCED_TABLE_NAME AS parent,CONSTRAINT_NAME AS fk,'
                   'COLUMN_NAME AS col,REFERENCED_COLUMN_NAME AS target FROM information_schema.key_column_usage '
                   'WHERE table_schema=DATABASE() AND referenced_table_name IS NOT NULL')
    groups = {}
    for k in keys:
        groups.setdefault((k['child'], k['parent'], k['fk']), []).append((k['col'], k['target']))
    for (child, parent, _), columns in groups.items():
        join = ' AND '.join('c.' + identifier(c) + '=p.' + identifier(p) for c, p in columns)
        present = ' AND '.join('c.' + identifier(c) + ' IS NOT NULL' for c, _ in columns)
        if db.one('SELECT 1 FROM ' + identifier(child) + ' c LEFT JOIN ' + identifier(parent) + ' p ON ' + join
                  + ' WHERE ' + present + ' AND p.' + identifier(columns[0][1]) + ' IS NULL LIMIT 1'):
            raise Conflict('missing ' + parent + ' for ' + child)
    for target in ('entity_versions', 'revision_index'):
        if db.one('SELECT 1 FROM entities e LEFT JOIN ' + target + ' r ON r.entity_key=e.entity_key '
                  'AND r.version=e.current_version WHERE r.version IS NULL LIMIT 1'):
            raise Conflict('unresolved current revision in ' + target)
    if db.one("SELECT 1 FROM dependencies d LEFT JOIN blobs b ON b.digest=d.target_key "
              "WHERE d.target_type='BLOB' AND b.digest IS NULL LIMIT 1"):
        raise Conflict('missing cited source')


def restore(db, source):
    """No historical DDL execution. Nothing becomes visible until validated."""
    from itertools import groupby
    from .collection import trim_restored
    source = Path(source)
    manifest = verify(source, deep=False)
    with db.writer():
        existing = tables(db)
        for table in existing:
            if table != 'node_schema' and db.one('SELECT 1 FROM ' + identifier(table) + ' LIMIT 1'):
                raise Conflict('restore only into an empty database')
        db.initialize()
        if set(manifest['tables']) != tables(db):
            raise Conflict('recovery schema differs from this release')
        archived = Blobs(source / 'objects')
        counts = dict.fromkeys(manifest['tables'], 0)
        db.execute('SET FOREIGN_KEY_CHECKS=0')
        try:
            with db.transaction(), ThreadPoolExecutor(max_workers=4) as pool:
                for table, group in groupby(rows(source / 'database.jsonl.gz', manifest), lambda r: r[0]):
                    for page in pages((r for _, r in group), lambda r: r.get('byte_length', 0)):
                        counts[table] += len(page)
                        if table == 'node_schema':
                            if page != [dict(singleton=1, version=schema.VERSION)]:
                                raise Conflict('recovery schema mismatch')
                            continue
                        if table == 'blobs':
                            _copy_page(pool, archived, db.blobs, (r['digest'] for r in page))
                        _insert(db, table, page)
                pool.shutdown(wait=True)
                if counts != manifest['tables']:
                    raise Conflict('restored table counts differ')
                db.execute('SET FOREIGN_KEY_CHECKS=1')
                for directory in db.blobs.root.iterdir():
                    if directory.is_dir() and re.fullmatch('[0-9a-f]{2}', directory.name):
                        sync_directory(directory)
                sync_directory(db.blobs.root)
                # A previous maintenance selection is identity-bound to the original
                # node and must never run on the restored database.
                db.execute("DELETE FROM node_metadata WHERE name IN ('maintenance.attempt','maintenance.daily','maintenance')")
                # Re-evaluate purposes against the restoration time before admission.
                trim_restored(db, Scope(db, millis()))
                check(db)
        finally:
            db.execute('SET FOREIGN_KEY_CHECKS=1')
        return {'restored': True, 'input_tables': counts, 'source': str(source)}
