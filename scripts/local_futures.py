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

RELEASE = Path(__file__).resolve().parents[1]
SOURCE = RELEASE / 'binance-readonly' / 'Reader.swift'
QUERIES = SOURCE.with_name('queries.json')
HOME = Path.home()
INSTALL = HOME / '.config' / 'binance-portfolio'
ENV = {'HOME': str(HOME), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'LANG': 'en_US.UTF-8'}
SETUP_LINK = '币安主账户只读设置.command'
UPGRADE_LINK = '启用币安主账户只读查询.command'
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


def enabled(digest):
    folder = INSTALL / ('reader-' + digest)
    marker = folder / 'enabled'
    if not (marker.exists() or marker.is_symlink()):
        return False
    private(folder, directory=True)
    private(marker)
    if marker.read_text() != digest:
        raise Problem('READER_CHECK_FAILED')
    return True


def reader(*, prepare=False, current_only=False):
    # Select exactly one reader before Keychain access. Never switch on a denial.
    # Only changes to the independent native transport can change its identity.
    native = digest = fingerprint_file(SOURCE)
    if not prepare and not enabled(native):
        if current_only:
            raise Problem('READER_ACCESS_REQUIRED' if (INSTALL / ('reader-' + native)).is_dir()
                          else 'READER_NOT_INSTALLED')
        if enabled(binance_portfolio.ACCOUNT_READER):
            digest = binance_portfolio.ACCOUNT_READER
        elif enabled(binance_portfolio.PROFILE_READER):
            digest = binance_portfolio.PROFILE_READER
        elif enabled(binance_portfolio.PORTFOLIO_READER):
            digest = binance_portfolio.PORTFOLIO_READER
        elif (INSTALL / ('reader-' + binance_portfolio.FUTURES_READER)).is_dir():
            digest = binance_portfolio.FUTURES_READER
        else:
            raise Problem('READER_ACCESS_REQUIRED' if (INSTALL / ('reader-' + native)).is_dir()
                          else 'READER_NOT_INSTALLED')
    folder = INSTALL / ('reader-' + digest)
    profiles = (native, binance_portfolio.ACCOUNT_READER, binance_portfolio.PROFILE_READER)
    binary = folder / ('binance-readonly' if digest in profiles else 'read-futures')
    seal = folder / 'sha256'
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
            tool(['/usr/bin/codesign', '--force', '--sign', '-', '--options', 'runtime',
                  '--identifier', 'local.binance.readonly', target])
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


def query_profile(binary, fee_pairs=(), *, history_pairs=(), days=1, recent=None):
    """Install data independently of the executable. Keep pinned profiles for replay."""
    try:
        original_account = binary.parent.name == 'reader-' + binance_portfolio.ACCOUNT_READER
        current = original_account or binary.parent.name == 'reader-' + fingerprint_file(SOURCE)
        base = QUERIES.read_bytes()
        if not current and fingerprint(base) != binance_portfolio.BASE_PROFILE:
            raise Problem('INVALID_QUERY_PLAN')
        content = binance_portfolio.query_bytes(
            base, fee_pairs, extension=SOURCE.with_name('account.json').read_bytes(), profile_v1=not current,
            history_pairs=history_pairs if current else (), days=days if current else 1,
            recent=None if current else recent, original_account=original_account)
    except (KeyError, TypeError, ValueError):
        raise Problem('INVALID_QUERY_PLAN') from None
    digest = fingerprint(content)
    path = binary.parent / ('queries-' + digest + '.json')
    if path.exists() or path.is_symlink():
        private(path)
        if path.read_bytes() != content:
            raise Problem('INVALID_QUERY_PLAN')
    else:
        write_private(path, content)
    check = subprocess.run([binary, '--check-profile', digest], stdin=subprocess.DEVNULL,
                           capture_output=True, env=ENV, timeout=10)
    if check.returncode or json.loads(check.stdout).get('profile_sha256') != digest:
        raise Problem('INVALID_QUERY_PLAN')
    return digest


def prepare_reader(config):
    binary, digest = reader(prepare=True)
    profile = query_profile(binary)
    folder = Path(config['release_root']).resolve() / 'bin'
    if not (folder / 'btc-core').is_file():
        raise Problem('READER_NOT_INSTALLED')
    for name, content in ((SETUP_LINK, LAUNCH), (UPGRADE_LINK, LAUNCH.replace(b'--setup-keychain', b'--authorize-reader'))):
        launch = folder / name
        if launch.exists() or launch.is_symlink():
            private(launch)
            if launch.read_bytes() != content:
                raise Problem('UNSAFE_PATH')
        else:
            write_private(launch, content, executable=True)
    return {'status': 'INSTALLED', 'reader': digest, 'profile_sha256': profile,
            'activated': enabled(digest), 'setup': str(folder / SETUP_LINK), 'upgrade': str(folder / UPGRADE_LINK)}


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
    body = binance_portfolio.portfolio_body(body)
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
        for name in ('margin_assets', 'commission_quote', 'account_mode', 'contract_config', 'usdt_balance'):
            if name in api:
                products[product][name] = {k: v for k, v in api[name].items() if k in ('gap', 'as_of')}
                if 'assets' in api[name]:
                    products[product][name]['assets'] = sorted(api[name]['assets'])
    positions = products['USD-M']['positions']
    short = result.get('short') or {}
    if (short.get('source') == binance_portfolio.SOURCE and short.get('status') in ('PRESENT', 'ABSENT')
            and not positions.get('gap') and positions['as_of'] == short.get('as_of')):
        observation = {k: short[k] for k in ('status', 'as_of', 'quantity', 'entry_price') if k in short}
    else:
        observation = {'status': 'UNKNOWN', 'gap': positions.get('gap') or short.get('gap') or 'CHECK_LATEST_POSITION'}
    bots = result.get('trading_bots') or {}
    if 'trading_bots' not in body:
        bots = {'gap': 'FUTURES_ONLY_READER'}
    elif (bots.get('channel') != 'MACOS_KEYCHAIN' or not bots.get('as_of')
          or millis(bots['as_of']) != body['trading_bots']['as_of_ms']):
        bots = {'gap': 'BOT_OBSERVATION_NOT_ADOPTED'}
    main = result.get('main_api')
    if not main or millis(main['completed_at']) != body['completed_ms'] or 'spot.account' not in body.get('queries', {}):
        main = None
    opened = {}
    if 'spot.open' in body.get('queries', {}) and 'spot.account' not in body['queries']:
        from btc_node import binance_spot
        scope = binance_spot.observation(body, body['queries']['spot.open'], 'spot.open')
        if result.get('spot_open') != binance_spot.scope_status(scope, proof=True):
            opened['spot_open'] = {'gap': 'ORDER_OBSERVATION_NOT_ADOPTED'}
        else:
            opened['spot_open'] = binance_spot.scope_status(scope)
            pair = binance_portfolio.recent_pair(body)
            if pair:
                follow = result.get('recent_orders') or {}
                opened['recent_orders'] = (follow if follow.get('pair') == pair
                                           else {'gap': 'ORDER_OBSERVATION_NOT_ADOPTED'})
    return {'status': 'IMPORTED', 'version': result['version'], 'business_version': result.get('business_version'),
            'short': observation, 'products': products,
            'trading_bots': bots, 'main_api': main, **opened}


def candidate_coverage(body, tracked):
    """A candidate cannot replace an enrolled reader with a partial current check."""
    from btc_node import binance_spot
    mapped = binance_portfolio.portfolio_body(body)
    gaps = {}
    for product in binance_portfolio.TARGETS:
        api = binance_portfolio.product_view(mapped, product)
        for key in ('positions', 'open', 'conditional', 'margin_assets'):
            if key not in api or 'gap' in api[key]:
                gaps[product + '.' + key] = api.get(key, {}).get('gap', 'NOT_RETURNED')
        for index, window in enumerate(api['history']):
            for key in ('orders', 'trades'):
                if window[key].get('gap'):
                    gaps[f'{product}.{key}.{index}'] = window[key]['gap']
        if product == 'USD-M':
            for key in ('usdt_balance', 'commission_quote', 'account_mode', 'contract_config'):
                if key not in api or 'gap' in api[key]:
                    gaps[key] = api.get(key, {}).get('gap', 'NOT_RETURNED')
    bots = binance_portfolio.bot_wallet(mapped)
    if bots.get('gap') or any(bots.get('assets', {}).get(k, {}).get('quantity') is None for k in tracked):
        gaps['trading_bots'] = bots.get('gap', 'BOT_DETAIL_MISSING')
    for name in (*binance_spot.SCOPES, 'wallets'):
        item = body['queries']['trading_bots' if name == 'wallets' else name]
        check = binance_spot.observation(body, item, name)
        if check.get('gap'):
            gaps[name] = check['gap']
    for name in binance_portfolio.HISTORY_PATHS:
        for item in body['queries'].get(name, ()):
            check = binance_spot.observation(body, item, name)
            if check.get('gap'):
                gaps[name + '.' + item['symbol']] = check['gap']
    if gaps:
        raise OnDemandError('候选程序未切换，保留原程序。缺项 ' + '、'.join(f'{k} {v}' for k, v in gaps.items()))


def check_readback(result, body, tracked):
    """The candidate may only take over after Docker adopted each of its current reads."""
    from btc_node import binance_spot
    mapped = binance_portfolio.portfolio_body(body)
    main = result.get('main_api') or {}
    bot = result['trading_bots']
    expected_bots = binance_portfolio.bot_wallet(mapped)
    if (not main or bot.get('gap') or result['short']['status'] == 'UNKNOWN'
            or bot.get('assets') != expected_bots.get('assets') or bot.get('as_of') != expected_bots.get('as_of')
            or any(bot.get('assets', {}).get(name, {}).get('quantity') is None for name in tracked)):
        raise Problem('INCOMPLETE_MAIN_READ')
    # A missing public rule limits that symbol. Its gap, like a successful
    # observation, must survive the Docker round trip without changing scope.
    rules = {key.removeprefix('equity.'): binance_spot.scope_status(
                binance_spot.observation(body, item, key), proof=True)
             for key, item in body['queries'].items() if key.startswith('equity.')}
    if main.get('equity_rules', {}) != rules:
        raise Problem('INCOMPLETE_MAIN_READ')
    for name in (*binance_spot.SCOPES, 'wallets'):
        scope = main['scopes'].get(name, {})
        raw = body['queries']['trading_bots' if name == 'wallets' else name]
        observed = binance_spot.observation(body, raw, name)
        if ('count' not in scope or scope.get('gap') or millis(scope['as_of']) != raw['as_of_ms']
                or 'rows' not in observed or scope.get('observed_digest') != fingerprint(encode(observed['rows']))
                or scope['count'] != len(raw['wallets' if name == 'wallets' else 'rows'])):
            raise Problem('INCOMPLETE_MAIN_READ')
    expected = sorted((name, r['symbol'], r['start_ms'], r['end_ms'], r['as_of_ms'], len(r['rows']))
                      for name in binance_portfolio.HISTORY_PATHS for r in body['queries'].get(name, ()))
    if (any(r.get('gap') for r in main['history'])
            or expected != sorted((r['scope'], r['pair'], millis(r['from']), millis(r['until']),
                                   millis(r['as_of']), r['count']) for r in main['history'])):
        raise Problem('INCOMPLETE_MAIN_READ')
    for product in binance_portfolio.TARGETS:
        api = binance_portfolio.product_view(mapped, product)
        summary = result['products'][product]
        if product == 'USD-M':
            positions = api['positions']
            short = positions['rows'].get('BTCUSDT:SHORT')
            expected_short = {'as_of': positions['as_of'], 'status': 'ABSENT', 'quantity': '0'}
            if short:
                expected_short.update(status='PRESENT', quantity=short['quantity'], entry_price=short['entry_price'])
            if result['short'] != expected_short:
                raise Problem('INCOMPLETE_MAIN_READ')
        for key, value in api.items():
            if key == 'history':
                if len(value) != len(summary[key]):
                    raise Problem('INCOMPLETE_MAIN_READ')
                for row, observed in zip(value, summary[key]):
                    if (any(row[k] != observed.get(k) for k in ('from', 'until'))
                            or any(observed[side].get('gap') or observed[side].get('count') != len(row[side]['rows'])
                                   or observed[side].get('as_of') != row[side]['as_of']
                                   for side in ('orders', 'trades'))):
                        raise Problem('INCOMPLETE_MAIN_READ')
                continue
            scope = summary.get(key, {})
            if (scope.get('gap') or scope.get('as_of') != value['as_of']
                    or 'rows' in value and scope.get('count') != len(value['rows'])
                    or 'assets' in value and scope.get('assets') != sorted(value['assets'])):
                raise Problem('INCOMPLETE_MAIN_READ')


def handoff(proc, command, source, blobs, *, profile=None, run_id=None, remember=None, setup=False, tracked=None):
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
    binance_portfolio.local_origin(receipt, collector_sha256=source, profile_sha256=profile,
                                   binding=key, earliest_ms=0)
    if tracked is not None:
        candidate_coverage(body, tracked)
    digest = blobs.put(encode(receipt))
    if key == 'ON_DEMAND':
        result = import_on_demand(command, digest, body)
        if tracked is not None:
            check_readback(result, body, tracked)
        return result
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
    return {'status': 'SAVED', 'version': result['version'], 'business_version': result.get('business_version'),
            'as_of': api['positions']['as_of'],
            'trading_bots': result.get('trading_bots'), 'gaps': gaps}


def run_reader(command, mode, blobs=None, *, candidate=False, fee_pairs=(), history_pairs=(), days=1, recent=None,
               **options):
    upgrade = mode in ('--setup', '--authorize-reader', '--adopt-reader')
    binary, digest = reader(prepare=upgrade or candidate, current_only=mode == '--collect')
    current = digest in (fingerprint_file(SOURCE), binance_portfolio.ACCOUNT_READER)
    # Only the owner-launched upgrade may request a Keychain dialog. A previously
    # granted ACL can be verified after an interrupted activation without UI.
    action = '--status' if mode == '--adopt-reader' else mode
    standalone = current or digest == binance_portfolio.PROFILE_READER
    if standalone and action == '--collect' and not options.get('run_id') and not history_pairs:
        scope = node(command, 'trading.web_sync_status', {'portfolio_reads': True})
        history_pairs, recent = scope['history_pairs'], scope.get('recent_pair')
    profile = query_profile(binary, fee_pairs, history_pairs=history_pairs, days=days, recent=recent) if (
        standalone and action in ('--collect', '--setup')) else None
    command_line = [binary, action]
    if profile:
        command_line.append(profile)
    with subprocess.Popen(command_line, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=ENV, bufsize=0) as proc:
        try:
            if action in ('--status', '--authorize-reader'):
                if receive(proc, 900 if action == '--authorize-reader' else 8) != {'status': 'AVAILABLE'}:
                    raise Problem('KEYCHAIN_UNAVAILABLE')
                result = {'status': 'AVAILABLE', 'scope': 'FUTURES' if digest == binance_portfolio.FUTURES_READER
                          else 'MAIN_ACCOUNT' if current else 'FUTURES_BOTS_AND_SPOT_ORDERS' if standalone
                          else 'FUTURES_AND_BOTS',
                          'reader': digest, 'standalone': standalone,
                          'profile_sha256': query_profile(binary) if standalone else None}
            else:
                result = handoff(proc, command, digest, blobs, profile=profile, setup=mode == '--setup', **options)
            if proc.wait(timeout=5) != 0:
                raise Problem('READER_FAILED')
            if upgrade:
                # A one-time UI approval does not establish unattended access.
                if action != '--status':
                    check = subprocess.run([binary, '--status'], stdin=subprocess.DEVNULL, capture_output=True,
                                           env=ENV, timeout=10)
                    if check.returncode or json.loads(check.stdout) != {'status': 'AVAILABLE'}:
                        raise Problem('READER_ACCESS_REQUIRED')
                if mode != '--setup':
                    # Keep using the enrolled reader until Docker verifies a fresh main-account read.
                    with (blobs.root / '.read.lock').open('a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        result = run_reader(command, '--collect', blobs, candidate=True, tracked=options.get('tracked', ()))
                write_private(binary.parent / 'enabled', digest.encode())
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


def refresh(config, command, run_id, *, fee_pairs=(), history_pairs=(), days=1, recent=None):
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
                outcome = run_reader(command, '--collect', blobs, run_id=run_id, remember=remember,
                                     fee_pairs=fee_pairs[:binance_portfolio.MAX_FEE_PAIRS],
                                     history_pairs=history_pairs, days=days, recent=recent)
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


def wallet_coverage(result, config):
    """Only the direct wallet result from this import can satisfy this check."""
    view = result.get('trading_bots') or {}
    assets = view.get('assets', {}) if view.get('channel') == 'MACOS_KEYCHAIN' else {}
    tracked = sorted(config.get('public_bstocks') or {})
    gaps = {name: assets.get(name, {}).get('gap') or view.get('gap') or 'BOT_DETAIL_MISSING'
            for name in tracked if assets.get(name, {}).get('quantity') is None}
    return {'next': 'LIMITED' if gaps else 'READY' if tracked else 'NOT_TRACKED',
            'confirmed': [name for name in tracked if name not in gaps], 'gaps': gaps}


def manage(args, config, command):
    try:
        if args.prepare_keychain:
            result = prepare_reader(config)
        elif args.authorize_reader or args.adopt_reader:
            mode = '--authorize-reader' if args.authorize_reader else '--adopt-reader'
            result = run_reader(command, mode, bridge(config), tracked=tuple(config.get('public_bstocks') or ()))
            check = wallet_coverage(result, config)
            if args.adopt_reader:
                return json.dumps({**result, 'trading_bots_refresh': check}, ensure_ascii=False)
            missing = '、'.join(name + ' ' + reason for name, reason in check['gaps'].items())
            status = f"密钥直查现货、理财和合约已核，机器人钱包已核 {len(check['confirmed'])} 项。"
            if missing:
                status += '以下分项未核实，不能据此推断余额或成本：' + missing + '。'
            edition = result.get('business_version') or f"v{result['version']}（原回执未标日期号）"
            return f"独立只读程序已启用，主账户核验通过，Docker 账本版本 {edition}。" + status
        elif args.keychain_status:
            result = run_reader(None, '--status')
        elif args.refresh_keychain:
            blobs = bridge(config)
            with (blobs.root / '.read.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                result = run_reader(command, '--collect', blobs)
            result['trading_bots_refresh'] = wallet_coverage(result, config)
        else:
            result = run_reader(command, '--setup', bridge(config))
            result['trading_bots_refresh'] = wallet_coverage(result, config)
            note = '主账户已核对，只读密钥已保存到本机钥匙串。原交易任务下轮将自动核对。'
            if result['gaps']:
                note += '部分委托、成交或币本位资料还需核对。'
            return note + '\n' + json.dumps(result, ensure_ascii=False)
        return json.dumps(result, ensure_ascii=False)
    except Problem as error:
        code = str(error)
        if args.keychain_status:
            return json.dumps({'status': code})
        message = {'CANCELLED': '已取消。',
                   'READER_ACCESS_REQUIRED': '新版尚不能在后台读取钥匙串，原程序选择保持不变。',
                   'NOT_CONFIGURED': '本机钥匙串尚未配置主账户只读密钥。',
                   'KEYCHAIN_UNAVAILABLE': '当前只读程序未取得钥匙串访问，原配置保留。',
                   'KEYCHAIN_LOCKED': '所选程序未能在后台读取本机钥匙串。',
                   'INVALID_QUERY_PLAN': '只读查询清单未通过校验，未发起账户查询。',
                   'ACCOUNT_MISMATCH': '这把密钥所属账户与 Docker 已绑定的主账户不符。',
                   'READ_ONLY_NOT_VERIFIED': '无法确认只读权限，请检查所选主账户密钥。',
                   'NODE_UNAVAILABLE': '无法连接 Docker 核对主账户。',
                   'INCOMPLETE_MAIN_READ': '主账户分项回读不完整或与原回执不符。',
                   'BINANCE_-2015': '币安拒绝当前密钥、网络来源或接口权限，请核对配置。',
                   'BINANCE_-1021': '请核对 Mac 的系统时间。'}.get(code, '')
        action = '本机只读查询未完成。' if args.refresh_keychain else '本机只读配置未完成。'
        raise ValueError(action + message + ' ' + code) from None
    except OnDemandError:
        raise
    except (OSError, ValueError, AttributeError, KeyError, TypeError, subprocess.SubprocessError):
        raise ValueError('请检查本机只读程序、钥匙串与 Docker 连接。') from None
