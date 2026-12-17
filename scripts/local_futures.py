"""Host adapter for one main-account read per original private trading phase.

The Mac helper alone handles Keychain, HMAC and network I/O. The host exchanges
only a blinded account match, a scoped receipt and an enrollment acknowledgment.
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import tempfile
import time

from btc_node import binance_portfolio
from btc_node.codec import Blobs, encode, fingerprint, fingerprint_file, millis, sync_directory
from btc_node.trading_accounts import valid_local_check

SOURCE = Path(__file__).resolve().with_name('binance_keychain.swift')
HOME = Path.home()
INSTALL = HOME / '.config' / 'binance-portfolio'
ENV = {'HOME': str(HOME), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'LANG': 'en_US.UTF-8'}
SETUP_LINK = '币安主账户只读设置.command'
LAUNCH = b'''#!/bin/zsh -f
set -eu
umask 077
unset PYTHONPATH PYTHONHOME DYLD_INSERT_LIBRARIES DYLD_LIBRARY_PATH
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
exec "$(dirname "$0")/btc-core" portfolio-sync --setup-keychain
'''


class Problem(Exception):
    """Only fixed error codes ever reach the CLI or an account snapshot."""


class OnDemandError(ValueError):
    """A standalone read can be recovered without replaying signed queries."""


def private(path, *, directory=False):
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not valid or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Problem('UNSAFE_PATH')


def write_private(path, data, *, executable=False):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(data)
            if executable:
                os.fchmod(out.fileno(), 0o700)
            out.flush()
            os.fsync(out.fileno())
            os.replace(temporary, path)
            sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def tool(args, timeout=10):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=timeout, env=ENV)
    if result.returncode:
        raise Problem('READER_CHECK_FAILED')


def reader(*, prepare=False):
    # Keep the same signed executable and Keychain ACL across unrelated releases.
    digest = fingerprint_file(SOURCE)
    folder = INSTALL / ('reader-' + digest)
    binary, seal = folder / 'read-futures', folder / 'sha256'
    if prepare:
        INSTALL.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not INSTALL.exists() or not prepare and not folder.exists():
        raise Problem('READER_NOT_INSTALLED')
    private(INSTALL, directory=True)
    if prepare and not folder.exists():
        with tempfile.TemporaryDirectory(dir=INSTALL) as tmp:
            target = Path(tmp) / binary.name
            tool(['/usr/bin/xcrun', 'swiftc', '-swift-version', '5', '-O', SOURCE, '-o', target], 120)
            target.chmod(0o700)
            tool(['/usr/bin/codesign', '--force', '--sign', '-', '--options', 'runtime', target])
            tool(['/usr/bin/codesign', '--verify', '--strict', target])
            if fingerprint_file(SOURCE) != digest:
                raise Problem('READER_CHECK_FAILED')
            write_private(Path(tmp) / seal.name, fingerprint_file(target).encode())
            os.rename(tmp, folder)
            sync_directory(INSTALL)
    private(folder, directory=True)
    for path in (binary, seal):
        private(path)
    if seal.read_text() != fingerprint_file(binary):
        raise Problem('READER_CHECK_FAILED')
    tool(['/usr/bin/codesign', '--verify', '--strict', binary])
    return binary, digest


def prepare_reader(config):
    reader(prepare=True)
    folder = Path(config['release_root']).resolve() / 'bin'
    launch = folder / SETUP_LINK
    if not (folder / 'btc-core').is_file():
        raise Problem('READER_NOT_INSTALLED')
    if launch.exists() or launch.is_symlink():
        private(launch)
        if launch.read_bytes() != LAUNCH:
            raise Problem('UNSAFE_PATH')
    else:
        write_private(launch, LAUNCH, executable=True)
    return {'status': 'INSTALLED', 'setup': str(launch)}


def node(command, method, params, operation=None):
    request = {'method': method, 'params': params}
    if operation:
        request['operation_id'] = operation
    try:
        reply = subprocess.run(command, input=encode(request), capture_output=True, timeout=24)
        result = json.loads(reply.stdout)
        if not reply.returncode and result.get('ok') and isinstance(result.get('result'), dict):
            return result['result']
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        pass
    raise Problem('IMPORT_UNCONFIRMED' if operation else 'NODE_UNAVAILABLE')


def receive(proc, timeout):
    deadline = time.monotonic() + timeout
    data = bytearray()
    while len(data) <= 1200000:
        wait = deadline - time.monotonic()
        if wait <= 0 or not select.select([proc.stdout], [], [], wait)[0]:
            raise Problem('READER_TIMEOUT')
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk:
            break
        data.extend(chunk)
        if data.endswith(b'\n'):
            obj = json.loads(data)
            if isinstance(obj, dict):
                if 'error' not in obj:
                    return obj
                if re.fullmatch(r'[A-Z_]{3,40}|HTTP_[1-5]\d\d|BINANCE_-\d{1,6}', obj['error']):
                    raise Problem(obj['error'])
            break
    raise Problem('INVALID_RESPONSE')


def submit(command, digest, run_id=None):
    params = {'receipt': digest}
    if run_id:
        params['run_ref'] = run_id
    return node(command, 'trading.import_local_futures', params, 'binance-local-futures:' + digest)


def import_on_demand(command, digest, body):
    try:
        result = node(command, 'trading.import_local_futures', {'receipt': digest, 'mode': 'ON_DEMAND'},
                      'binance-local-futures:' + digest)
    except Problem:
        raise OnDemandError('本机只读回执尚未确认入库。请用原回执接续 btc-core portfolio-sync --resume ' + digest) from None
    products = {}
    for product in binance_portfolio.TARGETS:
        api = result['products'][product]['readonly_api']
        if api.get('channel') != 'MACOS_KEYCHAIN' or millis(api['completed_at']) != body['completed_ms']:
            raise OnDemandError('Docker 已有更新的合约核对。未采用较早回执。')
        products[product] = {key: api[key] for key in ('symbol', 'positions', 'open', 'conditional', 'history')}
    positions = products['USD-M']['positions']
    short = result.get('short') or {}
    if (short.get('source') == binance_portfolio.SOURCE and short.get('status') in ('PRESENT', 'ABSENT')
            and not positions.get('gap') and positions['as_of'] == short.get('as_of')):
        observation = {k: short[k] for k in ('status', 'as_of', 'quantity', 'entry_price') if k in short}
    else:
        observation = {'status': 'UNKNOWN', 'gap': positions.get('gap') or short.get('gap') or 'CHECK_LATEST_POSITION'}
    return {'status': 'IMPORTED', 'version': result['version'], 'short': observation, 'products': products}


def handoff(proc, command, source, blobs, *, run_id=None, remember=None, setup=False):
    key = fingerprint(run_id.encode()) if run_id else 'SETUP' if setup else 'ON_DEMAND'
    match = receive(proc, 900 if setup else 20).get('verify')
    if not isinstance(match, str) or not re.fullmatch('[a-f0-9]{64}', match):
        raise Problem('IDENTITY_UNAVAILABLE')
    if node(command, 'trading.web_sync_status', {'match_main': match}).get('matched') is not True:
        raise Problem('ACCOUNT_MISMATCH')
    proc.stdin.write(b'MATCH\n')
    proc.stdin.flush()
    body = receive(proc, 115)['body']
    if body.get('account') != match:
        raise Problem('IDENTITY_CHANGED')
    receipt = {'body': body, 'collector_sha256': source, 'binding': key}
    binance_portfolio.local_origin(receipt, collector_sha256=source, binding=key, earliest_ms=0)
    digest = blobs.put(encode(receipt))
    if key == 'ON_DEMAND':
        return import_on_demand(command, digest, body)
    if remember:
        remember({'digest': digest})
    result = submit(command, digest, run_id)
    if run_id:
        return {'status': 'IMPORTED'}
    # A commit acknowledging an older snapshot cannot enroll this key.
    api = result['products']['USD-M']['readonly_api']
    if api.get('channel') != 'MACOS_KEYCHAIN' or millis(api['completed_at']) != body['completed_ms']:
        raise Problem('NEWER_SNAPSHOT')
    if api['positions'].get('gap') or 'count' not in api['positions']:
        raise Problem('INCOMPLETE_MAIN_READ')
    proc.stdin.write(b'ACCEPTED\n')
    proc.stdin.flush()
    if receive(proc, 120).get('status') != 'SAVED':
        raise Problem('KEYCHAIN_WRITE_FAILED')
    gaps = {}
    for product, scopes in result['products'].items():
        summary = scopes['readonly_api']
        missing = [name for name in ('positions', 'open', 'conditional') if summary[name].get('gap')]
        if summary['execution_check']['partial']:
            missing.append('history')
        if missing:
            gaps[product] = missing
    return {'status': 'SAVED', 'version': result['version'], 'as_of': api['positions']['as_of'], 'gaps': gaps}


def run_reader(command, mode, blobs=None, **options):
    binary, digest = reader(prepare=mode == '--setup')
    with subprocess.Popen([binary, mode], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=ENV, bufsize=0) as proc:
        try:
            if mode == '--status':
                if receive(proc, 8) != {'status': 'AVAILABLE'}:
                    raise Problem('KEYCHAIN_UNAVAILABLE')
                result = {'status': 'AVAILABLE'}
            else:
                result = handoff(proc, command, digest, blobs, setup=mode == '--setup', **options)
            if proc.wait(timeout=5) != 0:
                raise Problem('READER_FAILED')
            return result
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def bridge(config):
    folder = Path(config['docker_service']['fact_bridge_dir']) / 'binance-portfolio'
    blobs = Blobs(folder)
    private(folder, directory=True)
    return blobs


def refresh(config, command, run_id):
    """Called only after the service authorizes an unpinned personal phase."""
    try:
        blobs = bridge(config)
        key = fingerprint(run_id.encode())
        marker = blobs.root / ('read-' + key + '.json')
        with (blobs.root / '.read.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)

            def remember(value):
                write_private(marker, encode(value))

            if marker.exists():
                private(marker)
                prior = json.loads(marker.read_bytes())
                if 'digest' in prior:
                    # Unknown import outcome. Replay this receipt, not the exchange queries.
                    blobs.get(prior['digest'])
                    submit(command, prior['digest'], run_id)
                    remember({'status': 'IMPORTED'})
                    return 'IMPORTED'
                return prior['status'] if valid_local_check(prior.get('status')) else 'READER_FAILED'
            try:
                outcome = run_reader(command, '--collect', blobs, run_id=run_id, remember=remember)
            except Problem as error:
                if marker.exists():
                    raise
                outcome = {'status': str(error) if valid_local_check(str(error)) else 'READER_FAILED'}
            remember(outcome)
            return outcome['status']
    except Problem as error:
        return str(error) if valid_local_check(str(error)) else 'READER_FAILED'
    except (OSError, ValueError, AttributeError, KeyError, TypeError, subprocess.SubprocessError):
        return 'READER_FAILED'


def manage(args, config, command):
    try:
        if args.prepare_keychain:
            result = prepare_reader(config)
        elif args.keychain_status:
            result = run_reader(None, '--status')
        elif args.refresh_keychain:
            blobs = bridge(config)
            with (blobs.root / '.read.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                result = run_reader(command, '--collect', blobs)
        else:
            result = run_reader(command, '--setup', bridge(config))
            note = '主账户已核对，合约只读密钥已保存到本机钥匙串。原交易任务下轮将自动核对。'
            if result['gaps']:
                note += '部分委托、成交或币本位资料还需核对。'
            return note + '\n' + json.dumps(result, ensure_ascii=False)
        return json.dumps(result, ensure_ascii=False)
    except Problem as error:
        code = str(error)
        if args.keychain_status:
            return json.dumps({'status': code})
        message = {'CANCELLED': '已取消。',
                   'NOT_CONFIGURED': '本机钥匙串尚未配置主账户只读密钥。',
                   'KEYCHAIN_LOCKED': '请本人解锁本机钥匙串后再核对。',
                   'ACCOUNT_MISMATCH': '这把密钥所属账户与 Docker 已绑定的主账户不符。',
                   'READ_ONLY_NOT_VERIFIED': '无法确认只读权限，请检查所选主账户密钥。',
                   'NODE_UNAVAILABLE': '无法连接 Docker 核对主账户。',
                   'INCOMPLETE_MAIN_READ': 'U 本位仓位未完整返回。',
                   'BINANCE_-2015': '币安拒绝当前密钥、网络来源或接口权限，请核对配置。',
                   'BINANCE_-1021': '请核对 Mac 的系统时间。'}.get(code, '')
        action = '本机合约只读查询未完成。' if args.refresh_keychain else '本机合约只读配置未完成。'
        raise ValueError(action + message + ' ' + code) from None
    except OnDemandError:
        raise
    except (OSError, ValueError, AttributeError, KeyError, TypeError, subprocess.SubprocessError):
        raise ValueError('请检查本机只读程序、钥匙串与 Docker 连接。') from None
