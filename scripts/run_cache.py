"""Release completed scratch files separately from active pins and unresolved native receipts."""
import hashlib
import json
import os
from pathlib import Path

FIELDS = ('run_id', 'commit', 'resume_context', 'status', 'started_at', 'finished_at',
          'native_contexts', 'receipt_links_status', 'receipt_links', 'unlinked_report_ids')


def terminal(record):
    if (record['status'] != 'FINISHED' or record.get('unlinked_report_ids')
            or record.get('receipt_links_status') == 'UNAVAILABLE'):
        return record
    return {k: record[k] for k in FIELDS if k in record}


def _digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def _owner(root, key):
    path = root / 'runs' / (hashlib.sha256(key.encode()).hexdigest() + '.json')
    if path.is_symlink() or not path.is_file():
        return None
    row = json.loads(path.read_bytes())
    if (row['run_id'] != key or row['status'] != 'FINISHED' or row.get('unlinked_report_ids')
            or row.get('receipt_links_status') == 'UNAVAILABLE'):
        return None
    return path, row


def _work(directory):
    for folder, subdirs, files in os.walk(directory, followlinks=False):
        root = Path(folder)
        for name in subdirs:
            if (root / name).is_symlink():
                raise ValueError('unexpected linked runtime work directory')
        for name in files:
            path = root / name
            if path.is_symlink() or not path.is_file():
                raise ValueError('unexpected linked or special file in completed work')
            yield path


def manage(config, manifest, locked, write, *, approved=None):
    # The caller holds the existing enter/finish lock, never a second store.
    with locked(config) as base:
        root = base.resolve()
        folder = root / 'run-work'
        if folder.is_symlink() or (root / 'runs').is_symlink():
            raise ValueError('unexpected run store link')
        manifest = Path(manifest)
        if manifest.is_symlink() or any(p in manifest.resolve().parents for p in (folder, root / 'runs')):
            raise ValueError('choose a separate private selection file')
        if approved is None:
            files, pins, size = [], [], 0
            for run in sorted(folder.iterdir()) if folder.is_dir() else []:
                if not run.is_dir() or run.is_symlink() or not _owner(root, run.name):
                    continue
                for path in _work(run):
                    info = path.stat()
                    files.append([run.name, str(path.relative_to(run)), _digest(path), info.st_mtime_ns])
                    size += info.st_size
            for path in sorted((root / 'runs').glob('*.json')):
                if path.is_symlink() or not path.is_file():
                    continue
                row = json.loads(path.read_bytes())
                owner = _owner(root, row['run_id'])
                if owner and owner[0] == path and terminal(row) != row:
                    pins.append([row['run_id'], _digest(path)])
            with manifest.open('x', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump({'root': str(root), 'files': files, 'terminal': pins}, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            return {'files': len(files), 'logical_bytes': size, 'compact_terminal': len(pins),
                    'manifest_sha256': _digest(manifest)}
        raw = manifest.read_bytes()
        if not approved or approved != hashlib.sha256(raw).hexdigest():
            raise ValueError('exact confirmation of this runtime cache selection required')
        data = json.loads(raw)
        if data['root'] != str(root):
            raise ValueError('different runtime')
        removed = compacted = skipped = 0
        for key, relative, digest, modified in data['files']:
            run = folder / key
            path = run / relative
            if (not _owner(root, key) or run.parent != folder or run.is_symlink() or path.is_symlink()
                    or path.resolve() != path or run not in path.parents):
                skipped += 1
                continue
            if not path.exists():
                continue
            if path.stat().st_mtime_ns != modified or _digest(path) != digest:
                skipped += 1
                continue
            path.unlink()
            removed += 1
            for directory in path.parents:
                if directory == folder:
                    break
                try:
                    directory.rmdir()
                except OSError:
                    break
        for key, digest in data['terminal']:
            pair = _owner(root, key)
            if not pair:
                skipped += 1
                continue
            path, row = pair
            if terminal(row) == row:
                continue
            if _digest(path) != digest:
                skipped += 1
                continue
            write(path, terminal(row))
            compacted += 1
        return {'removed': removed, 'compacted': compacted, 'skipped_changed': skipped}
