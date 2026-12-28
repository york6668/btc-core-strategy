"""Release completed scratch files separately from active pins and unresolved native receipts."""
from datetime import datetime, timedelta, timezone
import hashlib
from importlib.util import source_from_cache
import json
import os
import re
from pathlib import Path

FIELDS = ('run_id', 'commit', 'resume_context', 'status', 'started_at', 'finished_at',
          'native_contexts', 'receipt_links_status', 'receipt_links', 'unlinked_report_ids')


JST = timezone(timedelta(hours=9))
CURRENT = 'expiry-host-current.json'
FORMAT = 'BTC_RUNTIME_WORK_V1'
MAX_ITEMS = 256
MAX_BYTES = 32 * 1024 * 1024
CHANGED = object()


def _closed(record):
    return (record.get('status') == 'FINISHED' and not record.get('unlinked_report_ids')
            and ('receipt_links_status' not in record or record['receipt_links_status'] == 'READ'))


def terminal(record):
    if not _closed(record):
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
    if row['run_id'] != key or not _closed(row):
        return None
    return path, row


def _work(directory):
    def fail(exc):
        raise exc
    for folder, subdirs, files in os.walk(directory, followlinks=False, onerror=fail):
        subdirs.sort()
        files.sort()
        root = Path(folder)
        for name in subdirs:
            if (root / name).is_symlink():
                raise ValueError('unexpected linked runtime work directory')
        for name in files:
            path = root / name
            if path.is_symlink() or not path.is_file():
                raise ValueError('unexpected linked or special file in completed work')
            yield path


def _folder(root):
    folder = root / 'run-work'
    if folder.is_symlink() or (root / 'runs').is_symlink():
        raise ValueError('unexpected run store link')
    return folder


def _reserved_releases(root):
    # An installation is code, not disposable data. Only regenerated
    # interpreter files outside its export manifest can be considered.
    releases = root / 'releases'
    if releases.is_symlink() or not releases.is_dir() or not (root / 'current').is_symlink():
        return None
    live = (root / 'current').resolve(strict=True)
    if live.parent != releases:
        raise ValueError('unverified release selection')
    reserved = {live.name}
    for name in ('activation.json', 'pending.json'):
        path = root / name
        if path.exists():
            record = json.loads(path.read_bytes())
            reserved.update((record['commit'], record.get('previous')))
    for path in (root / 'runs').glob('*.json'):
        if path.is_symlink():
            raise ValueError('unverified run pin')
        run = json.loads(path.read_bytes())
        if not _closed(run):
            reserved.add(run['commit'])
    return reserved


def _bytecode_source(path, package, reserved, exports):
    if (reserved is None or package.name in reserved or len(package.name) != 40 or
            any(c not in '0123456789abcdef' for c in package.name) or
            path.parent.name != '__pycache__' or
            not re.fullmatch(r'.+\.cpython-[0-9]+[a-z]*(?:\.opt-[0-9]+)?\.pyc', path.name) or
            path.resolve() != path or package not in path.parents or not path.is_file()
            or path.stat().st_nlink != 1):
        return None
    try:
        source = Path(source_from_cache(str(path)))
    except ValueError:
        return None
    if not source.is_file() or source.is_symlink() or source.suffix != '.py':
        return None
    if package not in exports:
        release, manifest = package / 'RELEASE.json', package / 'export-manifest.json'
        if any(not p.is_file() or p.is_symlink() for p in (release, manifest)):
            return None
        meta, data = json.loads(release.read_bytes()), json.loads(manifest.read_bytes())
        if meta.get('commit') != package.name or data.get('schema') != 'BTC_CORE_EXPORT_V1':
            return None
        exports[package] = set(data['files'])
    names = exports[package]
    if str(source.relative_to(package)) in names and str(path.relative_to(package)) not in names:
        return source


def _bytecode(root):
    reserved = _reserved_releases(root)
    if reserved is None:
        return
    for package in sorted((root / 'releases').iterdir()):
        if package.is_symlink() or not package.is_dir() or package.name in reserved or len(package.name) != 40:
            continue
        exports = {}
        for path in sorted(package.glob('**/__pycache__/*.pyc')):
            source = _bytecode_source(path, package, reserved, exports)
            if source:
                info = path.stat()
                yield [package.name, str(path.relative_to(package)), _digest(path),
                       info.st_mtime_ns, _digest(source)], info.st_size


def _selection(root, excluding=()):
    folder = _folder(root)
    prior = {k: set() for k in ('files', 'terminal', 'bytecode')}
    for path in excluding:
        if path.is_symlink() or not path.is_file() or path.resolve() == root / 'maintenance' / CURRENT:
            raise ValueError('use a fixed selection for this runtime')
        sealed = json.loads(path.read_bytes())
        if sealed.get('root') != str(root):
            raise ValueError('different runtime')
        for k in prior:
            prior[k].update(map(tuple, sealed.get(k, [])))
    files, pins, size = [], [], 0
    for run in sorted(folder.iterdir()) if folder.is_dir() else []:
        if run.is_symlink():
            raise ValueError('unexpected linked runtime work owner')
        if not run.is_dir() or not _owner(root, run.name):
            continue
        for path in _work(run):
            info = path.stat()
            entry = [run.name, str(path.relative_to(run)), _digest(path), info.st_mtime_ns]
            if tuple(entry) not in prior['files']:
                files.append(entry)
                size += info.st_size
    for path in sorted((root / 'runs').glob('*.json')):
        if path.is_symlink() or not path.is_file():
            continue
        raw = path.read_bytes()
        row = json.loads(raw)
        if (terminal(row) != row and
                path.name == hashlib.sha256(row['run_id'].encode()).hexdigest() + '.json'):
            entry = [row['run_id'], hashlib.sha256(raw).hexdigest()]
            if tuple(entry) not in prior['terminal']:
                pins.append(entry)
    compiled = []
    for entry, length in _bytecode(root):
        if tuple(entry) not in prior['bytecode']:
            compiled.append(entry)
            size += length
    return {'root': str(root), 'files': files, 'terminal': pins, 'bytecode': compiled}, {
        'files': len(files), 'bytecode': len(compiled), 'logical_bytes': size, 'compact_terminal': len(pins)}


def refresh(root, run, write):
    """Discover residual work while holding the host lock, without granting approval."""
    root = root.resolve()
    folder = _folder(root)
    path = root / 'maintenance' / CURRENT
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError('unexpected host maintenance link')
    # A finished run can leave new working files. Also rescan once per
    # business day to catch interrupted cleanup or late file creation.
    if path.exists():
        if not path.is_file():
            raise ValueError('invalid host maintenance selection')
        previous = path.stat()
        checked = datetime.fromtimestamp(previous.st_mtime, JST).date()
        last = json.loads(path.read_bytes())
        if not isinstance(last, dict) or last.get('format') != FORMAT or last.get('root') != str(root):
            raise ValueError('unrecognized host maintenance selection')
        if run is not None and checked == datetime.now(JST).date():
            own = folder / run['run_id']
            if own.parent != folder or own.name != run['run_id']:
                raise ValueError('invalid original work identity')
            if not own.exists() and not own.is_symlink():
                return None
    selection, counts = _selection(root)
    write(path, {'format': FORMAT, **selection})
    state = 'AWAITING_CONFIRMATION' if any(selection[k] for k in ('files', 'terminal', 'bytecode')) else 'EMPTY'
    return {**counts, 'state': state, 'manifest_sha256': _digest(path)}


def _file(root, folder, entry):
    key, relative, digest, modified = entry
    run = folder / key
    path = run / relative
    if (not _owner(root, key) or run.parent != folder or run.name != key
            or run.is_symlink() or path.is_symlink() or path.resolve() != path or run not in path.parents):
        return CHANGED
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_mtime_ns != modified:
        return CHANGED
    return path


def _apply_batch(root, items, start, name, write, totals):
    folder = _folder(root)
    reserved = _reserved_releases(root) if name == 'bytecode' else None
    exports = {}
    size = 0
    index = start
    while index < min(len(items), start + MAX_ITEMS):
        entry = items[index]
        if name == 'files':
            path = _file(root, folder, entry)
            digest = entry[2]
        elif name == 'bytecode':
            revision, relative, digest, modified, source_digest = entry
            package = root / 'releases' / revision
            path = package / relative
            if package.parent != root / 'releases' or package.name != revision or package not in path.parents:
                path = CHANGED
            elif not path.exists() and not path.is_symlink():
                path = None
            else:
                source = _bytecode_source(path, package, reserved, exports)
                if (not source or path.stat().st_mtime_ns != modified or _digest(source) != source_digest):
                    path = CHANGED
        else:
            key, digest = entry
            owner = _owner(root, key)
            path = owner[0] if owner else CHANGED
            if owner and terminal(owner[1]) == owner[1]:
                path = None
        if path is None or path is CHANGED:
            totals['skipped_changed'] += int(path is CHANGED)
            index += 1
            continue
        before = path.stat()
        length = before.st_size
        if index > start and size + length > MAX_BYTES:
            break
        index += 1
        size += length
        if (_digest(path) != digest or path.resolve() != path or
                (after := path.lstat()).st_ino != before.st_ino or after.st_dev != before.st_dev or
                after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns):
            totals['skipped_changed'] += 1
        elif name != 'terminal':
            path.unlink()
            totals['removed'] += 1
            stop = folder if name == 'files' else path.parent.parent
            for directory in path.parents:
                if directory == stop:
                    break
                try:
                    directory.rmdir()
                except OSError:
                    break
        else:
            write(path, terminal(owner[1]))
            totals['compacted'] += 1
        if size >= MAX_BYTES:
            break
    return index


def manage(config, manifest, locked, write, *, approved=None, excluding=()):
    # A manual preview is sealed under a new name. A rolling preview
    # never changes its bytes or conveys approval to a later selection.
    with locked(config) as base:
        root = base.resolve()
        folder = _folder(root)
        manifest = Path(manifest)
        if manifest.is_symlink() or any(p in manifest.resolve().parents for p in (folder, root / 'runs')):
            raise ValueError('choose a separate private selection file')
        if approved is None:
            if manifest.resolve() == root / 'maintenance' / CURRENT:
                raise ValueError('choose a new name for a fixed selection')
            data, counts = _selection(root, excluding)
            with manifest.open('x', encoding='utf-8') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(data, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            return {**counts, 'manifest_sha256': _digest(manifest)}
        if excluding:
            raise ValueError('only preview excludes already selected entries')
        raw = manifest.read_bytes()
        if not approved or approved != hashlib.sha256(raw).hexdigest():
            raise ValueError('exact confirmation of this runtime cache selection required')
        data = json.loads(raw)
        if data['root'] != str(root):
            raise ValueError('different runtime')
    # Release the enter/finish lock between batches. Never expand the
    # confirmed set. Missing files and compacted pins make restart safe.
    totals = {'removed': 0, 'compacted': 0, 'skipped_changed': 0}
    for name in ('files', 'terminal', 'bytecode'):
        index = 0
        while index < len(data.get(name, [])):
            with locked(config) as base:
                if base.resolve() != root:
                    raise ValueError('runtime changed during cache release')
                index = _apply_batch(root, data[name], index, name, write, totals)
    # Keep the operational preview current after a completed fixed batch,
    # including when the process previously stopped after its last unlink.
    current = root / 'maintenance' / CURRENT
    if current.is_file() and manifest.resolve() != current:
        with locked(config) as base:
            if base.resolve() != root:
                raise ValueError('runtime changed during cache release')
            refresh(root, None, write)
    return totals
