"""Retention is independent of analytical validity and freshness."""
from __future__ import annotations

from contextvars import ContextVar
from time import monotonic
from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3
import uuid
from stat import S_ISLNK
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from .codec import Conflict, millis, sync_directory


MAX_INODE_KEYS = 65536


# Check only inside the existing maintenance loop. The trading service, reads
# and manual recovery must not inherit a low-priority maintenance hold.
_budget = ContextVar('maintenance_memory', default=None)


class MemoryDeferred(Exception):
    pass


def _metrics(path):
    try:
        return {key.rstrip(':'): int(value) for key, value, *_ in
                (line.split() for line in path.read_text().splitlines()) if value.isdecimal()}
    except (OSError, ValueError):
        return {}


def memory_sample(proc=Path('/proc'), group=Path('/sys/fs/cgroup')):
    """Keep global availability distinct from page cache charged to the worker."""
    sample = {'at_ms': millis()}
    host = _metrics(proc / 'meminfo')
    for key, name in (('MemAvailable', 'available'), ('SwapFree', 'swap_free')):
        if key in host:
            sample[name] = 1024 * host[key]
    try:
        line = next(row for row in (proc / 'pressure/memory').read_text().splitlines() if row.startswith('full '))
        sample['full_pct_10s'] = float(dict(pair.split('=') for pair in line.split()[1:])['avg10'])
    except (OSError, StopIteration, ValueError, KeyError):
        pass
    stats = _metrics(group / 'memory.stat')
    try:
        cap = int((group / 'memory.max').read_text().strip())
        working = stats['anon'] + stats['kernel']
        sample.update(limit=cap, non_file_bytes=working)
    except (OSError, ValueError, KeyError):
        pass
    return sample


def memory_hold(sample):
    from .retention import BYTES
    # Leave room for the current and next batch even when file cache is
    # reclaimable. A full cgroup counter alone is not a global OOM signal.
    remaining = sample.get('limit', 0) - sample.get('non_file_bytes', 0)
    if 'limit' in sample and remaining < 2 * BYTES:
        return 'WORKER_HEADROOM'
    available = sample.get('available')
    if available is None:
        return None
    # Reserve one worker allowance for other VM consumers and new work. During
    # system-wide stalls reserve the same margin for the interactive writer.
    allowance = max(4 * BYTES, sample.get('limit', 0))
    if available < allowance:
        return 'VM_HEADROOM'
    if sample.get('full_pct_10s', 0) > 0 and available < allowance * 2:
        return 'VM_PRESSURE'


def checkpoint(*, force=False):
    """Sample at most once a second between units, never during a delete."""
    watch = _budget.get()
    if watch is None:
        return
    now = monotonic()
    if not force and now < watch.get('next', 0):
        return
    watch['next'] = now + 1
    sample = memory_sample()
    if 'available' in sample:
        watch['minimum_available'] = min(watch.get('minimum_available', sample['available']), sample['available'])
    if 'non_file_bytes' in sample:
        watch['peak_non_file_bytes'] = max(watch.get('peak_non_file_bytes', 0), sample['non_file_bytes'])
    watch['samples'] = watch.get('samples', 0) + 1
    if reason := memory_hold(sample):
        raise MemoryDeferred(reason, sample)


def status(db):
    content = db.one('SELECT COUNT(*) AS objects,COALESCE(SUM(byte_length),0) AS bytes FROM blobs')
    views = db.one('SELECT COUNT(*) AS paths,COALESCE(SUM(byte_length),0) AS bytes FROM documents')
    observation = db.one('SELECT COUNT(*) AS rows_count FROM observations')
    daily = db.metadata('capacity.daily') or []
    return {'memory': memory_sample(), 'unique_content': {k: int(v) for k, v in content.items()},
            'logical_documents': {k: int(v) for k, v in views.items()},
            'observations': observation['rows_count'],
            'maintenance': db.metadata('maintenance'), 'daily': daily,
            'latest_attempt': db.metadata('maintenance.attempt'),
            'completed_day': (db.metadata('maintenance.daily') or {}).get('day'),
            'pending_unlinks': db.one('SELECT COUNT(*) AS n FROM pending_unlinks')['n'],
            'live_filesystem_headroom': {'at_ms': millis(), 'volumes': filesystem_headroom(
                [db.blobs.root, *db.settings.get('capacity_paths', [])])},
            'last_physical_measurement': next((r for r in reversed(daily)
                                               if 'allocated_file_bytes' in r), None),
            'host_capacity': db.metadata('capacity.host'), 'host_daily': db.metadata('capacity.host.daily')}


def filesystem_headroom(paths):
    """Read live capacity pressure per filesystem without enumerating its files.

    This includes writes by processes outside the catalog. It is a filesystem
    health signal, not an attribution of shared-volume usage to this node.
    """
    volumes = {}
    for raw in paths:
        path = Path(raw).resolve(strict=True)
        device = str(path.stat().st_dev)
        if device not in volumes:
            blocks = os.statvfs(path)
            volumes[device] = {'device': device, 'roots': [],
                'total_bytes': blocks.f_blocks * blocks.f_frsize,
                'available_bytes': blocks.f_bavail * blocks.f_frsize,
                'free_bytes': blocks.f_bfree * blocks.f_frsize}
        volumes[device]['roots'].append(str(path))
    return sorted(volumes.values(), key=lambda item: item['device'])


def allocated(paths):
    seen, total = set(), 0
    spill, connection, cursor = None, None, None
    roots = []
    for path in paths:
        root = Path(path).resolve()
        if not root.exists():
            raise FileNotFoundError(root)
        if any(root == parent or parent in root.parents for parent in roots):
            continue
        roots = [parent for parent in roots if root not in parent.parents]
        roots.append(root)
    def unreadable(error):
        raise error  # An incomplete traversal is not a zero-size directory.
    try:
        for root in roots:
            for directory, _, files in os.walk(root, followlinks=False, onerror=unreadable):
                checkpoint()
                for name in files:
                    try:
                        metadata = (Path(directory) / name).lstat()
                    except FileNotFoundError:
                        continue
                    if S_ISLNK(metadata.st_mode):
                        continue
                    key = (metadata.st_dev, metadata.st_ino)
                    if connection is None:
                        if key in seen:
                            continue
                        seen.add(key)
                        total += metadata.st_blocks * 512
                        if len(seen) == MAX_INODE_KEYS:
                            # The disposable disk index keeps exact hard-link
                            # accounting without retaining every inode in RAM.
                            spill = TemporaryDirectory(prefix='btc-capacity-')
                            connection = sqlite3.connect(Path(spill.name) / 'inodes.sqlite3')
                            connection.execute('PRAGMA journal_mode=OFF')
                            connection.execute('PRAGMA synchronous=OFF')
                            connection.execute('PRAGMA cache_size=-4096')
                            connection.execute('CREATE TABLE inodes (identity TEXT PRIMARY KEY) WITHOUT ROWID')
                            cursor = connection.cursor()
                            cursor.executemany('INSERT INTO inodes VALUES (?)',
                                ((str(dev) + ':' + str(ino),) for dev, ino in seen))
                            seen.clear()
                    elif cursor.execute('INSERT OR IGNORE INTO inodes VALUES (?)',
                                        (str(key[0]) + ':' + str(key[1]),)).rowcount:
                        total += metadata.st_blocks * 512
    finally:
        if connection is not None:
            connection.close()
        if spill is not None:
            spill.cleanup()
    return total


def host_capacity_record(sample, history):
    """Only consecutive Japanese days measured against the same roots have a daily delta."""
    parts=sample['file_allocation']
    keys={'objects','backup_only','service','node_extra','native_log'}
    if (set(parts)!=keys or any(type(n) is not int or n<0 for n in
            (*parts.values(),sample['mysql_allocated_bytes'],sample['retained_log_stream_bytes'],
             sample['managed_allocated_bytes'])) or sample['native_log_allocated_bytes']!=parts['native_log']
            or sample['node_extra_allocated_bytes']!=parts['node_extra']
            or sample['managed_allocated_bytes']!=sum(parts.values())+sample['mysql_allocated_bytes']):
        raise ValueError('allocation must separate recovery links and exclude logical log stream bytes')
    scope=sample['scope_digest']
    if not isinstance(scope,str) or len(scope)!=64 or any(c not in '0123456789abcdef' for c in scope):
        raise ValueError('use the scope of this host measurement')
    start,end=(datetime.fromisoformat(sample[key]) for key in ('started_at','measured_at'))
    if (not start.tzinfo or not end.tzinfo or start>end
            or any(t.astimezone(JST).date().isoformat()!=sample['day'] for t in (start,end))):
        raise ValueError('one dated host measurement is required')
    result=dict(sample)
    for k in ('comparison_day','interval_seconds','net_growth_bytes','file_growth','mysql_growth_bytes'):
        result.pop(k,None)
    if history and datetime.fromisoformat(history[-1]['measured_at'])>end:
        raise Conflict('a more recent host capacity sample is already recorded')
    prior=next((item for item in reversed(history) if item['day']!=sample['day']),None)
    if not prior or not prior.get('scope_digest'):
        result['growth_status']='BASELINE'
    elif prior['day']!=(end.astimezone(JST).date()-timedelta(days=1)).isoformat():
        result['growth_status']='DAY_GAP'
    elif prior['scope_digest']!=scope:
        result['growth_status']='SCOPE_CHANGED'
    else:
        result.update(growth_status='COMPARABLE',comparison_day=prior['day'],
            interval_seconds=(end-datetime.fromisoformat(prior['measured_at'])).total_seconds(),
            mysql_growth_bytes=sample['mysql_allocated_bytes']-prior['mysql_allocated_bytes'],
            file_growth={k:v-prior['file_allocation'][k] for k,v in parts.items()},
            net_growth_bytes=sample['managed_allocated_bytes']-prior['managed_allocated_bytes'])
        if result['net_growth_bytes']!=sum(result['file_growth'].values())+result['mysql_growth_bytes']:
            raise Conflict('the previous allocation does not reconcile')
    return result


def record_host_capacity(db, sample):
    with db.writer(),db.transaction():
        history=db.metadata('capacity.host.daily') or []
        record=host_capacity_record(sample,history)
        prior=[r for r in history if r['day']!=record['day']]
        db.metadata('capacity.host',record,write=True)
        # Keep the three-day acceptance window and the preceding comparison day.
        db.metadata('capacity.host.daily',(prior+[record])[-4:],write=True)
        return {'recorded_day':record['day'],'scope_digest':record['scope_digest'],
                'managed_allocated_bytes':record['managed_allocated_bytes'],'growth_status':record['growth_status']}


def record_capacity(db, *, now=None, measured=None):
    """Record daily logical growth and live filesystem pressure without a walk."""
    headroom = filesystem_headroom([db.blobs.root, *db.settings.get('capacity_paths', [])])
    with db.writer(), db.transaction():
        now_ms = millis(now)
        daily = db.metadata('capacity.daily') or []
        day = datetime.fromtimestamp(now_ms / 1000, ZoneInfo('Asia/Tokyo')).date().isoformat()
        total = int(db.one('SELECT COALESCE(SUM(byte_length),0) AS bytes FROM blobs')['bytes'])
        db_bytes = db.one('SELECT COALESCE(SUM(data_length+index_length),0) AS bytes FROM information_schema.tables WHERE table_schema=DATABASE()')['bytes']
        record = {'day': day, 'at_ms': now_ms, 'unique_content_bytes': total,
                  'mysql_table_allocated_bytes': int(db_bytes),
                  'filesystem_headroom_at_ms': millis(), 'filesystem_headroom': headroom}
        same_day = next((r for r in reversed(daily) if r['day'] == day), None)
        if measured is not None:
            record.update(measured)
            record['allocated_file_bytes_status'] = 'MEASURED'
        elif same_day and 'allocated_file_bytes' in same_day:
            for field in ('measurement_started_ms', 'physical_measured_at_ms', 'allocated_file_bytes',
                          'allocated_file_growth_bytes', 'allocated_file_growth_since_day'):
                if field in same_day:
                    record[field] = same_day[field]
            record['allocated_file_bytes_status'] = 'MEASURED_EARLIER_TODAY'
        else:
            record['allocated_file_bytes_status'] = 'NOT_MEASURED'
        history = [r for r in daily if r['day'] != day]
        if history:
            record['net_growth_bytes'] = total - history[-1]['unique_content_bytes']
            previous = {r['device']: r for r in history[-1].get('filesystem_headroom', [])}
            for volume in headroom:
                prior_volume = previous.get(volume['device'])
                if prior_volume:
                    volume['available_change_bytes'] = volume['available_bytes'] - prior_volume['available_bytes']
                    volume['available_change_since_day'] = history[-1]['day']
        if measured is not None:
            prior = next((r for r in reversed(history) if 'allocated_file_bytes' in r), None)
            if prior:
                record['allocated_file_growth_bytes'] = measured['allocated_file_bytes'] - prior['allocated_file_bytes']
                record['allocated_file_growth_since_day'] = prior['day']
        db.metadata('capacity.daily', (history + [record])[-2:], write=True)
    return record


def measure_capacity(db, *, now=None):
    started = millis()
    real_bytes = allocated([db.blobs.root, *db.settings.get('capacity_paths', [])])
    # The interval matters because live analysis can write during an audit.
    # No unreadable path produces a successful zero sample.
    return record_capacity(db, now=now, measured={'measurement_started_ms': started,
        'physical_measured_at_ms': millis(), 'allocated_file_bytes': real_bytes})


def _save(db, attempt, stage, **details):
    attempt.update(stage=stage, updated_ms=millis(), **details)
    with db.writer(), db.transaction():
        db.metadata('maintenance.attempt', attempt, write=True)


DAILY_FORMAT = 'USE_WINDOWS_V1'
JST = ZoneInfo('Asia/Tokyo')


def _due(now):
    return now.replace(hour=0, minute=35, second=0, microsecond=0)


def next_check(result, now=None):
    """Wake for the actual local boundary even after a long catch-up."""
    now = now or datetime.now(JST)
    if result['state'] == 'DISABLED':
        return 3600
    if result['state'] not in ('COMPLETE', 'SCHEDULED'):
        return 120
    due = _due(now)
    if result['state'] == 'COMPLETE' and result['day'] == now.date().isoformat():
        due += timedelta(days=1)
    return max(1, min(3600, int((due - now).total_seconds() + 0.999)))


def _selection(db, root, attempt):
    from . import backup, collection
    from .codec import fingerprint_file
    path = root / ('expiry-' + attempt['generation'] + '.jsonl.gz')
    preview = attempt.get('preview')
    if preview:
        if (path.is_symlink() or not path.is_file() or preview['format'] != collection.FORMAT
                or fingerprint_file(path) != preview['manifest_sha256']):
            raise Conflict('the original maintenance selection is missing or changed')
        return path
    # A crash after rename but before recording the digest cannot have
    # started deletion. Recompute only this generation's unsealed preview.
    stage = path.with_suffix('.partial')
    for candidate in (stage, path):
        if candidate.is_symlink() or (candidate.exists() and not candidate.is_file()):
            raise Conflict('unexpected maintenance selection path')
    stage.unlink(missing_ok=True)
    with backup.content_lock(db), backup.snapshot(db) as scope:
        result = collection.preview(scope, stage)
    os.replace(stage, path)
    sync_directory(root)
    _save(db, attempt, 'EXCLUDED', preview=result)
    return path


def daily(db):
    """Reclaim only our own expired inputs. Never adopt a manual or legacy preview."""
    from . import backup, collection
    from .deep_gate import check_scope
    from .retention import active_runs
    now = datetime.now(JST)
    day = now.date().isoformat()
    if not db.settings.get('maintenance_enabled'):
        return {'day': day, 'state': 'DISABLED'}
    attempt = db.metadata('maintenance.attempt') or {}
    resume = attempt.get('format') == DAILY_FORMAT and attempt.get('state') == 'RUNNING'
    if not resume:
        if (db.metadata('maintenance.daily') or {}).get('day') == day:
            return {'day': day, 'state': 'COMPLETE'}
        if now < _due(now):
            return {'day': day, 'state': 'SCHEDULED'}
    if not check_scope(db, scope='btc/maintenance')['allowed']:
        return {'day': day, 'state': 'FAULT_REVIEW'}
    if next(active_runs(db), None) or db.one("SELECT 1 FROM operations WHERE status<>'COMMITTED' LIMIT 1"):
        return {'day': day, 'state': 'WAITING_FOR_WRITER'}
    if not db.settings.get('backup_directory'):
        raise ValueError('lifecycle requires the configured recovery directory')
    root = Path(db.settings['backup_directory'])
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    progress = db.one('SELECT selection FROM expiry_progress WHERE singleton=1')
    if progress and (not resume or progress['selection'] != attempt.get('preview', {}).get('manifest_sha256')):
        return {'day': day, 'state': 'WAITING_FOR_ORIGINAL_SELECTION'}
    checkpoint(force=True)
    if not resume:
        identifier = uuid.uuid4().hex
        attempt = {'day': day, 'format': DAILY_FORMAT, 'attempt_id': identifier, 'started_ms': millis(),
                   'generation': day + '-' + identifier}
        _save(db, attempt, 'IDENTIFY', state='RUNNING')
    if (attempt['generation'] != attempt['day'] + '-' + uuid.UUID(hex=attempt['attempt_id']).hex
            or datetime.fromisoformat(attempt['day']).date().isoformat() != attempt['day']):
        raise Conflict('invalid recovery generation')
    if 'result' not in attempt:
        path = _selection(db, root, attempt)
        recoverable = root / ('live-' + attempt['generation'])
        expected = attempt.get('recovery')
        if not expected:
            _save(db, attempt, 'RECOVERY')
            if not recoverable.exists():
                expected = backup.create(db, recoverable)['database_sha256']

        def verified(digest, created):
            if created < attempt['preview']['at_ms']:
                raise Conflict('recovery data predates this selection')
            if not attempt.get('recovery'):
                _save(db, attempt, 'VERIFIED_RECOVERY', recovery=digest)
            _save(db, attempt, 'DELETE')

        # Every entry, including an interrupted deletion, verifies the entire
        # recovery inside apply. A recorded digest never replaces this check.
        # The digest seals this worker's original plan. Current live usage
        # and each batch's writer epoch still determine eligibility.
        result = collection.apply(db, path, approved_digest=attempt['preview']['manifest_sha256'],
                                  recovery=recoverable, recovery_digest=expected, on_verified=verified)
        _save(db, attempt, 'VERIFY', result=result)
    checkpoint(force=True)
    result = attempt['result']
    capacity = measure_capacity(db)
    if watch := _budget.get():
        result['memory'] = {k: v for k, v in watch.items() if k != 'next'}
    attempt.update(state='COMPLETE', stage='VERIFIED', finished_ms=millis())
    from .acceptance import observe_maintenance
    with db.writer(), db.transaction():
        observe_maintenance(db, attempt, capacity)
        db.metadata('maintenance', result, write=True)
        db.metadata('maintenance.daily', {'day': attempt['day'], 'result': result}, write=True)
        db.metadata('maintenance.attempt', attempt, write=True)
    return {'day': attempt['day'], 'state': 'COMPLETE', **result}


def loop_daily(db):
    lock = 'btc-maintenance:' + db.settings['mysql']['database']
    if db.one('SELECT GET_LOCK(%s,0) AS ok', (lock,))['ok'] != 1:
        return {'state': 'ANOTHER_MAINTENANCE_ACTIVE'}
    handle = _budget.set({})
    try:
        with db.wait_for_writer():
            try:
                return daily(db)
            except MemoryDeferred as pause:
                reason, sample = pause.args
                return {'state': 'WAITING_FOR_MEMORY', 'reason': reason, 'sample': sample}
    finally:
        _budget.reset(handle)
        # Do not mask a lost connection with a second rollback error. MySQL
        # already releases per-session locks when the connection goes away.
        if db.connection.open:
            db.connection.rollback()
            db.one('SELECT RELEASE_LOCK(%s)', (lock,))


def retryable(error):
    """Transient admission failures do not poison the existing defect gate."""
    from pymysql.err import InterfaceError
    if isinstance(error, InterfaceError) and error.args and error.args[0] == 0:
        return True
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    if error.args and error.args[0] in (1205, 1213, 2003, 2006, 2013):
        return True
    return isinstance(error, Conflict) and str(error).startswith((
        'another node writer', 'another content operation', 'new business input', 'new execution pin',
        'defer expiration', 'wait for the original active', 'collection needs an idle', 'an unresolved operation'))
