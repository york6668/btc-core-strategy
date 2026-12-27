"""Read the project's installed Binance Account connector in a native tool context."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

# Share the scope definitions and response decoding with the installed service.
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'service'))
from btc_node.trading_accounts import OVERVIEW_GAPS, PREVIEW_CHANGED, READS, WEB_GAPS, native_blocked, pending_reviews, read_scope, review_scopes


def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class NativeTools:
    def __init__(self, binary, project):
        self.project = str(project)
        self.proc = subprocess.Popen([binary, 'app-server', '--listen', 'stdio://'], cwd=project,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     bufsize=0, start_new_session=True)
        self.buffer = b''
        self.sequence = 0

    def send(self, message):
        self.proc.stdin.write((json.dumps(message) + '\n').encode())
        self.proc.stdin.flush()

    def request(self, method, params):
        self.sequence += 1
        self.send({'id': self.sequence, 'method': method, 'params': params})
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if b'\n' not in self.buffer:
                ready, _, _ = select.select([self.proc.stdout], [], [], max(0, deadline - time.monotonic()))
                if not ready:
                    break
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk:
                    raise EOFError('native connector context closed')
                self.buffer += chunk
                continue
            line, self.buffer = self.buffer.split(b'\n', 1)
            message = json.loads(line)
            if 'method' in message and 'id' in message:
                self.send({'id': message['id'], 'error': {'code': -32601, 'message': 'interactive method unavailable'}})
            elif message.get('id') == self.sequence:
                if 'error' in message:
                    raise ValueError('native account connector call failed')
                return message['result']
        raise TimeoutError('native account read timed out')

    def start(self):
        self.request('initialize', {'clientInfo': {'name': 'trading_account_reader', 'version': '1'},
                                    'capabilities': {'experimentalApi': True}})
        self.send({'method': 'initialized', 'params': {}})
        context = self.request('thread/start', {'cwd': self.project, 'ephemeral': True})['thread']
        if context.get('path') is not None:
            raise ValueError('account tool context is not ephemeral')
        self.thread = context['id']

    def read(self, tool, args):
        return self.request('mcpServer/tool/call', {'threadId': self.thread, 'server': 'codex_apps',
                            'tool': 'binance_account.' + tool, 'arguments': args})

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()


READ_ERRORS = (OSError, EOFError, TimeoutError, ValueError, KeyError, TypeError)


def collect(binary, project):
    result = {}
    with contextlib.ExitStack() as stack:
        client = None
        started = now()
        try:
            context = NativeTools(binary, project)
            stack.callback(context.close)
            context.start()
            client = context
        except READ_ERRORS as error:
            failure = type(error).__name__
        for scope, (tool, args) in READS.items():
            item = {'tool': tool, 'arguments': args, 'requested_at': now() if client else started}
            if client:
                try:
                    response = client.read(tool, args)
                    item['receipt_digest'] = hashlib.sha256(json.dumps(response, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                    item.update(status='CURRENT', view=read_scope(scope, response))
                except READ_ERRORS as error:
                    item.update(status='UNAVAILABLE', error=type(error).__name__)
            else:
                item.update(status='UNAVAILABLE', error=failure)
            result[scope] = {**item, 'as_of': now()}
    return result


def restore_preview(run, bridge, response):
    """Only a confirmed transaction rejection can return this final capture to preview."""
    if (response.get('ok') is not False or response.get('error') != 'Conflict'
            or response.get('message') != PREVIEW_CHANGED):
        return
    directory = bridge / 'accounts'
    path = directory / (hashlib.sha256(run['run_id'].encode()).hexdigest() + '.json')
    with (directory / '.capture.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists():
            return
        receipt = json.loads(path.read_bytes())
        if receipt.get('run') != run['run_id'] or receipt.get('release') != run['commit']:
            return
        pending = path.with_suffix('.spot')
        if pending.exists():
            original = json.loads(pending.read_bytes())
            if any(original.get(k) != receipt.get(k) for k in ('run', 'release', 'scopes')):
                raise ValueError('reconcile the two original account receipts')
        os.replace(path, pending)


def capture(config, run, bridge, products=None, *, futures_check=None, local_check=None,
            preview=False, overview_check=None, spot_ref=None, evidence_checks=None):
    """Leave the spot preview intact while waiting for the wallet read or a confirmed read gap."""
    if futures_check is not None and (not isinstance(futures_check, str) or futures_check not in WEB_GAPS):
        raise ValueError('futures_check accepts a browser read problem only, never an account value')
    if overview_check is not None and (not isinstance(overview_check, str) or overview_check not in OVERVIEW_GAPS):
        raise ValueError('overview_check accepts a browser read problem only, never an account value')
    key = hashlib.sha256(run['run_id'].encode()).hexdigest()
    directory = bridge / 'accounts'
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / (key + '.json')
    pending = path.with_suffix('.spot')
    # Re-entry after a lost client response always imports the same receipt.
    with (directory / '.capture.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists() or (preview and pending.exists()):
            existing = json.loads((path if path.exists() else pending).read_bytes())
            if existing.get('run') != run['run_id'] or existing.get('release') != run['commit']:
                raise ValueError('account receipt belongs to a different run or release')
            return True
        if not preview:
            if not evidence_checks or evidence_checks['account']['next'] in ('RECONCILE', 'READ_NATIVE'):
                raise ValueError('read the current account evidence checks before binding')
        if pending.exists():
            receipt = json.loads(pending.read_bytes())
            if receipt['run'] != run['run_id'] or receipt['release'] != run['commit']:
                raise ValueError('spot preview belongs to a different run or release')
        else:
            if native_blocked(local_check):
                # Record non-coverage, without switching identities or trying another account endpoint.
                at = now()
                scopes = {key: {'tool': tool, 'arguments': args, 'status': 'UNAVAILABLE', 'error': local_check,
                                'not_requested': True, 'requested_at': at, 'as_of': at}
                          for key, (tool, args) in READS.items()}
            else:
                scopes = ({'main_spot': spot_ref} if spot_ref else
                          collect(config['binance_account']['codex_cli'], config['project_dir']))
            receipt = {'run': run['run_id'], 'release': run['commit'], 'scopes': scopes}
        if local_check is not None:
            receipt['local_check'] = local_check
        if not preview:
            # A rejected import can return to the same preview with a genuine
            # failure on one scope. Never apply it to the other wallet.
            outcomes = {'overview_check': overview_check, 'futures_check': futures_check}
            for field, outcome in outcomes.items():
                if outcome and not review_scopes(evidence_checks, field):
                    raise ValueError('unexpected browser outcome outside the original scope')
                if outcome:
                    receipt[field] = outcome
                elif not review_scopes(evidence_checks, field):
                    receipt.pop(field, None)
            if pending_reviews(evidence_checks, receipt):
                return False
            from btc_node import binance_prices
            from btc_node.trading_accounts import SPOT_EARN_ASSETS
            symbols = dict(products or {})
            for name in receipt['scopes']['main_spot'].get('view', {}).get('balances', {}):
                symbols.setdefault(SPOT_EARN_ASSETS.get(name, name), 'SPOT')
            if 'valuation_marks' not in receipt:
                receipt['valuation_marks'] = binance_prices.marks(symbols)
        with tempfile.NamedTemporaryFile(dir=directory, mode='w', delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(receipt, stream)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, pending if preview else path)
                if not preview:
                    pending.unlink(missing_ok=True)
            finally:
                temporary.unlink(missing_ok=True)
        return True
