"""Verified Binance checks. Product-wide snapshots and BTC-only history stay separate."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import re

from . import binance_ledger as ledger
from .codec import Conflict, encode, fingerprint, millis, stamp, utc

# The original two Mac collectors are accepted only with their original schemas.
MANUAL_PROGRAMS = {'a5230cb447b1cbc8dccb4170baf7363e60264482': 'binance-futures-v1',
                   'f82dbe1e1ba312c2e821d2e4065b07c9f244ccb7': 'binance-portfolio-v2'}
FUTURES_READER = '77cd9008b596b06ace8594243cbc0856c4d036c1141f06a0ea7f7f38dd058e45'
PORTFOLIO_READER = 'e5070b9a256e238a1a26cfc430dcbbc0f625db13cbac29034a6d45da86f6dcde'
PROFILE_READER = '34e40ea0ae138f95f02f9b3f21d95b19621437a1cae416300a87325e95785399'
ACCOUNT_READER = '826aa50524d45b481788294c7f02e66a34c8932351e79dbfe715403c2fb0e069'
ACCOUNT_PROFILE = '7d3116e04c8a750a9addfef345d643fa6103d46436a3ca2933bb659cd361fdcd'
EQUITY_PATH = '/sapi/v1/equity/market/exchangeInfo'
EQUITY_COLUMNS = ('symbol', 'tradability', 'fractionable', 'stepSize', 'minQty', 'maxQty', 'minNotional', 'maxNotional')
BASE_PROFILE = '3c42cd5c8422b33a6e19618e5bbbba19f37a2b6ef979d1e1f0db81336bcd6fc2'
ACCOUNT_PATHS = {'spot.account': '/api/v3/account', 'spot.open': '/api/v3/openOrders',
                 'USD-M.config': '/fapi/v1/symbolConfig', 'USD-M.mode': '/fapi/v1/accountConfig',
                 'COIN-M.balance': '/dapi/v1/balance', 'earn.flexible': '/sapi/v1/simple-earn/flexible/position',
                 'earn.locked': '/sapi/v1/simple-earn/locked/position',
                 'earn.redemptions': '/sapi/v1/simple-earn/flexible/history/redemptionRecord'}
HISTORY_PATHS = {'spot.orders': '/api/v3/allOrders', 'spot.trades': '/api/v3/myTrades'}
# These are the two extensions of the original reader, before and after coin margin coverage.
ORDER_PROFILES = ({'spot.open'}, {'spot.open', 'COIN-M.balance'})
DAY = 86400000
TARGETS = {'USD-M': 'BTCUSDT', 'COIN-M': 'BTCUSD_PERP'}
SOURCE = 'BINANCE_API_READONLY'
WEEK = 7 * 86400000
MAX_FEE_PAIRS = 14


def timestamp(value):
    if type(value) is not int or not 0 < value <= millis():
        raise ValueError('invalid Binance API observation time')
    return stamp(datetime.fromtimestamp(value / 1000, timezone.utc))


def identifier(value):
    if not re.fullmatch(r'[0-9]{1,24}', str(value)):
        raise ValueError('invalid Binance API record identifier')
    return str(value)


def validate_origin(receipt):
    body = receipt['body']
    if (not re.fullmatch('[a-f0-9]{64}', receipt['artifact_sha256'])
            or body.get('commit') not in MANUAL_PROGRAMS or body.get('schema') != MANUAL_PROGRAMS[body['commit']]
            or ('trading_bots' in body) != (body['schema'] == 'binance-portfolio-v2')
            or body.get('repository') != 'york6668/binance-portfolio'
            or not re.fullmatch('[1-9][0-9]{0,23}', body.get('run_id', ''))
            or not re.fullmatch('[1-9][0-9]{0,9}', body.get('attempt', ''))):
        raise ValueError('unrecognized Binance check origin')
    validate_body(body)


def validate_body(body):
    if (not re.fullmatch('[a-f0-9]{64}', body.get('account', ''))
            or set(body.get('products', {})) != set(TARGETS)):
        raise ValueError('invalid Binance main-account coverage')
    timestamp(body['started_ms'])
    timestamp(body['completed_ms'])
    if not 0 <= body['completed_ms'] - body['started_ms'] <= 120000:
        raise ValueError('invalid account check time span')


def checked_pairs(names):
    pairs = sorted(set(names))
    if len(pairs) > MAX_FEE_PAIRS or any(not re.fullmatch('[A-Z0-9]{1,24}_(USDC|USDT)', p) for p in pairs):
        raise Conflict('invalid Binance commission pairs')
    return pairs


def fee_pairs(body):
    if body.get('schema') != 'binance-keychain-reads-v1':
        return []
    reads = body.get('queries', {})
    if not isinstance(reads, dict):
        raise Conflict('invalid Binance read set')
    return checked_pairs(name[4:] for name in reads if name.startswith('fee.'))


def validate_coverage(plan):
    """A filtered or misrouted empty array must never certify an empty account."""
    by_name = {item['name']: item for item in plan['queries']}
    paths = {'positions': 'positionRisk', 'open': 'openOrders', 'conditional': 'openAlgoOrders',
             'orders': 'allOrders', 'trades': 'userTrades'}
    for product, prefix in (('USD-M', 'fapi'), ('COIN-M', 'dapi')):
        for scope, operation in paths.items():
            item = by_name.get(product + '.' + scope, {})
            history = scope in ('orders', 'trades')
            if (not re.fullmatch(f'/{prefix}/v[1-9][0-9]?/{operation}', item.get('path', ''))
                    or item.get('symbol') != (TARGETS[product] if history else None)
                    or ('weeklyLimit' in item) != history):
                raise Conflict('invalid Binance product coverage')
    wallet = by_name.get('trading_bots', {})
    if (wallet.get('wallet') != 'Trading Bots'
            or not re.fullmatch('/sapi/v[1-9][0-9]?/asset/wallet/balance', wallet.get('path', ''))
            or not {'asset', 'free', 'locked', 'freeze', 'withdrawing'} <= set(plan['columns'][wallet['columns']])):
        raise Conflict('invalid Binance Trading Bots coverage')
    # Older pinned releases may not have these optional account queries.
    if 'USD-M.commission' in by_name:
        item = by_name['USD-M.commission']
        if (item.get('path') != '/fapi/v1/commissionRate' or item.get('symbol') != TARGETS['USD-M']
                or set(plan['columns'][item['columns']]) != {'symbol', 'makerCommissionRate', 'takerCommissionRate'}):
            raise Conflict('invalid Binance USD-M commission coverage')
    if 'USD-M.balance' in by_name:
        item = by_name['USD-M.balance']
        columns = {'asset', 'balance', 'availableBalance', 'marginAvailable', 'updateTime'}
        if (set(item) != {'name', 'path', 'columns'} or item['path'] != '/fapi/v3/balance'
                or set(plan['columns'][item['columns']]) != columns):
            raise Conflict('invalid Binance USD-M balance coverage')


def history_request(body):
    """Rebuild the exact requested symbols and windows, even for scoped failures."""
    reads = body.get('queries', {})
    if not HISTORY_PATHS.keys() & reads.keys():
        return [], 1
    shapes = []
    for name in HISTORY_PATHS:
        rows = reads.get(name)
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_FEE_PAIRS:
            raise Conflict('incomplete Binance account history request')
        shapes.append([(row['symbol'], row['start_ms'], row['end_ms']) for row in rows])
    pairs = checked_pairs(s[:-4] + '_' + s[-4:] for s, _, _ in shapes[0])
    end = shapes[0][0][2]
    days = len(shapes[0]) // len(pairs)
    expected = [(p.replace('_', ''), end - DAY * (i + 1), end - DAY * i)
                for i in range(days) for p in pairs]
    if (shapes != [expected, expected] or not 1 <= days <= 7 or not body['started_ms'] <= end <= body['completed_ms']
            or any(r['request_ms'] < r['end_ms'] for name in HISTORY_PATHS for r in reads[name])):
        raise Conflict('unexpected Binance account history coverage')
    return pairs, days


def recent_pair(body):
    """The original reader can retrieve a pair's latest rows, never a dated spot window."""
    reads = body.get('queries', {})
    names = {k for k in reads if k.startswith(('spot.orders.', 'spot.trades.'))}
    if not names:
        return None
    pair = next(iter(names)).split('.', 2)[-1]
    if (names != {name + '.' + pair for name in HISTORY_PATHS}
            or ACCOUNT_PATHS.keys() & reads.keys() not in ORDER_PROFILES or HISTORY_PATHS.keys() & reads.keys()):
        raise Conflict('match both recent spot reads to the same pair and open-order profile')
    return checked_pairs([pair])[0]


def query_bytes(source, pairs=(), *, extension=None, history_pairs=(), days=1, profile_v1=False, recent=None,
                original_account=False):
    """Host and Docker regenerate the same plan. The original binary keeps its original base."""
    plan = json.loads(source)
    validate_coverage(plan)
    if recent and not profile_v1:
        raise Conflict('use bounded history with the current main account reader')
    if profile_v1:
        # Rebuild each pinned profile from its release, including older lists
        # without coin balances or conditional order linkage.
        extra = json.loads(extension) if extension else {}
        scopes = extra.get('profile_v1', [])
        if recent and (not scopes or extra.get('recent_v1') != list(HISTORY_PATHS)):
            raise Conflict('recent spot reads are not supported by this release')
        if scopes:
            reads = [q for q in extra['queries'] if q['name'] in scopes]
            columns = {'spot.open': 'spotOrders', 'COIN-M.balance': 'coinBalance'}
            links = extra.get('conditional_v1', [])
            if (fingerprint(source) != BASE_PROFILE or set(scopes) not in ORDER_PROFILES
                    or scopes != [name for name in columns if name in scopes]
                    or reads != [{'name': name, 'path': ACCOUNT_PATHS[name], 'columns': columns[name]}
                                 for name in scopes]
                    or links not in ([], ['actualOrderId', 'triggerTime'])
                    or ('COIN-M.balance' in scopes and extra['columns'].get('coinBalance') !=
                        ['asset', 'balance', 'availableBalance', 'updateTime'])):
                raise Conflict('invalid Binance original reader coverage')
            plan['queries'].extend(reads)
            plan['columns']['conditional'].extend(links)
            for name in scopes:
                plan['columns'][columns[name]] = extra['columns'][columns[name]]
            if recent:
                pair = checked_pairs([recent])[0]
                plan['columns']['spotFills'] = extra['columns']['spotFills']
                # No weeklyLimit. Spot requests with both times can span at most one day.
                for name, columns in [('spot.orders', 'spotOrders'), ('spot.trades', 'spotFills')]:
                    plan['queries'].append({'name': name + '.' + pair, 'path': HISTORY_PATHS[name],
                                            'columns': columns, 'symbol': pair.replace('_', '')})
            source = encode(plan)
        extension = None
    if extension is None:
        if history_pairs or days != 1:
            raise Conflict('account history requires the current Binance reader')
        if not pairs:
            return source
    else:
        extra = json.loads(extension)
        if (extra['version'] != 2 or set(extra['columns']) & set(plan['columns'])
                or type(days) is not int or not 1 <= days <= 7 or days * len(history_pairs) > MAX_FEE_PAIRS):
            raise Conflict('unexpected account query extension')
        for key, paths in [('queries', ACCOUNT_PATHS), ('history', HISTORY_PATHS)]:
            if (len(extra[key]) != len(paths) or {q['name']: q['path'] for q in extra[key]} != paths
                    or any(q.get('symbol') != (TARGETS['USD-M'] if q['name'] == 'USD-M.config' else None)
                           or set(q) - {'name', 'path', 'symbol', 'columns'} for q in extra[key])):
                raise Conflict('invalid account scope definition')
        plan['version'] = extra['version']
        plan['columns'].update(extra['columns'])
        # An activated algo and the working child are a single pending instruction.
        plan['columns']['conditional'].extend(['actualOrderId', 'triggerTime'])
        plan['queries'].extend(extra['queries'])
        if original_account and 'equity_symbols' in extra:
            if fingerprint(encode(plan)) != ACCOUNT_PROFILE:
                raise Conflict('unrecognized original main account profile')
        elif 'equity_symbols' in extra:
            # Project two additional scalars from the existing signed position
            # response. Old releases and the two older readers retain their plans.
            if 'flexible_income' in extra:
                income = extra['flexible_income']
                if income != ['latestAnnualPercentageRate', 'yesterdayRealTimeRewards']:
                    raise Conflict('invalid flexible income fields')
                plan['columns']['flexible'].extend(income)
            tickers = extra['equity_symbols']
            if (not isinstance(tickers, list) or not 1 <= len(tickers) <= 8
                    or any(not isinstance(t, str) or not re.fullmatch('[A-Z][A-Z0-9.-]{0,15}', t) for t in tickers)
                    or len(set(tickers)) != len(tickers)):
                raise Conflict('provide distinct supported equity symbols for the rule checks')
            plan['columns']['equity'] = list(EQUITY_COLUMNS)
            plan['queries'].extend({'name': 'equity.' + t, 'path': EQUITY_PATH, 'symbol': t, 'columns': 'equity'}
                                   for t in tickers)
        if history_pairs:
            symbols = [p.replace('_', '') for p in checked_pairs(history_pairs)]
            plan['queries'].extend({**q, 'symbols': symbols, 'days': days} for q in extra['history'])
    for pair in checked_pairs(pairs):
        plan['queries'].append({'name': 'fee.' + pair, 'path': '/api/v3/account/commission',
                                'symbol': pair.replace('_', ''), 'columns': 'spotFee'})
    return encode(plan)


def reader_release(release, pairs=(), *, collector=None, history_pairs=(), days=1, recent=None):
    """Use the version pinned to the run. Older releases have no external query profile."""
    folder = release / 'binance-readonly'
    if not folder.exists():
        return {'collector_sha256': fingerprint((release / 'scripts/binance_keychain.swift').read_bytes())}
    base = (folder / 'queries.json').read_bytes()
    native = fingerprint((folder / 'Reader.swift').read_bytes())
    extension = folder / 'account.json'
    extra = extension.read_bytes() if extension.exists() else None
    if (collector == ACCOUNT_READER and native not in (ACCOUNT_READER, PROFILE_READER)
            and extra and 'equity_symbols' in json.loads(extra)):
        native = ACCOUNT_READER
    if collector == PROFILE_READER and native != PROFILE_READER:
        if fingerprint(base) != BASE_PROFILE:
            raise Conflict('unrecognized legacy Binance profile')
        native = PROFILE_READER
    profile = query_bytes(base, pairs, extension=extra,
                          profile_v1=native == PROFILE_READER, history_pairs=history_pairs, days=days, recent=recent,
                          original_account=native == ACCOUNT_READER)
    return {'collector_sha256': native,
            'profile_sha256': fingerprint(profile),
            'query_names': [item['name'] for item in json.loads(profile)['queries']]}


def portfolio_body(body):
    """Map the stable reader's separately timed observations to the portfolio contract.

    Preserve the native receipt byte-for-byte. A new query or mapping is a release
    change, independent of the executable that can access the login keychain.
    """
    if body.get('schema') != 'binance-keychain-reads-v1':
        return body
    reads = body['queries']
    expected = {product + '.' + scope for product in TARGETS
                for scope in ('positions', 'open', 'conditional', 'orders', 'trades')}
    expected.update('fee.' + pair for pair in fee_pairs(body))
    account_scopes = ACCOUNT_PATHS.keys() & reads.keys()
    if account_scopes in ORDER_PROFILES:
        expected.update(account_scopes)
        pair = recent_pair(body)
        if pair:
            expected.update(name + '.' + pair for name in HISTORY_PATHS)
    elif account_scopes:
        expected.update(ACCOUNT_PATHS)
        equities = [name for name in reads if re.fullmatch(r'equity\.[A-Z][A-Z0-9.-]{0,15}', name)]
        if len(equities) > 8:
            raise Conflict('unexpected equity parameter coverage')
        expected.update(equities)
        if history_request(body)[0]:
            expected.update(HISTORY_PATHS)
    if set(reads) - {'USD-M.commission', 'USD-M.balance'} != expected | {'trading_bots'}:
        raise Conflict('unexpected Binance read coverage')
    products = {}
    for product, symbol in TARGETS.items():
        current = {key: reads[product + '.' + key] for key in ('positions', 'open', 'conditional')}
        windows = {key: reads[product + '.' + key] for key in ('orders', 'trades')}
        if any(not isinstance(rows, list) or len(rows) != 2 for rows in windows.values()):
            raise Conflict('incomplete Binance history windows')
        history = []
        for index in range(2):
            window = {}
            for scope, values in windows.items():
                row = values[index]
                if row['symbol'] != symbol:
                    raise Conflict('wrong history contract')
                for key in ('symbol', 'start_ms', 'end_ms'):
                    if window.setdefault(key, row[key]) != row[key]:
                        raise Conflict('Binance history intervals differ')
                window[scope] = {k: v for k, v in row.items() if k not in ('symbol', 'start_ms', 'end_ms')}
            history.append(window)
        products[product] = {**current, 'history': history}
    return {**body, 'products': products, 'trading_bots': reads['trading_bots']}


def local_origin(receipt, *, collector_sha256, binding, earliest_ms, profile_sha256=None, query_names=None):
    raw = receipt['body']
    collector = receipt.get('collector_sha256')
    fields = {'schema', 'account', 'started_ms', 'completed_ms'}
    if collector == FUTURES_READER:
        schema = 'binance-keychain-futures-v1'
        fields.add('products')
    elif collector == PORTFOLIO_READER and (profile_sha256 or collector_sha256 == PORTFOLIO_READER):
        schema = 'binance-keychain-portfolio-v2'
        fields.update(('products', 'trading_bots'))
    else:
        schema = 'binance-keychain-reads-v1'
        fields.update(('queries', 'profile_sha256'))
        if (not profile_sha256 or raw.get('profile_sha256') != profile_sha256 or collector != collector_sha256
                or not isinstance(raw.get('queries'), dict)
                or (query_names is not None and set(raw['queries']) != set(query_names))
                or (fee_pairs(raw) and not re.fullmatch('[a-f0-9]{64}', binding))
                or not re.fullmatch('[a-f0-9]{64}', collector or '')):
            raise Conflict('unexpected Binance reader or query profile')
    if (set(receipt) != {'body', 'collector_sha256', 'binding'} or set(raw) != fields
            or raw['schema'] != schema or receipt['binding'] != binding):
        raise Conflict('unexpected local Binance collector or run')
    if (collector != PROFILE_READER and 'spot.open' in raw.get('queries', {})
            and 'spot.account' not in raw['queries']):
        raise Conflict('incomplete Binance main account profile')
    body = portfolio_body(raw)
    validate_body(body)
    if body['started_ms'] < earliest_ms:
        raise Conflict('local futures read predates the frozen market')
    return {'channel': 'MACOS_KEYCHAIN', 'collector_sha256': collector, 'binding': binding,
            **({'profile_sha256': profile_sha256} if 'queries' in raw else {}),
            'run_id': 'local:' + fingerprint(encode(receipt)), 'attempt': '1',
            'completed_at': timestamp(body['completed_ms'])}


def position(row):
    amount = ledger.dec(row['positionAmt'], signed=True)
    leg = 'SHORT' if amount < 0 else 'LONG'
    if not amount or row['positionSide'] not in ('BOTH', leg):
        raise ValueError('invalid signed Binance position')
    return {'symbol': row['symbol'], 'leg': leg, 'quantity': ledger.num(abs(amount)),
            'entry_price': row['entryPrice']}


def order(row, product, at, conditional):
    instrument = ledger.symbol(row['symbol'])
    ledger.check_contract(instrument, product)
    side, leg = row['side'], row['positionSide']
    status = row['algoStatus' if conditional else 'status']
    kind = row['orderType' if conditional else 'type']
    if (leg not in ('LONG', 'SHORT', 'BOTH') or side not in ('SELL', 'BUY')
            or not all(re.fullmatch('[A-Z_0-9]{1,48}', field) for field in (status, kind))):
        raise ValueError('unknown Binance order')
    created = timestamp(row['createTime' if conditional else 'time'])
    if utc(created) > utc(at):
        raise ValueError('order created after the observation')
    result = {'symbol': instrument, 'side': side, 'leg': leg, 'type': kind, 'status': status,
              'time': created, 'exported_at': at, 'quantity': ledger.num(ledger.dec(
                  row['quantity' if conditional else 'origQty'])), 'price': ledger.num(ledger.dec(row['price']))}
    if not conditional:
        result['executed'] = ledger.num(ledger.dec(row['executedQty']))
    elif row.get('actualOrderId') not in (None, '', '0', 0):
        result['child'] = instrument + '/' + identifier(row['actualOrderId'])
    elif row.get('triggerTime') or status not in ('NEW', 'PENDING_NEW'):
        result['triggered'] = True
    for field in ('stopPrice', 'triggerPrice'):
        if field in row:
            result['trigger_price'] = ledger.num(ledger.dec(row[field]))
    for field in ('closePosition', 'reduceOnly'):
        if field in row:
            if type(row[field]) is not bool:
                raise ValueError('invalid order instruction')
            result[field] = row[field]
    if row.get('updateTime'):
        result['updated_at'] = timestamp(row['updateTime'])
    return instrument + '/' + identifier(row['algoId' if conditional else 'orderId']), result


def trade(row):
    result = ledger.fill_record({'symbol': row['symbol'], 'side': row['side'], 'leg': row['positionSide'],
                                 'trade_id': identifier(row['id']), 'order_id': identifier(row['orderId']),
                                 'quantity': row['qty'], 'price': row['price'], 'time': timestamp(row['time']),
                                 'fee': row['commission'] + ' ' + row['commissionAsset'], 'realized': row['realizedPnl']})
    return result['symbol'] + '/' + result['trade_id'], result


def scope(body, product, name, item, window=None):
    """Never turn a failed or malformed partial response into a zero count."""
    requested, observed = item['request_ms'], item['as_of_ms']
    at = timestamp(observed)
    if not body['started_ms'] <= requested <= observed <= body['completed_ms']:
        raise ValueError('observation outside the verified check')
    meta = {'requested_at': timestamp(requested), 'as_of': at}
    if 'gap' in item:
        if 'rows' in item or not re.fullmatch(r'HTTP_[1-5][0-9]{2}|BINANCE_-[0-9]{1,6}|'
                                               r'READ_FAILED|SIZE_LIMIT|INVALID_RESPONSE', item['gap']):
            raise ValueError('invalid Binance API read status')
        return {**meta, 'gap': item['gap']}
    try:
        rows = item['rows']
        if not isinstance(rows, list) or 'truncated' in item and not window:
            raise ValueError('incomplete current account snapshot')
        if name == 'balance':
            assets = {}
            for row in rows:
                key = ledger.symbol(row['asset'])
                updated = row['updateTime']
                if (key in assets or type(updated) is not int or not 0 <= updated <= observed
                        or product == 'USD-M' and type(row['marginAvailable']) is not bool
                        or not all(re.fullmatch(r'-?[0-9]{1,20}(?:\.[0-9]{1,18})?', row[k])
                                   for k in ('balance', 'availableBalance'))):
                    raise ValueError('invalid margin asset')
                assets[key] = {'asset': key, 'wallet_balance': ledger.num(ledger.dec(row['balance'], signed=True)),
                               'available_balance': ledger.num(ledger.dec(row['availableBalance'], signed=True)),
                               **({'multi_asset_eligible': row['marginAvailable']} if product == 'USD-M' else {}),
                               'updated_at': timestamp(updated) if updated else None}
            return {**meta, 'assets': assets}
        if name == 'mode':
            row, = rows
            if any(type(row[k]) is not bool for k in ('dualSidePosition', 'multiAssetsMargin')):
                raise ValueError('invalid futures account mode')
            return {**meta, 'dual_side': row['dualSidePosition'], 'multi_asset': row['multiAssetsMargin']}
        if name == 'config':
            row, = rows
            if (row['symbol'] != TARGETS[product] or row['marginType'] not in ('ISOLATED', 'CROSSED')
                    or type(row['leverage']) is not int or row['leverage'] <= 0):
                raise ValueError('invalid futures leverage or margin type')
            return {**meta, 'symbol': row['symbol'], 'margin_type': row['marginType'], 'leverage': row['leverage'],
                    'max_notional': ledger.num(ledger.dec(row['maxNotionalValue']))}
        if name == 'commission':
            row, = rows
            if (product != 'USD-M' or row['symbol'] != TARGETS[product]
                    or not re.fullmatch(r'-?0(?:\.[0-9]{1,18})?', row['makerCommissionRate'])
                    or not re.fullmatch(r'0(?:\.[0-9]{1,18})?', row['takerCommissionRate'])):
                raise ValueError('invalid contract tariff')
            return {**meta, 'symbol': row['symbol'],
                    'maker_bps': ledger.num(ledger.dec(row['makerCommissionRate'], signed=True) * 10000),
                    'taker_bps': ledger.num(ledger.dec(row['takerCommissionRate']) * 10000)}
        if name == 'positions':
            values = [position(r) for r in rows]
            view = ledger.positions_view({'as_of': at, 'rows': values, 'product': product,
                                          'complete': True, 'all_symbols': True, 'count': len(values)}, {})
            return {**meta, **view, 'source': SOURCE}
        records = {}
        for row in rows:
            key, result = (trade(row) if name == 'trades' else order(row, product, at, name == 'conditional'))
            if key in records or window and (result['symbol'] != TARGETS[product]
                                             or not window[0] <= millis(result['time']) < window[1]):
                raise ValueError('duplicate or out of scope Binance record')
            if not window:
                remaining = ledger.dec(result['quantity']) - ledger.dec(result.get('executed', '0'))
                if remaining < 0 or not remaining and not result.get('closePosition'):
                    raise ValueError('inconsistent pending order size')
                if not result.get('closePosition'):
                    result['remaining'] = ledger.num(remaining)
            records[key] = result
        if window:
            limit = 100 if name == 'orders' and product == 'COIN-M' else 1000
            if len(rows) >= limit or item.get('truncated'):
                meta['gap'] = 'LIMIT_REACHED'
        return {**meta, 'rows': records}
    except (KeyError, TypeError, ValueError):
        return {**meta, 'gap': 'INVALID_RESPONSE'}


def product_view(body, product):
    raw = body['products'][product]
    current = {key: scope(body, product, key, raw[key]) for key in ('positions', 'open', 'conditional')}
    if body.get('schema') == 'binance-keychain-reads-v1':
        for name, field in (('commission', 'commission_quote'), ('balance', 'margin_assets'),
                            ('mode', 'account_mode'), ('config', 'contract_config')):
            query = product + '.' + name
            if query in body['queries']:
                try:
                    current[field] = scope(body, product, name, body['queries'][query])
                except (KeyError, TypeError, ValueError):
                    # A malformed optional timestamp cannot invalidate an independent position read.
                    current[field] = {'gap': 'INVALID_RESPONSE'}
        if product == 'USD-M' and 'margin_assets' in current:
            balances = current['margin_assets']
            current['usdt_balance'] = {**{k: v for k, v in balances.items() if k != 'assets'},
                                       **balances.get('assets', {}).get('USDT', {'gap': balances.get('gap', 'USDT_NOT_RETURNED')})}
    history = []
    if len(raw['history']) != 2:
        raise ValueError('expected the two original Binance history windows')
    for row in raw['history']:
        start, end = row['start_ms'], row['end_ms']
        if (row['symbol'] != TARGETS[product] or end - start != WEEK
                or history and end != raw['history'][0]['start_ms']
                or not history and not body['started_ms'] <= end <= body['completed_ms']
                or end > min(row[key]['request_ms'] for key in ('orders', 'trades'))):
            raise ValueError('invalid contract or history range')
        history.append({'symbol': row['symbol'], 'from': timestamp(start), 'until': timestamp(end),
                        **{key: scope(body, product, key, row[key], (start, end)) for key in ('orders', 'trades')}})
    return {**current, 'history': history}


def bot_wallet(body):
    """Read the bot slice only. A BTC equivalent is not a token quantity or spendable cash."""
    item = body['trading_bots']
    requested, at = item['request_ms'], item['as_of_ms']
    meta = {'requested_at': timestamp(requested), 'as_of': timestamp(at)}
    if not body['started_ms'] <= requested <= at <= body['completed_ms']:
        raise ValueError('wallet observation outside the verified check')
    if 'gap' in item:
        if set(item) - {'wallets'} != {'request_ms', 'as_of_ms', 'gap'} or not re.fullmatch(
                r'HTTP_[1-5][0-9]{2}|BINANCE_-[0-9]{1,6}|READ_FAILED|SIZE_LIMIT|INVALID_RESPONSE|'
                r'BOT_WALLET_MISSING|BOT_DETAIL_MISSING|READ_ONLY_NOT_VERIFIED|IDENTITY_CHANGED|IDENTITY_UNAVAILABLE',
                item['gap']):
            raise ValueError('invalid Binance wallet read status')
        return {**meta, 'gap': item['gap']}
    try:
        wallet = item['wallet']
        if wallet['walletName'] != 'Trading Bots' or wallet['activate'] is not True:
            return {**meta, 'gap': 'BOT_WALLET_MISSING'}
        rows = wallet['assetBalances']
        total = ledger.dec(wallet['balance'])
        if not isinstance(rows, list) or not rows:
            return {**meta, 'gap': 'BOT_DETAIL_MISSING'}
        assets = {}
        for row in rows:
            symbol = ledger.symbol(row['asset'])
            if symbol in assets:
                raise ValueError('duplicate bot asset')
            try:
                parts = {key: ledger.dec(row[key]) for key in ('free', 'locked', 'freeze', 'withdrawing')}
            except (KeyError, ValueError):
                assets[symbol] = {'gap': 'BOT_DETAIL_INCOMPLETE'}
                continue
            # Frozen and outbound components need explicit reconciliation; do not add overlapping amounts.
            if parts['freeze'] or parts['withdrawing']:
                assets[symbol] = {'gap': 'BOT_RESTRICTED_COMPONENTS'}
                continue
            quantity = parts['free'] + parts['locked']
            assets[symbol] = {'quantity': ledger.num(quantity), 'locked': ledger.num(parts['locked'])}
            if body.get('schema') == 'binance-keychain-reads-v1':
                assets[symbol]['free'] = ledger.num(parts['free'])
        if total and all(row.get('quantity') == '0' for row in assets.values()):
            return {**meta, 'gap': 'BOT_DETAIL_MISSING'}
        return {**meta, 'assets': assets}
    except (KeyError, ValueError, TypeError):
        return {**meta, 'gap': 'INVALID_RESPONSE'}


def spot_fee(body, pair):
    """Keep a dated, symmetric rate even when the payment asset is not established."""
    try:
        item = body['queries']['fee.' + pair]
        start, at = item['request_ms'], item['as_of_ms']
        if ('gap' in item or not body['started_ms'] <= start <= at <= body['completed_ms']
                or not ledger.current_spot_fee({'scope': 'MAIN', 'as_of': timestamp(start)}, timestamp(at))
                or not isinstance(item['rows'], list) or len(item['rows']) != 1):
            return None
        row = item['rows'][0]
        discount = row['discount']
        if (row['symbol'] != pair.replace('_', '')
                or any(type(discount[k]) is not bool for k in ('enabledForAccount', 'enabledForSymbol'))):
            return None
        enabled = discount['enabledForAccount'] and discount['enabledForSymbol']
        no_bnb = item.get('no_free_bnb') is True
        if enabled and (discount['discountAsset'] != 'BNB' or not no_bnb):
            return None
        # The same fee is used for entry and exit. Do not silently equate unequal sides.
        components = [row[k] for k in ('standardCommission', 'taxCommission', 'specialCommission')]
        buy, sell = (sum(ledger.dec(c['taker']) + ledger.dec(c[side]) for c in components)
                     for side in ('buyer', 'seller'))
        if buy != sell or buy >= 1:
            return None
        result = {'as_of': timestamp(at), 'scope': 'MAIN', 'source': 'MACOS_KEYCHAIN',
                  'taker_pct': ledger.num(buy * 100)}
        if all('maker' in c for c in components):
            maker = sum(ledger.dec(c['maker']) + ledger.dec(c['buyer']) for c in components)
            if maker < 1:
                result['maker_buy_pct'] = ledger.num(maker * 100)
        if no_bnb:
            result['bnb_available'] = False
        return result
    except (KeyError, TypeError, ValueError):
        return None


def apply(previous, receipt, *, local=None):
    body = receipt['body']
    if local is None:
        validate_origin(receipt)
        origin = {key: body[key] for key in ('run_id', 'attempt', 'commit')}
        origin.update(artifact_sha256=receipt['artifact_sha256'], completed_at=timestamp(body['completed_ms']))
    else:
        origin = local_origin(receipt, **local)
        body = portfolio_body(body)
    if not previous or previous.get('account') != body['account']:
        raise Conflict('the Binance main account identity does not match')
    state = copy.deepcopy(previous)
    if local is not None and 'spot.open' in body.get('queries', {}):
        from . import binance_spot
        binance_spot.apply(state, body, origin)
    for pair in fee_pairs(body):
        fee = spot_fee(body, pair)
        if fee is not None:
            ledger.merge_spot_fee(state, pair.replace('_', ''), fee)
    if 'trading_bots' in body:
        entry = {**bot_wallet(body), 'origin': origin}
        prior = state.get('trading_bots', {})
        if (prior and prior['as_of'] == entry['as_of']
                and {k: v for k, v in prior.items() if k != 'last_verified'} != entry):
            raise Conflict('conflicting bot wallet observations')
        if not prior or utc(entry['as_of']) > utc(prior['as_of']):
            # Keep the last individually observed amounts for omitted or incomplete assets.
            # A partial read must not hide a previous holding or copy it into the current balance.
            last = dict(prior.get('last_verified', {}))
            for symbol, row in prior.get('assets', {}).items():
                if 'quantity' in row:
                    last[symbol] = {**row, 'as_of': prior['as_of'],
                                    'channel': prior['origin'].get('channel', 'GITHUB_MANUAL')}
            last = {a: r for a, r in last.items() if 'quantity' not in entry.get('assets', {}).get(a, {})}
            if last:
                entry['last_verified'] = last
            state['trading_bots'] = entry
    for product in TARGETS:
        target = state if product == 'USD-M' else state.setdefault('coin_futures', {'product': product})
        prior = target.get('readonly_api', {})
        old = prior.get('origin', {})
        if old == origin:
            continue
        if old:
            if (old['run_id'], old['attempt']) == (origin['run_id'], origin['attempt']) and old != origin:
                raise Conflict('changed Binance receipt for the same run')
            if utc(old['completed_at']) > utc(origin['completed_at']):
                continue
            if old['completed_at'] == origin['completed_at'] and old != origin:
                raise Conflict('conflicting Binance API observations')
        result = product_view(body, product)
        # A failed read has its own time. Keep earlier direct positions with their original time.
        positions = result['positions']
        last = prior.get('last_verified')
        if 'gap' not in positions and (not last or utc(positions['as_of']) >= utc(last['as_of'])):
            last = positions
        if last:
            result['last_verified'] = last
        latest = [r['time'] for w in result['history'] for r in w['trades'].get('rows', {}).values()]
        if prior.get('last_trade_at'):
            latest.append(prior['last_trade_at'])
        if latest:
            result['last_trade_at'] = max(latest, key=utc)
        target['readonly_api'] = {**result, 'origin': origin}
    return state


def summary(api, product):
    """Keep only target order terms, counts and coverage. Omit fills and order identifiers."""
    symbol = TARGETS[product]

    def counts(view):
        result = {k: view[k] for k in ('as_of', 'requested_at') if k in view}
        if 'rows' in view:
            result['count'] = len(view['rows'])
            result['target_count'] = sum(row['symbol'] == symbol for row in view['rows'].values())
        if 'gap' in view:
            result['gap'] = view['gap']
        return result

    history = []
    records = {'orders': {}, 'fills': {}}
    for window in api['history']:
        history.append({'from': window['from'], 'until': window['until'],
                        'orders': counts(window['orders']), 'trades': counts(window['trades'])})
        records['orders'].update(window['orders'].get('rows', {}))
        records['fills'].update(window['trades'].get('rows', {}))
    result = {'source': SOURCE, 'symbol': symbol, 'completed_at': api['origin']['completed_at'],
              'last_positions_at': api.get('last_verified', {}).get('as_of'),
              'history': history, 'execution_check': ledger.order_execution_check(records),
              **{name: counts(api[name]) for name in ('positions', 'open', 'conditional')}}
    result['channel'] = api['origin'].get('channel', 'GITHUB_MANUAL')
    for field in ('commission_quote', 'usdt_balance', 'margin_assets', 'account_mode', 'contract_config'):
        if field in api:
            result[field] = api[field]
    result['execution_check']['partial'] = any('gap' in w[k] for w in history for k in ('orders', 'trades'))
    # Historical commission paid, never the account's current tariff. Inverse contracts
    # and fees in another asset cannot use a linear quote-currency denominator.
    if product == 'USD-M' and not any('gap' in window['trades'] for window in history):
        by_side = {}
        for fill in records['fills'].values():
            by_side.setdefault(fill['side'], []).append(fill)
        for side, rows in by_side.items():
            if not all(r['symbol'] == 'BTCUSDT' and r['fee_asset'] == 'USDT' for r in rows):
                continue
            amount = sum(ledger.dec(r['quantity']) * ledger.dec(r['price']) for r in rows)
            paid = sum(ledger.dec(r['fee'], signed=True) for r in rows)
            times = sorted((r['time'] for r in rows), key=utc)
            result.setdefault('observed_fees', {})[side] = {
                'count': len(rows), 'first_at': times[0], 'last_at': times[-1],
                'weighted_bps': ledger.num(round(10000 * paid / amount, 4))}
    for name in ('open', 'conditional'):
        if result[name].get('target_count'):
            orders = result[name]['pending'] = []
            for _, order in sorted(api[name]['rows'].items()):
                if order['symbol'] != symbol:
                    continue
                pending = {key: order[key] for key in ('side', 'leg', 'remaining', 'executed', 'reduceOnly',
                           'closePosition', 'type', 'price', 'trigger_price') if key in order}
                if order.get('child'):
                    child = api['open'].get('rows', {}).get(order['child'])
                    pending['linked_open'] = bool(child and all(child[k] == order[k] for k in ('symbol', 'leg', 'side')))
                elif order.get('triggered'):
                    pending['linked_open'] = False
                orders.append(pending)
    if api.get('last_trade_at'):
        result['last_trade_at'] = api['last_trade_at']
    return result


def reconcile(view, state, product):
    """Do not replace browser history or infer a position from a BTC-only trade list."""
    api = state.get('readonly_api')
    if not api:
        return
    view['readonly_api'] = summary(api, product)
    snapshot = api.get('last_verified', {})
    if product != 'USD-M':
        if snapshot and (not view['positions'] or utc(snapshot['as_of']) > utc(view['positions']['as_of'])):
            view['positions'] = snapshot
        return
    before = view.get('short') or {}
    if snapshot:
        when = snapshot['last_complete_at']
        row = snapshot['rows'].get('BTCUSDT:SHORT')
        observation = {'status': 'PRESENT' if row else 'ABSENT', 'as_of': when, 'source': SOURCE,
                       'quantity': row['quantity'] if row else '0'}
        if row:
            observation['entry_price'] = row['entry_price']
        if not before or utc(when) > utc(before['as_of']):
            view['positions'] = snapshot
            view['short'] = observation
        elif utc(when) == utc(before['as_of']) and any(
                observation.get(key) != before.get(key) for key in ('status', 'entry_price', 'quantity')):
            view['short'] = {'status': 'UNKNOWN', 'source': SOURCE, 'as_of': when, 'gap': 'POSITION_CONFLICT'}
        elif before.get('status') == 'UNKNOWN':
            last = before.get('last_verified')
            if not last or utc(when) > utc(last['as_of']):
                view['short'] = {**before, 'last_verified': observation}
    current = view.get('short')
    last_trade = api.get('last_trade_at')
    if current and current['status'] != 'UNKNOWN' and last_trade:
        # An execution during the REST request can race with its snapshot.
        start = snapshot['requested_at'] if current.get('source') == SOURCE else current['as_of']
        if utc(last_trade) >= utc(start):
            view['short'] = {'status': 'UNKNOWN', 'source': SOURCE, 'as_of': last_trade,
                             'gap': 'LATER_TRADE', 'last_verified': current}
