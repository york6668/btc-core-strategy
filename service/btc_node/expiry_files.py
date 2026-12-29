"""Retire the verified files of completed imports and replaced recovery sets."""
from __future__ import annotations

import gzip
import json
from pathlib import Path
import re
import tempfile
import errno
import zlib

from .catalog import safe_path
from .codec import Conflict, fingerprint_file, sync_directory
from .retention import HASH


def _root(db, namespace):
    root = (db.settings.get('auxiliary_namespaces') or {}).get(namespace)
    if namespace not in ('facts', 'native_inputs', 'native_proofs') or not root:
        raise Conflict('unconfigured private input bridge')
    return Path(root).resolve(strict=True)


def _resolved(db, namespace, relative):
    root = _root(db, namespace)
    path = safe_path(root, relative)
    if path.is_symlink() or path.parent.resolve() != path.parent or path == root:
        raise Conflict('unexpected link in private input bridge')
    return path


def removable(scope, namespace, relative, digest, *, selected=False):
    if (scope.runs or (namespace, relative) in scope.catalog_paths or digest in scope.refs
            or Path(relative).name in scope.paths):
        return False
    pieces = Path(relative).parts
    if namespace in ('native_inputs', 'native_proofs'):
        return True
    if namespace != 'facts' or len(pieces) < 2:
        return False
    if HASH.fullmatch(pieces[0]) and len(pieces) == 2:
        if not scope.current_facts or pieces[0] in scope.current_facts:
            return False
        root = _root(scope.db, namespace)
        return all((root / k).resolve() != root / pieces[0] for k in ('current', 'policy-current'))
    if pieces[0] == 'accounts' and len(pieces) == 2:
        owner = pieces[1].removesuffix('.json')
    elif pieces[0] == 'binance-web' and len(pieces) == 2 and pieces[1] == digest + '.json':
        owner = digest
    elif pieces[0] == 'binance-portfolio' and len(pieces) == 3 and pieces[1:] == (digest[:2], digest[2:]):
        owner = digest
    elif pieces[0] == 'binance-portfolio' and len(pieces) == 2 and pieces[1].startswith('read-'):
        owner = pieces[1][5:].removesuffix('.json')
        if json.loads(_resolved(scope.db, namespace, relative).read_bytes()) != {'status': 'IMPORTED'}:
            return False
    else:
        return False
    return (HASH.fullmatch(owner) and owner not in scope.live_accounts and owner not in scope.refs
            and (selected or owner in scope.committed_accounts))


def bridge(scope, *, held):
    """Only completed content-addressed captures. Never consume a lock, preview or pending receipt."""
    for name in ('native_inputs', 'native_proofs', 'facts'):
        if not (scope.db.settings.get('auxiliary_namespaces') or {}).get(name):
            continue
        root = _root(scope.db, name)
        for path in root.rglob('*'):
            if path.is_symlink() or not path.is_file() or path.name.startswith('.'):
                continue
            relative = str(path.relative_to(root))
            if (name, relative) in scope.catalog_paths:
                continue
            try:
                stat = path.stat()
                if stat.st_mtime_ns // 1000000 >= scope.at:
                    continue
                digest = fingerprint_file(path)
                if removable(scope, name, relative, digest):
                    yield [name, relative, digest, stat.st_mtime_ns], stat.st_size
            except (Conflict, ValueError, FileNotFoundError):
                held['bridge'] += 1


def prune_empty(path, root):
    directory = path.parent
    while directory != root and root in directory.parents:
        try:
            directory.rmdir()
        except OSError:
            break
        directory = directory.parent


def remove_bridge(scope, keys, counts):
    from .collection import _unlink
    removed = 0
    for name, relative, digest, modified in keys:
        try:
            path = _resolved(scope.db, name, relative)
            if (path.is_file() and path.stat().st_mtime_ns == modified
                    and removable(scope, name, relative, digest, selected=True)):
                removed += _unlink(path, digest)
                prune_empty(path, _root(scope.db, name))
        except (Conflict, ValueError, FileNotFoundError):
            counts['held:bridge'] += 1
    return removed


GENERATION = r'[0-9]{4}-[0-9]{2}-[0-9]{2}(?:-[a-f0-9]{32})?'
BACKUP = re.compile(r'(?:live-)?' + GENERATION)
SELECTION = re.compile('expiry-' + GENERATION + r'[.]jsonl[.]gz')


def old_selections(scope, *, held):
    """Retire only replaced, database-bound previews. A cursor owns its input until verified."""
    from .collection import identity_of
    root = scope.db.settings.get('backup_directory')
    if not root or not Path(root).is_dir():
        return
    cursor = scope.db.one('SELECT selection FROM expiry_progress WHERE singleton=1') or {}
    for path in Path(root).iterdir():
        if not SELECTION.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        try:
            stat = path.stat()
            if stat.st_mtime_ns // 1000000 >= scope.at:
                continue
            with gzip.open(path, 'rb') as stream:
                header = json.loads(stream.readline(4096))
            if (header.get('database') != identity_of(scope.db) or header.get('at_ms', scope.at) >= scope.at
                    or not str(header.get('format', '')).startswith('BTC_EXPIRY_')):
                continue
            digest = fingerprint_file(path)
            if digest != cursor.get('selection'):
                yield [path.name, digest, stat.st_mtime_ns], stat.st_size
        except (gzip.BadGzipFile, EOFError, zlib.error, ValueError, TypeError, AttributeError, FileNotFoundError):
            held['replaced_selections'] += 1


def retire_selections(db, keys, current, counts):
    from .collection import _unlink
    root = Path(db.settings['backup_directory']).resolve(strict=True)
    count = 0
    for name, digest, mtime in keys:
        if not SELECTION.fullmatch(name) or digest == current:
            raise Conflict('cannot remove an unrelated or current selection')
        try:
            path = root / name
            if path.is_file() and not path.is_symlink() and path.stat().st_mtime_ns == mtime:
                count += _unlink(path, digest)
        except (Conflict, FileNotFoundError):
            counts['held:replaced_selections'] += 1
    return count


def _set(db, name):
    if not BACKUP.fullmatch(name):
        raise Conflict('unrecognized recovery name')
    path = Path(db.settings['backup_directory']).resolve(strict=True) / name
    if path.is_symlink() or (path / 'objects').is_symlink() or (path / 'manifest.json').is_symlink():
        raise Conflict('recovery links are not collection targets')
    return path


def old_backups(scope, *, held):
    """Project identities from the checksummed index, never execute old backup SQL."""
    from .backup import FORMAT
    from .collection import identity_of
    location = scope.db.settings.get('backup_directory')
    if not location or not Path(location).is_dir():
        return
    for entry in sorted(Path(location).iterdir()):
        if not BACKUP.fullmatch(entry.name):
            continue
        # Do not emit a partial collection for an unverified recovery set.
        # The retired V1 sets have no database owner and require an exact
        # separately authorized manifest, never a new daily selection.
        try:
            with tempfile.TemporaryFile() as scratch:
                root = _set(scope.db, entry.name)
                manifest = root / 'manifest.json'
                info = json.loads(manifest.read_bytes())
                if (info.get('format') != FORMAT or info.get('database') != identity_of(scope.db)
                        or info.get('completed_ms', scope.at) >= scope.at):
                    raise Conflict('unverified backup owner or outside selection time')
                database = root / 'database.jsonl.gz'
                if database.is_symlink() or fingerprint_file(database) != info['database_sha256']:
                    raise Conflict('old recovery index must be verified before removal')
                count = 0
                anchor = fingerprint_file(manifest)
                with gzip.open(database, 'rb') as stream:
                    if json.loads(next(stream)).get('format') != info['format']:
                        raise Conflict('recovery index format mismatch')
                    for line in stream:
                        item = json.loads(line)
                        if item.get('table') != 'blobs':
                            if count:
                                break
                            continue
                        if 'row' not in item:
                            continue
                        r = item['row']
                        if not HASH.fullmatch(r['digest']):
                            raise Conflict('invalid old recovery identity')
                        count += 1
                        if type(r.get('byte_length')) is not int or r['byte_length'] < 0:
                            raise Conflict('unverified backup byte count')
                        scratch.write(json.dumps([r['digest'], r['byte_length']]).encode() + b'\n')
                if count != info['tables']['blobs']:
                    raise Conflict('old recovery object count changed')
                database_bytes = database.stat().st_size
                manifest_bytes = manifest.stat().st_size
                scratch.seek(0)
                for line in scratch:
                    digest, size = json.loads(line)
                    yield [root.name, anchor, digest], size
                yield [root.name, anchor, 'database.jsonl.gz'], database_bytes
                yield [root.name, anchor, 'manifest.json'], manifest_bytes
        except (Conflict, ValueError, TypeError, AttributeError, KeyError, StopIteration, EOFError,
                gzip.BadGzipFile, zlib.error, FileNotFoundError):
            held['replaced_backups'] += 1


def retire_backups(db, keys, recovery, counts):
    """Only remove exact archived names. A verified newer recovery must already exist."""
    from .collection import _unlink
    removed, current = 0, None
    for name, anchor, part in keys:
        if current != (name, anchor) and BACKUP.fullmatch(name) and (
                Path(db.settings['backup_directory']).resolve() / name == Path(recovery).resolve()):
            raise Conflict('cannot collect the current recovery')
        try:
            if current != (name, anchor):
                root = _set(db, name)
                if not root.exists():
                    continue
                manifest = root / 'manifest.json'
                if not manifest.exists() and not any(root.iterdir()):
                    root.rmdir()
                    continue
                if fingerprint_file(manifest) != anchor:
                    raise Conflict('the selected backup changed')
                info = json.loads(manifest.read_bytes())
                current = name, anchor
            if part == 'database.jsonl.gz':
                folder = root / 'objects'
                if folder.exists():
                    for shard in folder.iterdir():
                        if shard.is_symlink() or not re.fullmatch('[0-9a-f]{2}', shard.name):
                            raise Conflict('unexpected item within replaced recovery')
                        shard.rmdir()
                    folder.rmdir()
                removed += _unlink(root / part, info['database_sha256'])
            elif part == 'manifest.json':
                if set(root.iterdir()) != {manifest}:
                    raise Conflict('replaced recovery still has contents')
                removed += _unlink(manifest, anchor)
                root.rmdir()
                sync_directory(root.parent)
                current = None
            else:
                if not HASH.fullmatch(part):
                    raise Conflict('invalid archived object identity')
                removed += _unlink(root / 'objects' / part[:2] / part[2:], part)
        except (Conflict, KeyError, ValueError, TypeError, FileNotFoundError):
            counts['held:replaced_backups'] += 1
        except OSError as exc:
            if exc.errno != errno.ENOTEMPTY:
                raise
            counts['held:replaced_backups'] += 1
    return removed
