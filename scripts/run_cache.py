"""Release completed scratch files separately from active pins and unresolved native receipts."""
from datetime import datetime, timedelta, timezone
import hashlib
from importlib.util import source_from_cache
import json
import os
import re
from pathlib import Path

FIELDS = ('run_id', 'commit', 'resume_context', 'status', 'started_at', 'finished_at',
          'native_contexts', 'receipt_links_status', 'receipt_links', 'unlinked_report_ids',
          'decision_rework')


JST = timezone(timedelta(hours=9))
CURRENT = 'expiry-host-current.json'
FORMAT = 'BTC_RUNTIME_USE_V2'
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


def _changed_paths(left, right, limit=8):
    """Describe differing fields to the author only. Never include either value."""
    fields = []
    absent = object()
    def visit(x, y, path):
        if len(fields) > limit or type(x) is type(y) and x == y:
            return
        if isinstance(x, dict) and isinstance(y, dict):
            for k in sorted(set(x) | set(y)):
                name = k if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]{0,39}', k) else '*'
                visit(x.get(k, absent), y.get(k, absent), (path+'.' if path else '')+name)
                if len(fields) > limit:
                    break
        elif isinstance(x, list) and isinstance(y, list) and len(x) == len(y):
            for i,(u,v) in enumerate(zip(x,y)):
                visit(u, v, f'{path}[{i}]')
                if len(fields) > limit:
                    break
        else:
            fields.append(path[:120] or '*')
    visit(left, right, '')
    return {'changed':fields[:limit], 'truncated':len(fields)>limit}


def decision_rework(root, run, *, matching=None, compare=None):
    """Count distinct failed edits on this run before releasing its private drafts.

    Keep only counts by stage. A lost transport response, another worksheet,
    a re-read of the same operation or an unrelated rejection is not a repeat.
    """
    owner = run['run_id']
    if not re.fullmatch(r'[a-fA-F0-9-]{36}', owner):
        return {}
    folder = _folder(root) / owner
    if folder.is_symlink():
        raise ValueError('unexpected run work link')
    if not folder.is_dir():
        return {}
    threads = {item['thread_id'] for item in run.get('native_contexts', ())}
    failures, checks = {}, {}
    selected_checks = []
    previous_by_check = {}
    wanted = (set(json.loads(matching[2])) if compare and matching and matching[0] == 'preflight'
              and matching[2] else set())
    current = previous = None
    partial = False
    for path in folder.iterdir():
        name = re.fullmatch(r'(rejected|preflight)-([a-f0-9]{64})\.json', path.name)
        if not name:
            continue
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError('not a private draft')
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != name[2]:
                raise ValueError('changed draft')
            saved = json.loads(raw)
            if saved['run'] != owner or saved['commit'] != run['commit'] or saved['thread'] not in threads:
                raise ValueError('different decision owner')
            request = saved['input']
            if name[1] == 'preflight':
                phase = 'preflight'
                label = request['label']
                worksheet = (request.get('stage', 'portfolio'), request['key'])
                messages = request.get('validation') or []
                if not isinstance(messages, list) or not all(isinstance(s, str) and s.strip() for s in messages):
                    raise ValueError('expected whole validation messages')
                # A successful, editable comparison is work, not a rejected
                # submission. Failed comparisons retain every diagnostic.
                if (request.get('preview') is True and request.get('stage') == 'portfolio'
                        and not messages and not request.get('missing_fields')):
                    continue
                cause = json.dumps(sorted(messages), ensure_ascii=False) if messages else None
            else:
                phase = request['method'].removeprefix('trading.')
                if phase not in ('market', 'portfolio_decision', 'hedge_advice'):
                    raise ValueError('unexpected draft type')
                prefix = 'hourly:' + owner + ':' + phase + ':'
                label = request['operation_id'].removeprefix(prefix)
                if prefix + label != request['operation_id']:
                    raise ValueError('different operation')
                worksheet = request['worksheet_key']
                cause = saved.get('rejection')
            if not re.fullmatch('[A-Za-z0-9_-]{1,64}', label) or not worksheet:
                raise ValueError('missing edit identity')
            # A draft without the exact reason contributes to cost only.
            key = (worksheet, cause or ('unclassified', label))
            failures.setdefault(phase, {}).setdefault(key, set()).add((worksheet, label))
            if phase == 'preflight':
                # Validation entries are complete per-rule diagnostics from
                # the adapter on this release. Never compare sentence parts,
                # guidance text in isolation or unrelated server rejections.
                for message in messages:
                    checks.setdefault((worksheet, message), set()).add(label)
                if (compare and matching and matching[:2] == (phase, worksheet) and saved['thread'] == compare[0]
                        and label != compare[1] and isinstance(request.get('body'), dict)):
                    observed = (path.stat().st_mtime_ns, name[2])
                    for message in wanted.intersection(messages):
                        other = previous_by_check.get(message)
                        if not other or other[0] < observed:
                            previous_by_check[message] = (observed, request['body'])
            if compare and matching == (phase, worksheet, cause) and saved['thread'] == compare[0]:
                # The comparison is transient. Do not open another thread's
                # draft for editing or retain raw inputs in a terminal pin.
                body = request.get('body' if phase == 'preflight' else 'params')
                if not isinstance(body, dict):
                    continue
                if name[2] == compare[2] and label == compare[1]:
                    current = body
                    if phase == 'preflight':
                        selected_checks = messages
                elif label != compare[1]:
                    observed = (path.stat().st_mtime_ns, name[2])
                    if previous is None or observed > previous[0]:
                        previous = (observed, body)
        except (OSError, TypeError, ValueError, KeyError, AttributeError):
            partial = True
    if matching:
        phase, worksheet, cause = matching
        count = len(failures.get(phase, {}).get((worksheet, cause), ()))
        if not compare:
            return count
        if current is None:
            return {}
        result = {'same_failure':count} if count >= 2 else {}
        if selected_checks:
            hits = [len(checks[(worksheet, message)]) for message in selected_checks]
            highest = max(hits)
            if highest > count:
                result.update(same_check=highest,
                              validation_rows=[i for i, hit in enumerate(hits, 1) if hit == highest])
                # A single issue may have survived even if every other issue
                # changed. Compare with the last draft exhibiting that issue.
                if not partial:
                    comparisons = {str(i): _changed_paths(previous_by_check[msg][1], current)
                                   for i, msg in enumerate(selected_checks, 1)
                                   if i in result['validation_rows'] and msg in previous_by_check}
                    if comparisons:
                        result['check_edits'] = comparisons
        if count < 2:
            return result
        if previous and not partial:
            result['edit_comparison'] = _changed_paths(previous[1], current)
        return result
    summary = {phase: {'attempts': len(set().union(*edits.values())),
                       'same_failure': max(len(labels) for labels in edits.values())}
               for phase, edits in failures.items()}
    if checks:
        highest = max(len(labels) for labels in checks.values())
        if highest > summary['preflight']['same_failure']:
            summary['preflight']['same_check'] = highest
    if partial:
        summary['incomplete'] = True
    return summary


def _installation_releases(root):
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
    return reserved


def _scan_runs(root, *, excluded_terminals=None):
    """Collect active release pins and terminal candidates in one locked scan."""
    reserved, pins = _installation_releases(root), []
    if reserved is None and excluded_terminals is None:
        return reserved, pins
    for path in sorted((root / 'runs').glob('*.json')):
        if path.is_symlink() or not path.is_file():
            if reserved is not None:
                raise ValueError('unverified run pin')
            continue
        raw = path.read_bytes()
        run = json.loads(raw)
        if reserved is not None and not _closed(run):
            reserved.add(run['commit'])
        elif (excluded_terminals is not None and terminal(run) != run and
              path.name == hashlib.sha256(run['run_id'].encode()).hexdigest() + '.json'):
            entry = [run['run_id'], hashlib.sha256(raw).hexdigest()]
            if tuple(entry) not in excluded_terminals:
                pins.append(entry)
    return reserved, pins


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


def _bytecode(root, reserved):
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


def _selection(root, excluding=(), *, only=None, skipped=None):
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
    files, size = [], 0
    if only is not None and (Path(only).name != only or only in ('', '.', '..')):
        raise ValueError('invalid original work identity')
    runs = [folder / only] if only is not None else sorted(folder.iterdir()) if folder.is_dir() else []
    for run in runs:
        try:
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
        except (OSError, ValueError, KeyError, TypeError):
            if skipped is None:
                raise
            skipped.add(run.name)
    pins, compiled = [], []
    if only is None:
        reserved, pins = _scan_runs(root, excluded_terminals=prior['terminal'])
        for entry, length in _bytecode(root, reserved):
            if tuple(entry) not in prior['bytecode']:
                compiled.append(entry)
                size += length
    return {'root': str(root), 'files': files, 'terminal': pins, 'bytecode': compiled}, {
        'files': len(files), 'bytecode': len(compiled), 'logical_bytes': size, 'compact_terminal': len(pins)}


def release_completed(config, run, locked, write):
    """Release the run after its terminal write and sweep residuals once per JST day.

    The status file is never an input list for deletion. A lost result or
    interrupted sweep is safe to retry from live owners on the next finish.
    """
    day = datetime.now(JST).date().isoformat()
    with locked(config) as base:
        root = base.resolve()
        path = root / 'maintenance' / CURRENT
        if path.parent.is_symlink() or path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError('unexpected host maintenance link')
        last = json.loads(path.read_bytes()) if path.exists() else {}
        full = not (last.get('format') == FORMAT and last.get('root') == str(root)
                    and last.get('swept_day') == day and last.get('state') == 'COMPLETE')
        skipped = set()
        data, counts = _selection(root, only=None if full else run['run_id'], skipped=skipped)
        # Mark a partial pass before releasing the lock. If interrupted, a
        # different run's finish must discover the residual files as well.
        status = {'format': FORMAT, 'root': str(root), 'day': day, 'full_scan': full}
        write(path, {**status, 'state': 'RUNNING'})
    totals = _release(config, root, data, locked, write)
    state = 'DEFERRED' if skipped or totals['skipped_changed'] else 'COMPLETE'
    result = {**counts, **totals, 'unverified_owners': len(skipped), 'state': state, 'full_scan': full}
    with locked(config) as base:
        if base.resolve() != root:
            raise ValueError('runtime changed during cache release')
        write(path, {**status, **result, 'swept_day': day if state == 'COMPLETE' else None})
    return result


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
    # Never reuse the preview's pins after releasing the host lock.
    reserved = _scan_runs(root)[0] if name == 'bytecode' else None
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
    return _release(config, root, data, locked, write)


def _release(config, root, data, locked, write):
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
    return totals
