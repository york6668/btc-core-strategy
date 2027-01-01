"""Bounded, content-checked expiration. Only selected identities still outside all live uses may be removed."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import gzip
import json
import os
from pathlib import Path
import re
import tempfile

from . import backup, expiry_files, reader_retention
from .lifecycle import checkpoint
from .codec import Conflict, encode, fingerprint, fingerprint_file, millis
from .retention import BATCH, HASH, OLD_STORE, pages, placeholders, selected

FORMAT = 'BTC_EXPIRY_V3'
# The immutable owner and original digest form the approval boundary. Children
# (dependencies, operation bodies, indexes) are discarded with their exact owner.
FIELDS = {
    'review_requirements': ('requirement_key', 'opened_ms'),
    'entity_versions': ('entity_key', 'version', 'digest'),
    'node_metadata': ('name', 'digest'),
    'operations': ('operation_id', 'request_digest', 'result_digest'),
    'observations': ('observation_key', 'digest'),
    'series_retrievals': ('retrieval_key', 'source_digest'),
    'series_originals': ('source_digest', 'original_digest'),
    **reader_retention.DETAILS,
    'collector_attachments': ('chat_id', 'message_id', 'revision', 'raw_digest'),
    'projection_sources': ('document_key', 'digest'),
    'collector_blobs': ('digest',),
    **{name: fields for name, (_, fields) in OLD_STORE.items()},
    'documents': ('document_key', 'digest', 'source_mtime_ns'),
    'blobs': ('digest', 'created_ms'),
}


def candidates(scope, table, *, held=None):
    db = scope.db
    skip = {
        'observations': scope.observations, 'series_retrievals': scope.retrievals,
        'series_originals': scope.originals, 'documents': scope.documents,
        'node_metadata': scope.metadata, 'collector_blobs': scope.attachments,
        'blobs': scope.blobs,
    }.get(table)
    fields = FIELDS[table]
    if table in OLD_STORE:
        if scope.direct:
            for row in db.iter_rows('SELECT ' + ','.join(fields) + ' FROM ' + table):
                if table.startswith('mo_') or row['database_key'] in scope.replaced:
                    yield [row[k] for k in fields], 0
        return
    if table == 'documents':
        from .catalog import safe_path
        authority = db.metadata('namespace:strategy')
    if table in scope.retired_reader:
        # Replies follow their parents in the transport. Retire a reply
        # first so a restarted scan can still identify its expired parent.
        for key in sorted(scope.retired_reader[table], reverse=table == 'collector_messages'):
            yield list(key), 0
        return
    extra = {
        'review_requirements': ',entity_key,cause_key,cause_version,resolved_ms',
        'documents': ',byte_length,namespace,kind,path', 'blobs': ',byte_length',
        'operations': ',status', 'collector_attachments': ',declared_bytes',
        'entity_versions': ',recorded_ms',
    }.get(table, '')
    sql = 'SELECT ' + ','.join(fields) + extra + ' FROM ' + table
    if table == 'entity_versions':
        sql += ' ORDER BY entity_key,version'
    if table == 'operations':
        sql += " WHERE status='COMMITTED'"
    for r in db.iter_rows(sql):
        first = r[fields[0]]
        if skip is not None and first in skip:
            continue
        if table == 'entity_versions' and (first, r['version']) in scope.versions:
            continue
        if table == 'review_requirements' and r['resolved_ms'] is None and (
                r['entity_key'], r['cause_key'], r['cause_version']) in scope.review_causes:
            continue
        if table == 'projection_sources' and (first in scope.documents or r['digest'] in scope.attachments):
            continue
        if table == 'collector_attachments' and (first, r['message_id'], r['revision']) not in scope.receipts:
            continue
        if table == 'documents' and (r['kind'] == 'SQLITE' or
                (r['kind'] == 'FILE' and r['namespace'] == 'strategy'
                 and r['path'].startswith('v4/runs/') and r['path'].endswith('.json'))):
            if held is None:
                # Restoration only trims imported SQL rows in an isolated store.
                yield [r[k] for k in fields], r['byte_length']
                continue
            try:
                if not authority or r['namespace'] != 'strategy':
                    raise Conflict('missing owner of retired projection')
                path = safe_path(authority['root'], r['path'])
                if path.is_symlink():
                    raise Conflict('changed projection link')
                if r['kind'] == 'SQLITE':
                    if not scope.direct or any(path.parent.glob(path.name + '-*')):
                        raise Conflict('unsettled SQLite projection')
                    checksum = fingerprint_file(path) if path.exists() else None
                    yield [*(r[k] for k in fields), checksum], r['byte_length']
                    continue
                if path.is_file() and path.stat().st_mtime_ns != r['source_mtime_ns']:
                    original = db.blobs.path(r['digest'])
                    if not original.is_file():
                        raise Conflict('unrecognized materialized strategy file')
                    if not original.samefile(path) and (checksum := fingerprint_file(path)) != r['digest']:
                        if checksum in scope.refs or max(r['byte_length'], path.stat().st_size) > 32 * 1024 * 1024:
                            raise Conflict('unresolved changed projection in retired strategy')
                        # Re-materializing an as-of clock may not change any other fact.
                        left, right = db.value(r['digest']), json.loads(path.read_bytes())
                        if not isinstance(left, dict) or not isinstance(right, dict):
                            raise Conflict('projection type changed since registration')
                        left.pop('as_of_ms', None)
                        right.pop('as_of_ms', None)
                        if left != right:
                            raise Conflict('projection content changed since registration')
                        yield [*(r[k] for k in fields), checksum], path.stat().st_size
                        continue
            except (Conflict, ValueError, FileNotFoundError):
                held['documents'] += 1
                continue
        yield [r[k] for k in fields], r.get('byte_length') or r.get('declared_bytes') or 0


def orphans(scope, *, held=None):
    """Use one digest prefix per scan. Never follow a link outside this CAS."""
    db = scope.db
    for directory in db.blobs.root.iterdir():
        checkpoint()
        if not re.fullmatch('[0-9a-f]{2}', directory.name) or directory.is_symlink() or not directory.is_dir():
            continue
        registered = {r['digest'] for r in db.iter_rows('SELECT digest FROM blobs WHERE digest LIKE %s',
                                                        (directory.name + '%',))}
        for path in directory.iterdir():
            digest = directory.name + path.name
            if HASH.fullmatch(digest) and digest not in registered and not path.is_symlink() and path.is_file():
                stat = path.stat()
                if stat.st_mtime_ns // 1000000 < scope.at:
                    yield [digest, stat.st_mtime_ns], stat.st_size


def preview(scope, destination=None, *, files=True):
    """No writer, DDL, pins, capacity markers or status updates on the source."""
    if scope.runs or scope.db.one("SELECT 1 FROM operations WHERE status<>'COMMITTED' LIMIT 1"):
        raise Conflict('defer expiration while a run or operation is in flight')
    counts, length, held = Counter(), Counter(), Counter()
    header = {'format': FORMAT, 'at_ms': scope.at, 'database': identity_of(scope.db)}
    output = None
    if destination:
        path = Path(destination)
        if path.is_symlink() or path.exists():
            raise FileExistsError(path)
        output = gzip.open(path, 'xb', compresslevel=1)
        os.chmod(path, 0o600)
        output.write(encode(header))
    try:
        extras = {'bridge': expiry_files.bridge, 'orphans': orphans, 'replaced_backups': expiry_files.old_backups,
                  'replaced_selections': expiry_files.old_selections}
        for name in [*FIELDS, *(extras if files else ())]:
            stream = extras[name](scope, held=held) if name in extras else candidates(scope, name, held=held)
            for group in pages(stream, lambda row: row[1]):
                checkpoint()
                counts[name] += len(group)
                length[name] += sum(n for _, n in group)
                if output:
                    output.write(encode([name, group]))
        if output:
            output.write(encode({'end': dict(counts)}))
    finally:
        if output:
            output.close()
    return {**header, 'counts': dict(counts), 'logical_bytes': dict(length),
            'unclassified_series': sorted(scope.unknown_series), 'held': dict(held),
            'recovery_versions': len(scope.versions), 'recovery_objects': len(scope.blobs),
            'manifest_sha256': fingerprint_file(path) if output else None}


def identity_of(db):
    return fingerprint(encode([db.settings['mysql']['database'], str(db.blobs.root.resolve())]))


def _matching(db, table, keys):
    """Re-read mutable fields inside the writer; a later use always wins."""
    fields = FIELDS[table]
    if table in OLD_STORE:
        index = fields[:OLD_STORE[table][0]]
    elif table in reader_retention.DETAILS:
        index = fields[:reader_retention.PRIMARY.get(table, 1)]
    elif table == 'collector_attachments':
        index = fields[:3]
    elif table == 'entity_versions':
        index = fields[:2]
    else:
        index = fields[:1]
    clauses = ','.join([placeholders(len(index))] * len(keys))
    params = tuple(v for k in keys for v in k[:len(index)])
    extra = {'operations': ',status', 'review_requirements': ',entity_key,cause_key,cause_version,resolved_ms'}
    sql = ('SELECT ' + ','.join(fields) + extra.get(table, '') + ' FROM ' + table
           + ' WHERE (' + ','.join(index) + ') IN (' + clauses + ') FOR UPDATE')
    rows = db.rows(sql, params)
    allowed = {tuple(k[:len(fields)]) for k in keys}
    return [r for r in rows if tuple(r[k] for k in fields) in allowed]


def _remove(db, table, column, values):
    if not values:
        return 0
    return db.execute('DELETE FROM ' + table + ' WHERE ' + column + ' IN ' + placeholders(len(values)), tuple(values))


def _version_groups(db, keys):
    """Bound the writer hold by dependent rows, keeping each revision atomic."""
    if not keys:
        return
    pairs = ','.join(['(%s,%s)'] * len(keys))
    args = tuple(value for key in keys for value in key[:2])
    sizes = Counter()
    for table, columns in (('dependencies', 'source_key,source_version'), ('revision_links', 'entity_key,version')):
        for row in db.rows('SELECT ' + columns + ',COUNT(*) AS n FROM ' + table
                           + ' WHERE (' + columns + ') IN (' + pairs + ') GROUP BY ' + columns, args):
            sizes[tuple(row[c] for c in columns.split(','))] += row['n']
    batch, size = [], 0
    for key in keys:
        units = 1 + sizes[tuple(key[:2])]
        if batch and size + units > BATCH:
            yield batch
            batch, size = [], 0
        batch.append(key)
        size += units
    if batch:
        yield batch


def _drop_versions(db, rows):
    pairs = ','.join(['(%s,%s)'] * len(rows))
    args = tuple(n for row in rows for n in (row['entity_key'], row['version']))
    owners = tuple({r['entity_key'] for r in rows})
    for table, columns in (('dependencies', 'source_key,source_version'), ('revision_links', 'entity_key,version')):
        sql = 'DELETE FROM ' + table + ' WHERE (' + columns + ') IN (' + pairs + ') LIMIT %s'
        while db.execute(sql, (*args, BATCH)) == BATCH:
            pass
    count = db.execute('DELETE FROM entity_versions WHERE (entity_key,version) IN (' + pairs + ')', args)
    db.execute('DELETE p FROM account_parts p LEFT JOIN entity_versions v ON v.digest=p.manifest '
               'WHERE v.digest IS NULL AND p.manifest IN '+placeholders(len(rows)), tuple(r['digest'] for r in rows))
    db.execute('DELETE FROM entities e WHERE entity_key IN ' + placeholders(len(owners))
               + ' AND NOT EXISTS(SELECT 1 FROM entity_versions v WHERE v.entity_key=e.entity_key)', owners)
    return count


def _drop_blobs(db, rows):
    keys = tuple(r['digest'] for r in rows)
    referenced = {r['target_key'] for r in selected(db,
        "SELECT DISTINCT target_key FROM dependencies WHERE target_type='BLOB' AND target_key IN ", keys)}
    for column in ('request_digest', 'result_digest'):
        referenced.update(r['digest'] for r in selected(db,
            'SELECT ' + column + ' AS digest FROM operations WHERE ' + column + ' IN ', keys))
    keys = tuple(k for k in keys if k not in referenced)
    if not keys:
        return 0
    return _retire_unshared(db, keys)


def _retire_unshared(db, keys):
    # A retained catalog row or an owner outside the original manifest can
    # still reference these bytes. Let indexed FKs detect the exceptional page,
    # then isolate only the protected identities in this same transaction.
    from pymysql.err import IntegrityError
    db.execute('SAVEPOINT expiring_content')
    try:
        db.execute('INSERT IGNORE INTO pending_unlinks(digest,byte_length,retired_ms) '
                   'SELECT digest,byte_length,%s FROM blobs WHERE digest IN ' + placeholders(len(keys)), (millis(), *keys))
        _remove(db, 'account_parts', 'manifest', keys)
        removed = _remove(db, 'blobs', 'digest', keys)
    except IntegrityError as error:
        if not error.args or error.args[0] != 1451:
            raise
        db.execute('ROLLBACK TO SAVEPOINT expiring_content')
        db.execute('RELEASE SAVEPOINT expiring_content')
        if len(keys) == 1:
            return 0
        middle = len(keys) // 2
        return _retire_unshared(db, keys[:middle]) + _retire_unshared(db, keys[middle:])
    db.execute('RELEASE SAVEPOINT expiring_content')
    return removed


def _drop(db, table, rows):
    if not rows:
        return 0
    keys = [r[FIELDS[table][0]] for r in rows]
    if table == 'entity_versions':
        return _drop_versions(db, rows)
    if table == 'node_metadata':
        _remove(db, 'metadata_blobs', 'name', keys)
    if table == 'operations':
        if any(r['status'] != 'COMMITTED' for r in rows):
            raise Conflict('cannot retire an unsettled operation')
        db.execute("INSERT IGNORE INTO operation_fences(identity_digest) SELECT SHA2(operation_id,256) "
                   "FROM operations WHERE operation_id IN " + placeholders(len(keys)), tuple(keys))
    if table in reader_retention.DETAILS or table in OLD_STORE or table == 'collector_attachments':
        width = (OLD_STORE[table][0] if table in OLD_STORE else 3 if table == 'collector_attachments'
                 else reader_retention.PRIMARY.get(table, 1))
        fields = FIELDS[table][:width]
        params = tuple(row[k] for row in rows for k in fields)
        return db.execute('DELETE FROM ' + table + ' WHERE (' + ','.join(fields) + ') IN ('
                          + ','.join([placeholders(width)] * len(rows)) + ')', params)
    if table == 'documents':
        # Persist a retryable intent. Re-read the actual file and registration
        # together in another transaction before unlinking.
        db.execute('REPLACE INTO document_recycling(document_key,digest,retired_ms) '
                   'SELECT document_key,digest,%s FROM documents WHERE document_key IN ' + placeholders(len(keys)),
                   (millis(), *keys))
        return 0
    if table == 'blobs':
        return _drop_blobs(db, rows)
    return _remove(db, table, FIELDS[table][0], keys)


def trim_restored(db, scope):
    """Only called on a new, isolated, not-yet-admitted restoration."""
    for table in FIELDS:
        # The recovery set has already discarded all original history. Never
        # touch the host's files or auxiliary namespaces while importing it.
        # The source and destination are one uncommitted restore transaction.
        # Drain the streaming cursor to an anonymous file before issuing SQL.
        with tempfile.TemporaryFile() as scratch:
            for item in candidates(scope, table):
                scratch.write(encode(item))
            scratch.seek(0)
            for group in pages((json.loads(line) for line in scratch), lambda item: item[1]):
                page = [k for k, _ in group]
                if table == 'documents':
                    _remove(db, 'documents', 'document_key', [k[0] for k in page])
                else:
                    _drop(db, table, _matching(db, table, page))
    while pending := db.rows('SELECT digest FROM pending_unlinks LIMIT %s', (BATCH,)):
        for r in pending:
            _unlink(db.blobs.path(r['digest']), r['digest'])
        _remove(db, 'pending_unlinks', 'digest', [r['digest'] for r in pending])


def _eligible(scope, table, key):
    unit = key[0]
    if table in OLD_STORE:
        return scope.direct and (table.startswith('mo_') or unit in scope.replaced)
    if table in scope.retired_reader:
        return tuple(key) in scope.retired_reader[table]
    if table == 'entity_versions':
        return tuple(key[:2]) not in scope.versions
    if table == 'collector_attachments':
        return tuple(key[:3]) in scope.receipts
    if table == 'projection_sources':
        return unit not in scope.documents and key[1] not in scope.attachments
    if table in ('blobs', 'orphans'):
        return unit not in scope.blobs
    if table == 'node_metadata':
        return unit not in scope.metadata
    if table == 'documents':
        return unit not in scope.documents
    if table == 'observations':
        return unit not in scope.observations
    if table == 'series_retrievals':
        return unit not in scope.retrievals
    if table == 'series_originals':
        return unit not in scope.originals
    if table == 'collector_blobs':
        return unit not in scope.attachments
    return table in ('operations', 'review_requirements')


def _unlink(path, digest):
    if path.is_symlink() or path.parent.is_symlink():
        raise Conflict('content cannot be unlinked through a symlink')
    if not path.exists():
        return 0
    if not path.is_file() or fingerprint_file(path) != digest:
        raise Conflict('file identity changed before physical deletion')
    path.unlink()
    return 1


def _documents(db, keys, checksums, counts):
    from .catalog import safe_path
    roots, removed = {}, []
    for r in selected(db, 'SELECT d.* FROM documents d JOIN document_recycling x ON d.document_key=x.document_key '
                      'AND d.digest <=> x.digest WHERE d.document_key IN ', keys):
        try:
            name = r['namespace']
            if name not in roots:
                authority = db.metadata('namespace:' + name)
                if not authority or not Path(authority['root']).is_dir():
                    raise Conflict('catalog root unavailable, cannot verify physical absence')
                roots[name] = authority['root']
            path = safe_path(roots[name], r['path'])
            if r['kind'] == 'FILE':
                # A link count or timestamp change is not a content change.
                # Every file must still match the approved bytes at unlink.
                _unlink(path, checksums.get(r['document_key'], r['digest']))
            elif r['kind'] == 'SQLITE':
                if r['document_key'] not in checksums or any(path.parent.glob(path.name + '-*')):
                    raise Conflict('missing SQLite identity, or journal recovered')
                _unlink(path, checksums[r['document_key']])
            elif r['kind'] == 'LINK':
                if path.is_symlink() and os.readlink(path) == r['link_target']:
                    path.unlink()
                elif path.exists() or path.is_symlink():
                    raise Conflict('link target changed before expiration')
            else:
                raise Conflict('unsupported catalog file kind')
            if path.exists() or path.is_symlink():
                raise Conflict('file still present after unlink')
            expiry_files.prune_empty(path, Path(roots[name]).resolve())
        except (Conflict, ValueError):
            counts['held:documents'] += 1
            continue
        removed.append(r['document_key'])
    _remove(db, 'document_recycling', 'document_key', keys)
    return _remove(db, 'documents', 'document_key', removed)


def _unlinks(db, keys, counts):
    removed = 0
    for r in selected(db, 'SELECT p.digest FROM pending_unlinks p LEFT JOIN blobs b ON b.digest=p.digest '
                      'WHERE b.digest IS NULL AND p.digest IN ', keys):
        try:
            removed += _unlink(db.blobs.path(r['digest']), r['digest'])
        except Conflict:
            # The registered object is gone. Never unlink unknown bytes in its place.
            counts['held:unrecognized_files'] += 1
    _remove(db, 'pending_unlinks', 'digest', keys)
    return removed


def _orphans(db, keys, counts):
    registered = {r['digest'] for r in selected(db, 'SELECT digest FROM blobs WHERE digest IN ', [k[0] for k in keys])}
    count = 0
    for digest, modified in keys:
        path = db.blobs.path(digest)
        if digest not in registered and path.exists() and path.stat().st_mtime_ns == modified:
            try:
                count += _unlink(path, digest)
            except Conflict:
                counts['held:orphans'] += 1
    return count


@contextmanager
def _batch(db, scope):
    checkpoint()
    with db.writer(), db.transaction():
        now = db.one('SELECT revision FROM content_epoch WHERE singleton=1 FOR UPDATE')
        if not now or now['revision'] != scope.revision:
            raise Conflict('new business input; re-evaluate the original selection')
        if db.settings.get('release_root'):
            directory = Path(db.settings['release_root']).parent / 'runs'
            if directory.stat().st_mtime_ns != scope.run_generation:
                raise Conflict('new execution pin; re-evaluate the original selection')
        yield


def _progress(db, selection, page, counts):
    db.execute('INSERT INTO expiry_progress(singleton,selection,completed_pages,counts_json) '
               'VALUES(1,%s,%s,%s) ON DUPLICATE KEY UPDATE completed_pages=%s,counts_json=%s',
               (selection, page, json.dumps(counts), page, json.dumps(counts)))


def _apply(db, scope, stream, recovery, selection):
    if scope.runs or not scope.supported:
        raise Conflict('collection needs an idle migrated writer')
    cursor = db.one('SELECT * FROM expiry_progress WHERE singleton=1')
    if cursor and cursor['selection'] != selection:
        raise Conflict('complete the interrupted selection before admitting a different manifest')
    done = cursor['completed_pages'] if cursor else 0
    counts = Counter(json.loads(cursor['counts_json'])) if cursor else Counter()
    expected = Counter()
    for number, line in enumerate(stream, 1):
        item = json.loads(line)
        if isinstance(item, dict):
            if done >= number or item != {'end': dict(expected)} or stream.read(1):
                raise Conflict('incomplete expiration selection')
            return dict(counts)
        table, page = item
        expected[table] += len(page)
        if number <= done:
            continue
        if (not page or len(page) > BATCH or len(page) > 1 and sum(size for _, size in page) > 32 * 1024 * 1024):
            raise Conflict('unexpected expiration batch size')
        if table in ('bridge', 'replaced_backups', 'replaced_selections'):
            keys = [k for k, _ in page]
            with _batch(db, scope):
                if table == 'bridge':
                    counts[table] += expiry_files.remove_bridge(scope, keys, counts)
                elif table == 'replaced_selections':
                    counts[table] += expiry_files.retire_selections(db, keys, selection, counts)
                else:
                    counts[table] += expiry_files.retire_backups(db, keys, recovery, counts)
                _progress(db, selection, number, counts)
            continue
        keys = [k for k, _ in page if _eligible(scope, table, k)]
        if table == 'entity_versions' and keys:
            # A page of just 256 old reviews may own hundreds of thousands
            # of links. Yield to new writers and pins between small groups.
            groups = list(_version_groups(db, keys))
            for index, group in enumerate(groups, 1):
                with _batch(db, scope):
                    counts[table] += _drop(db, table, _matching(db, table, group))
                    _progress(db, selection, number if index == len(groups) else number - 1, counts)
            continue
        files = table in ('documents', 'blobs')
        with _batch(db, scope):
            if table == 'orphans':
                counts[table] += _orphans(db, keys, counts) if keys else 0
            elif keys:
                rows = _matching(db, table, keys)
                if table == 'review_requirements':
                    rows = [r for r in rows if r['resolved_ms'] is not None or
                            (r['entity_key'], r['cause_key'], r['cause_version']) not in scope.review_causes]
                removed = _drop(db, table, rows)
                counts[table] += removed
                if table == 'blobs' and len(rows) > removed:
                    counts['held:referenced'] += len(rows) - removed
            # A file retirement will be repeated after a crash. Its SQL intent
            # is already durable. Only mark the page complete after unlink.
            _progress(db, selection, number - int(files), counts)
        if files:
            with _batch(db, scope):
                ids = [k[0] for k in keys]
                retained = [k[0] for k, _ in page if k[0] not in ids]
                if table == 'documents':
                    _remove(db, 'document_recycling', 'document_key', retained)
                    counts[table] += _documents(db, ids, {k[0]: k[3] for k in keys if len(k) == 4}, counts)
                else:
                    _remove(db, 'pending_unlinks', 'digest', retained)
                    counts['unlinked'] += _unlinks(db, ids, counts)
                _progress(db, selection, number, counts)
    raise Conflict('expiration selection has no terminal record')


def apply(db, path, *, approved_digest, recovery, recovery_digest=None, on_verified=None):
    """Local administration only. Always intersect the approved set with fresh uses."""
    path = Path(path)
    if (not HASH.fullmatch(approved_digest or '') or path.is_symlink()
            or not path.is_file() or fingerprint_file(path) != approved_digest):
        raise Conflict('exact approved expiration manifest required')
    with backup.content_lock(db):
        recovered = backup.verify(recovery)
        if recovery_digest is not None and recovered['database_sha256'] != recovery_digest:
            raise Conflict('verified recovery was replaced before collection')
        with gzip.open(path, 'rb') as stream:
            header = json.loads(next(stream))
            if (header.get('database') != identity_of(db) or header.get('format') != FORMAT
                    or recovered.get('database') != header['database']
                    or header['at_ms'] > recovered['created_ms']):
                raise Conflict('need verified recovery data for the original selection')
            # The daily worker records the verified generation here. Keep the
            # same content lock through its fresh scope and all collection.
            if on_verified is not None:
                on_verified(recovered['database_sha256'], recovered['created_ms'])
            with backup.snapshot(db) as scope:
                if scope.db.one("SELECT 1 FROM operations WHERE status<>'COMMITTED' LIMIT 1"):
                    raise Conflict('an unresolved operation prevents expiration')
            result = _apply(db, scope, stream, recovery, approved_digest)
        with db.writer(), db.transaction():
            backup.check(db)
            pending = sum(db.one('SELECT COUNT(*) AS n FROM ' + table)['n']
                          for table in ('pending_unlinks', 'document_recycling'))
            if pending:
                raise Conflict('physical cleanup requires resumption')
            db.execute('DELETE FROM expiry_progress WHERE singleton=1 AND selection=%s', (approved_digest,))
        held = {k[5:]: result.pop(k) for k in tuple(result) if k.startswith('held:')}
        return {'approved': approved_digest, 'removed': result, 'held': held,
                'verification': 'REFERENCES_AND_FILES_CHECKED'}
