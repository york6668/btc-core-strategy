"""Account-scoped Binance observations for the personal allocation phase."""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import binance_ledger
from .binance_ledger import MAIN_POSITION_SOURCES
from .codec import Conflict, encode, fingerprint, millis, utc
from .entities import Entities

# The agent account is the credential for this explicitly main-account read.
READS = {'main_spot': ('sub_account.getMainAccountAsset', {'quoteAsset': 'USDT'})}
# Historical snapshots can contain an actual failed page read. Never request it at binding.
WEB_GAPS = {
    'VERIFICATION_REQUIRED': '币安网页要求本人安全验证',
    'LOGIN_REQUIRED': '币安主账户网页需要重新登录',
    'IDENTITY_UNAVAILABLE': '网页未能核对主账户身份',
    'ACCOUNT_MISMATCH': '网页账户与原主账户不符',
    'BROWSER_UNAVAILABLE': '本轮无法使用已登录的桌面浏览器',
    'POSITIONS_INCOMPLETE': '网页未能完整读取合约仓位',
    'IMPORT_FAILED': '本机未确认收到新仓位',
}
OWNER = 'trading/accounts/binance'
BASIS_REVISION = 13
BOT_WALLET = '交易机器人'
STABLECOINS = ('USDC', 'USDT')
STABLE_POOL = 'USDC+USDT'
HALF_CENT_USD = Decimal('0.005')
SPOT_FIELDS = ('free', 'locked', 'freeze', 'withdrawing', 'ipoable')
# Savings book entries in the main spot ledger are denominated in the subscribed asset.
# A similarly named instrument in a derivatives wallet has its own contract and rate.
SPOT_EARN_ASSETS = {f'LD{asset}': asset for asset in ('BTC', 'ETH', 'BNB', 'TRX', 'USDC', 'USDT')}


def number(raw):
    try:
        value = Decimal(str(raw))
    except (ValueError, InvalidOperation):
        raise ValueError('invalid account quantity') from None
    if not value.is_finite():
        raise ValueError('non-finite account quantity')
    text = format(value, 'f')
    return (text.rstrip('0').rstrip('.') if '.' in text else text) if value else '0'


def rows(value):
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError('account scope did not return its list')
    return value


def amounts(row, fields):
    return {key: number(row[key]) for key in fields}


def label(row, key):
    value = row[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError('missing account instrument')
    return value


def read_scope(scope, response):
    if response.get('isError') is True:
        raise ValueError('connector rejected account read')
    raw = response.get('structuredContent')
    if raw is None:
        blocks = response['content']
        if len(blocks) != 1 or blocks[0]['type'] != 'text':
            raise ValueError('missing account result')
        raw = json.loads(blocks[0]['text'])
    if scope != 'main_spot':
        raise ValueError('expected the main account spot scope')
    result, rates, seen = {}, {}, set()
    for row in rows(raw['assetInfoList']):
        name = label(row, 'asset')
        if name in seen:
            raise ValueError('duplicate main spot asset')
        seen.add(name)
        balance = amounts(row, SPOT_FIELDS)
        valuation = amounts(row, ('valuation', 'availableValuation', 'assetToQuoteAssetExchangeRate'))
        priced = Decimal(valuation['assetToQuoteAssetExchangeRate']) > 0
        if priced and name in SPOT_EARN_ASSETS.values():
            rates[name] = valuation['assetToQuoteAssetExchangeRate']
        if any(Decimal(x) for x in balance.values()) or Decimal(valuation['valuation']):
            result[name] = {**balance, 'quote': 'USDT', 'valuation_status': 'PRICED' if priced else 'UNPRICED',
                            'valuation': valuation['valuation'] if priced else None,
                            'available_valuation': valuation['availableValuation'] if priced else None}
    underlying = {SPOT_EARN_ASSETS[a] for a in result if a in SPOT_EARN_ASSETS}
    return {'balances': result, 'underlying_rates_usdt': {a: rates[a] for a in sorted(underlying & rates.keys())}}


def run_reference(db, run, *, require=True):
    from .trading import material
    ref = material(db, run).get('account_snapshot')
    if ref or not require:
        return ref
    config_path = db.settings.get('host_node_config')
    if config_path and json.loads(Path(config_path).read_bytes()).get('binance_account'):
        raise Conflict('read trading.personal through the native host to capture this run account scopes')
    return None


def frozen_btc_mark(market, digest):
    """Use the last completed Binance BTC/USDT spot bar of this frozen public input."""
    dataset = market['datasets'].get('binance_spot_1h', {})
    rows = dataset.get('rows', [])
    if (dataset.get('market') == 'SPOT' and dataset.get('instrument') == 'BTCUSDT'
            and dataset.get('quote_unit') == 'USDT' and rows and rows[-1]['end'] == dataset['requested_end']):
        return {'price_usdt': number(rows[-1]['close']), 'as_of': rows[-1]['end'],
                'source': 'binance_spot_1h', 'market_digest': digest}


def sale_fee_pairs(previous, products, at):
    """Select fee reads for direct units or verified redeemable exposure.

    A prior, signed balance can only select a read. A sale comparison still
    needs current free units, orders, seller fees and an actual bid-side book.
    """
    from .binance_prices import SPOT
    payload = (previous or {}).get('payload', {})
    spot = (payload.get('scopes') or {}).get('main_spot') or {}
    opened = payload.get('account_window_start')
    if (not previous or not previous.get('active') or payload.get('position_owner') != 'MAIN'
            or (previous.get('valid_until') and millis(previous['valid_until']) <= millis(at))
            or not opened or not spot.get('requested_at') or not spot.get('as_of') or not spot.get('receipt_digest')
            or spot.get('tool') != 'BINANCE_API_READONLY' or spot.get('status') != 'CURRENT'
            or spot.get('arguments') != {'scope': 'spot.account'}
            or not millis(opened) <= millis(spot['requested_at']) <= millis(spot['as_of'])
            <= previous['known_ms'] <= millis(at)):
        return set()
    from .trading_portfolio import _non_spot_routes
    result = set()
    balances = (spot.get('view') or {}).get('balances') or {}
    def current(ts):
        return bool(ts and millis(opened) <= millis(ts) <= previous['known_ms'])
    for asset, verified in (spot.get('verified_wallets') or {}).items():
        if (not isinstance(verified, dict) or products.get(asset) != 'SPOT' or asset in STABLECOINS or asset in (spot.get('wallet_gaps') or {})
                or not re.fullmatch('[A-Z0-9]{1,24}', asset)):
            continue
        wallets = verified.get('wallets') or {}
        wallet = wallets.get('现货账户') or {}
        mark = (payload.get('valuation_marks') or {}).get(asset) or {}
        unit = mark.get('currency')
        if (unit not in STABLECOINS or mark.get('source') != SPOT + 'ticker/bookTicker?symbol=' + asset + unit
                or not current(verified.get('as_of')) or not current(mark.get('received_at'))):
            continue
        # A funding plan is useful even before credit to spot. Select only the
        # pair actually marked on this snapshot. This cannot authorize orders,
        # history queries, redemption or sale of these units.
        if '理财账户' in wallets:
            try:
                earn = _non_spot_routes(asset, wallets, payload, balances, current).get('earn') or {}
                if earn.get('collateral_known'):
                    ceiling, qty, price = map(Decimal, (earn['planning_ceiling'], verified['quantity'], mark['price']))
                    if (all(n.is_finite() for n in (ceiling, qty, price))
                            and 0 < ceiling <= qty and ceiling * price >= HALF_CENT_USD):
                        result.add((asset, unit))
            except (InvalidOperation, KeyError, TypeError, ValueError):
                pass
        if asset not in balances or not current(wallet.get('as_of')):
            continue
        try:
            balance = balances[asset]
            free, locked, quantity = (Decimal(balance[k]) for k in ('free', 'locked', 'quantity'))
            available, direct = (Decimal(wallet[k]) for k in ('available', 'quantity'))
            total, price = Decimal(verified['quantity']), Decimal(mark['price'])
            # Ignore positions that round to zero even before trading costs.
            # The later order-size and notional checks use the pair's actual filters.
            if (all(x.is_finite() for x in (free, locked, quantity, available, direct, total, price))
                    and 0 < free == available <= direct == quantity == free + locked <= total
                    and free * price >= HALF_CENT_USD):
                result.add((asset, unit))
        except (InvalidOperation, KeyError, TypeError, ValueError):
            continue
    # A tiny signed timing difference can still identify which commission
    # to read for a hypothetical release. Never use it to approve a sale.
    from datetime import datetime, timezone
    from .trading_quality import _earn_sensitivity
    web = payload.get('web') or {}
    for asset, gap in (spot.get('wallet_gaps') or {}).items():
        if (gap != 'EARN_EXCEEDS_WALLET' or products.get(asset) != 'SPOT'
                or asset in STABLECOINS or not re.fullmatch('[A-Z0-9]{1,24}', asset)):
            continue
        row = (web.get('overview') or {}).get('assets', {}).get(asset)
        if not row:
            continue
        try:
            view = {'account_window_start': opened, 'valuation_marks': payload.get('valuation_marks'),
                    'risk_account': {'cost_account': payload.get('cost_account') or {}},
                    'holdings': {asset: binance_ledger.portfolio_holding(asset, row, spot)}}
            sample = _earn_sensitivity(view, payload, asset, datetime.fromtimestamp(previous['known_ms'] / 1000, timezone.utc))
            if not sample:
                continue
            wallets = {'理财账户': {'quantity': sample['wallet_units'], 'as_of': sample['wallet_at']}}
            plan = _non_spot_routes(asset, wallets, payload, balances, current).get('earn') or {}
            if plan.get('collateral_known') and Decimal(plan['planning_ceiling']) * Decimal(sample['reference_usd']) >= HALF_CENT_USD:
                result.add((asset, 'USDT'))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
    return result


def spot_fees_refresh(web, policies, products, at, *, conversion_pair=None, sales=()):
    """Fee queries only. Never extend the scope of order or trade history from a holding."""
    fees = web.get('spot_fees', {})
    pairs = set()
    for policy in policies.values():
        if policy['kind'] != 'TOPUP' or policy['inputs'].get('opportunity_basis') != 'DISCOUNT_RECOVERY':
            continue
        for basket in policy['baskets'].values():
            unit = basket['currency']
            if unit not in STABLECOINS:
                continue
            for asset in basket['weights']:
                if products.get(asset) == 'SPOT':
                    pairs.add((asset, unit))
    if conversion_pair:
        pairs.add(conversion_pair)
    core = pairs.copy()
    pairs.update(sales)
    missing = [f'{asset}_{unit}' for asset, unit in sorted(pairs, key=lambda p: (p != conversion_pair, p not in core, p))
               if not binance_ledger.current_spot_fee(fees.get(asset + unit), at)]
    uncertain = [f'{asset}_{unit}' for asset, unit in sorted(pairs)
                 if binance_ledger.current_spot_fee(fees.get(asset + unit), at)
                 and not binance_ledger.received_fee_known(fees[asset + unit])]
    return {'next': 'LIMITED' if missing or uncertain else 'READY' if pairs else 'NOT_TRACKED',
            'pairs': missing, 'unverified_fee_asset': uncertain}


def _bot_trade_checks(history, previous, selected, gaps, trades, *, activity=None):
    """Match changes in the bot slice only. A balance never establishes a fill or spendable cash."""
    account = (previous or {}).get('payload', {})
    prior = account.get('trading_bots_refresh', {}) if account.get('position_owner') == 'MAIN' else {}
    last = {**prior.get('last_observations', {}), **prior.get('observations', {})}
    result = {}
    if gaps.keys() & last.keys():
        result['last_observations'] = {a: last[a] for a in sorted(gaps) if a in last}
    # Carry each open interval across unchanged or unavailable reads. Do not
    # move the deadline forward each hour or net two opposite changes together.
    checks = {(c['asset'], c['from'], c['through']): dict(c) for c in prior.get('trade_checks', ())
              if c['next'] in ('CHECK_BOT_HISTORY', 'CHECK_MOVEMENTS')}
    for asset, current in selected.items():
        old = last.get(asset)
        if not old or millis(old['as_of']) >= millis(current['as_of']):
            continue
        change = Decimal(current['quantity']) - Decimal(old['quantity'])
        if change or trades.get(asset, 0) > millis(old['as_of']):
            checks.setdefault((asset, old['as_of'], current['as_of']),
                              {'asset': asset, 'from': old['as_of'], 'through': current['as_of'],
                               'quantity_change': number(change), 'next': 'CHECK_BOT_HISTORY'})
    if not checks:
        return result
    from .binance_costs import movements
    effects = transfers = None
    activity = activity or {}
    for check in checks.values():
        left, right = millis(check['from']), millis(check['through'])
        if not any(millis(a) <= left and right <= millis(b) for a, b in history.get('windows', ())):
            continue
        if effects is None:
            effects, _ = movements({'bot_trades': history}, stock_rows=[])
            # An internal transfer moves this wallet, but is neither a fill nor a change in total cost.
            # Never add the statement's Transaction rows again on top of the bot fills.
            transfers = {}
            for row in activity.get('records', {}).values():
                if row['wallet'] == 'Strategy' and (row['operation'].startswith('Transfer Between ')
                                                    or row['operation'] == 'Inter-Wallet Transfer'):
                    transfers.setdefault(row['asset'], []).append((row['time'], Decimal(row['delta'])))
        asset = check['asset']
        net = moved = Decimal(0)
        for field in ('reason', 'net_traded', 'net_transferred', 'unexplained'):
            check.pop(field, None)
        events = [(when, quantity, False) for when, quantity, _, _ in effects.get(asset, ())]
        events.extend((when, quantity, True) for when, quantity in transfers.get(asset, ()))
        for when, quantity, transfer in events:
            start = millis(when)
            # Exported events have second precision, whereas the wallet observations have milliseconds.
            if start <= left <= start + 999 or start <= right <= start + 999:
                check.update(next='CHECK_MOVEMENTS', reason='OBSERVATION_OVERLAP')
                break
            if left < start < right:
                if transfer:
                    moved += quantity
                else:
                    net += quantity
        else:
            residual = Decimal(check['quantity_change']) - net - moved
            check.update(next='CHECK_MOVEMENTS' if residual else 'MATCHED',
                         net_traded=number(net), unexplained=number(residual))
            if moved:
                check['net_transferred'] = number(moved)
                if not any(millis(a) <= left and right <= millis(b) for a, b in activity.get('windows', ())):
                    check.update(next='CHECK_MOVEMENTS', reason='TRANSFER_WINDOW_INCOMPLETE')
    result['trade_checks'] = list(checks.values())
    return result


def trading_bots_refresh(ledger, material, at, *, previous=None):
    """The account's futures clock says nothing about the trading-bot wallet."""
    opened = millis(material['market_review']['assessed_at'])
    end = millis(at)
    api = binance_ledger.trading_bots_view(ledger) or {}
    from .binance_portfolio import FUTURES_READER
    origin = ledger.get('readonly_api', {}).get('origin', {})
    futures_only = (origin.get('collector_sha256') == FUTURES_READER and
                    opened <= millis(origin['completed_at']) <= end)
    overview = ledger.get('overview') or {}
    rows = overview.get('assets', {})
    underlying = (material.get('bstocks') or {}).get('underlyings', {})
    instruments = set(underlying)
    instruments.update(a for a, r in rows.items() if 'bstocks' in r.get('name', '').lower())
    # Membership comes from the configured public basket even on the first
    # sync. A missing wallet row for a configured token is not evidence of zero.
    tracked = set(underlying) | {a for a in instruments if BOT_WALLET in rows.get(a, {}).get('wallets', {})
                                or a in api.get('assets', {}) or a in api.get('last_verified', {})}
    # A transaction can race with the wallet request. History does not itself prove the balance.
    trades = {}
    history = ledger.get('finance', {}).get('bot_trades', {})
    for row in history.get('records', {}).values():
        for asset in instruments.intersection((row['asset'], row['unit'], row['fee_asset'])):
            tracked.add(asset)
            trades[asset] = max(trades.get(asset, 0), millis(row['time']) + 999)
    selected, gaps, fallback = {}, {}, {}
    for asset in sorted(tracked):
        threshold = max(opened, trades.get(asset, 0) + 1)
        entry = api.get('assets', {}).get(asset, {})
        raw = rows.get(asset, {})
        captured = raw.get('as_of')
        page = millis(captured) if captured else 0
        web_known = (threshold <= page <= end and
                     binance_ledger.portfolio_holding(asset, raw, {})['wallets_reconciled_at_web_capture'])
        part = raw.get('wallets', {}).get(BOT_WALLET, {})
        verified = (entry.get('quantity') is not None and
                    threshold <= millis(api['requested_at']) <= millis(api['as_of']) <= end)
        if verified and web_known and page >= millis(api['requested_at']):
            tolerance = Decimal(part.get('quantity_quantum') or '0') / 2
            if abs(Decimal(part.get('quantity', '0')) - Decimal(entry['quantity'])) > tolerance:
                if page <= millis(api['as_of']):
                    gaps[asset] = 'BOT_WALLET_CONFLICT'
                    continue
                # A later changed balance invalidates the old observation for this asset only.
                verified = False
                fallback[asset] = 'NEWER_WEB_BALANCE'
        if verified:
            selected[asset] = {'source': api['channel'], 'as_of': api['as_of'], **entry}
            continue
        reason = ('FUTURES_ONLY_READER' if futures_only else entry.get('gap') or api.get('gap')
                  or ('BOT_OBSERVATION_EXPIRED' if entry else 'BOT_DETAIL_MISSING'))
        if web_known:
            selected[asset] = {'source': 'BINANCE_WEB', 'as_of': captured, 'quantity': part.get('quantity', '0')}
            fallback.setdefault(asset, reason)
        else:
            gaps[asset] = reason
    from .binance_costs import products
    from .binance_spot import signed_inventory
    kinds = products(ledger)
    current = {}
    main = ledger.get('main_api') or {}
    if (main.get('origin', {}).get('channel') == 'MACOS_KEYCHAIN'
            and main.get('wallets', {}).get('as_of') == api.get('as_of')
            and api.get('requested_at') and opened <= millis(api['requested_at']) <= millis(api['as_of']) <= end):
        current = signed_inventory(ledger)['assets']
    # A confirmed US share and the bStock carry related risk, but separate
    # prices, settlement units and ownership. Never use one as a price proxy.
    related = {a: ref['symbol'] for a, ref in underlying.items() if ref['market'] == 'US'
               and kinds.get(ref['symbol']) == 'EQUITY'
               and Decimal(current.get(ref['symbol'], rows.get(ref['symbol'], {})).get('quantity', '0')) > 0}
    return {'next': 'LIMITED' if gaps else 'READY' if selected else 'NOT_TRACKED',
            'observations': selected, 'gaps': gaps, 'web_fallback': fallback,
            **_bot_trade_checks(history, previous, selected, gaps, trades,
                                activity=ledger.get('finance', {}).get('account_activity')),
            'overview_as_of': overview.get('as_of'),
            'related_stocks': related}


def trading_bots_holdings(web, spot, check, previous=None):
    """Use each bStock once. Replace the bot and native slices, never the whole wallet by addition."""
    result = {}
    rows = web.get('overview', {}).get('assets', {})
    for asset in sorted(set(check['observations']) | set(check['gaps'])):
        observed = check['observations'].get(asset, {})
        if observed.get('source') == 'BINANCE_WEB':
            continue  # portfolio_holding already consumes the confirmed aggregate.
        row = rows.get(asset) or {}
        old = binance_ledger.portfolio_holding(asset, row, {}) if row else {}
        part = spot.get('view', {}).get('balances', {}).get(asset, {})
        gap = check['gaps'].get(asset)
        direct = spot.get('verified_wallets', {}).get(asset)
        if (not gap and direct and observed.get('source') == 'MACOS_KEYCHAIN'
                and direct['as_of'] == observed['as_of']
                and direct['wallets'].get(BOT_WALLET, {}).get('quantity') == observed['quantity']
                and (not row or millis(row['as_of']) <= millis(observed['as_of']))):
            result[asset] = binance_ledger.portfolio_holding(asset, row, spot)
            continue
        if not gap and (spot.get('status') != 'CURRENT' or
                        any(Decimal(part.get(k, '0')) for k in ('freeze', 'withdrawing', 'ipoable'))):
            gap = 'MAIN_SPOT_COMPONENT_INCOMPLETE'
        if not gap and row and (not old['wallets_reconciled_at_web_capture']
                                or set(row['wallets']) - {BOT_WALLET, '现货账户'}):
            gap = 'OTHER_WALLET_REQUIRES_RECONCILIATION'
        if gap:
            components = {BOT_WALLET: observed} if observed else {}
            if spot.get('status') == 'CURRENT' and part:
                components['现货账户'] = {'as_of': spot['as_of'],
                                          'quantity': number(Decimal(part['free']) + Decimal(part['locked']))}
            api = web.get('trading_bots', {})
            last = api.get('last_verified', {}).get(asset)
            if not last and 'quantity' in api.get('assets', {}).get(asset, {}):
                last = {**api['assets'][asset], 'as_of': api['as_of'], 'channel': api['channel']}
            prior = (previous or {}).get(asset, {})
            if (prior.get('last_verified_quantity') is not None and prior.get('as_of')
                    and (not old or millis(prior['as_of']) > millis(old['as_of']))):
                old = {k: prior[k] for k in ('as_of', 'last_verified_quantity', 'wallets')}
            result[asset] = {**old, 'quantity': None, 'status': 'UNKNOWN', 'gap': gap,
                             'current_components': components, 'wallets': old.get('wallets', {}),
                             'quantity_basis': 'BOT_WALLET_REQUIRES_RECONCILIATION'}
            if last:
                result[asset]['last_verified_bot'] = last
            continue
        native = Decimal(part.get('free', '0')) + Decimal(part.get('locked', '0'))
        quantity = number(Decimal(observed['quantity']) + native)
        wallets = {BOT_WALLET: observed, '现货账户': {'quantity': number(native), 'as_of': spot['as_of'],
                                                  'available': part.get('free', '0')}}
        result[asset] = {'quantity': quantity, 'quantity_basis': 'MAIN_BOTS_AND_SPOT',
                         'as_of': min(observed['as_of'], spot['as_of'], key=millis),
                         'status': 'NONZERO' if Decimal(quantity) else 'ZERO_IN_SCOPE',
                         'source': 'BINANCE_API_READONLY', 'wallets': wallets,
                         'last_verified_quantity': quantity, 'mixed_times': observed['as_of'] != spot['as_of'],
                         'web_quantity': row.get('quantity'), 'valuation_as_of': row.get('as_of')}
    return result


def account_refresh(web, run, material, policies, products):
    """Request the current main scopes after market freeze, including non-expired fee pairs' orders."""
    from . import binance_spot
    payload = (web or {}).get('payload', {})
    opened = material['market_review']['assessed_at']
    main = binance_spot.spot_scope(payload, run['ref'], opened, run['known_at'])
    pairs = spot_fees_refresh({}, policies, products, run['known_at'])['pairs']
    result = {'next': 'READ_MAIN_API', 'history_pairs': pairs[:14], 'days': 1}
    follow = binance_spot.follow_pair(payload, pairs)
    if follow:
        result['recent_pair'] = follow
    api = payload.get('main_api', {})
    if not main:
        origin = api.get('origin') or {}
        spot = api.get('spot.account') or {}
        if (origin.get('binding') == fingerprint(run['ref'].encode()) and native_blocked(spot.get('gap'))
                and spot.get('requested_at') and opened
                and millis(opened) <= millis(spot['requested_at']) <= millis(origin['completed_at']) <= millis(run['known_at'])):
            # A successful overall receipt cannot override a refusal for this particular endpoint.
            result['spot_blocked'] = spot['gap']
        orders = binance_spot.current_orders(payload, run['ref'], opened, run['known_at'])
        if orders:
            result['spot_open'] = binance_spot.scope_status(orders)
        # Cover a longer outage only when the capped request can span all active pairs.
        previous = api.get('origin', {}).get('completed_at')
        if previous and pairs:
            gap = max(0, millis(run['known_at']) - millis(previous))
            result['days'] = max(1, min(7, 14 // len(pairs), 1 + gap // binance_spot.DAY))
        return result
    gaps = {k: api[k]['gap'] for k in (*binance_spot.SCOPES, 'wallets') if 'gap' in api[k]}
    for row in api['history']:
        if row.get('gap'):
            gaps[row['scope'] + '.' + row['pair']] = row['gap']
    for pair in pairs:
        if not any(r['pair'] == pair.replace('_', '') for r in api['history']):
            gaps['history.' + pair] = 'NOT_QUERIED'
    return {**result, 'next': 'CHECK_MISSING_SCOPE' if gaps else 'READY', 'gaps': gaps,
            'spot_ref': {'tool': binance_spot.SPOT_TOOL, 'version': web['version'],
                         'receipt_digest': main['receipt_digest']}, 'as_of': main['as_of']}


def _account_sources(db, run, material, *, preview=False):
    """Read the same original main-spot evidence at preview and at binding."""
    bridge = Path(db.settings.get('native_facts_dir', '/run/btc/facts'))
    path = bridge / 'accounts' / (fingerprint(run['ref'].encode()) + '.json')
    if preview and not path.exists():
        try:
            receipt = json.loads(path.with_suffix('.spot').read_bytes())
        except FileNotFoundError:
            if not path.exists():
                return None
            receipt = json.loads(path.read_bytes())
    else:
        # A completed capture takes precedence if interruption left both files.
        receipt = json.loads(path.read_bytes())
    if (receipt['run'] != run['ref'] or receipt['release'] != run['method_version']
            or receipt['scopes'].keys() != READS.keys()):
        raise Conflict('account receipt does not match this original run and its scopes')
    objects = Entities(db)
    previous = objects.get('FACT_PROJECTION', OWNER)
    prior = previous['payload']['scopes'] if previous else {}
    scopes = {}
    for name, (endpoint, arguments) in READS.items():
        item = receipt['scopes'][name]
        if name == 'main_spot' and item.get('tool') == 'BINANCE_API_READONLY':
            from . import binance_spot
            if (set(item) != {'tool', 'version', 'receipt_digest'} or type(item['version']) is not int
                    or item['version'] <= 0):
                raise Conflict('expected a versioned main-account reference')
            record = objects.get('FACT_PROJECTION', binance_ledger.OWNER, version=item['version'])
            native = binance_spot.spot_scope((record or {}).get('payload', {}), run['ref'],
                                             material['market_review']['assessed_at'], run['known_at'])
            if (not native or native['receipt_digest'] != item['receipt_digest']
                    or record['known_ms'] > millis(run['known_at'])):
                raise Conflict('the signed spot reference is not from this run')
            scopes[name] = {**native, 'source_version': item['version']}
            continue
        if (item.get('tool') != endpoint or item.get('arguments') != arguments or
                not millis(material['market_review']['assessed_at']) <= millis(item['requested_at']) <= millis(item['as_of']) <= millis(run['known_at'])):
            raise Conflict('account source or time does not match the frozen run')
        if item['status'] == 'CURRENT' and isinstance((item.get('view') or {}).get('balances'), dict):
            scopes[name] = item
        elif item['status'] == 'UNAVAILABLE':
            old = prior.get(name, {})
            last = {k: old[k] for k in ('as_of', 'view', 'quantity_changes') if k in old} if old.get('status') == 'CURRENT' else old.get('last_success')
            scopes[name] = {**item, 'last_success': last}
        else:
            raise ValueError('invalid scope receipt')
    return receipt, previous, scopes


def _spot_changes(web, spot, previous, *, opened, at, db=None):
    from .binance_spot import SPOT_TOOL
    prior = (previous or {}).get('payload', {}).get('scopes', {}).get('main_spot', {})
    overview = web.get('overview') or {}
    api = web.get('main_api') or {}
    wallets = api.get('wallets') or {}
    missing_at = None
    if (spot.get('tool') == SPOT_TOOL and spot.get('status') == 'CURRENT'
            and (api.get('scopes') or {}).get('spot.account', {}).get('as_of') == spot.get('as_of')
            and wallets.get('rows') and not wallets.get('gap') and wallets.get('requested_at')
            and wallets.get('as_of') and api.get('completed_at')
            and millis(opened) <= millis(spot['as_of']) <= millis(wallets['requested_at'])
            <= millis(wallets['as_of']) <= millis(api['completed_at']) <= millis(at)):
        missing_at = wallets['as_of']
        # The immediately preceding projection may record the gap but predate
        # propagation to quantity_changes. Recover the last signed reading
        # without relabelling it as the current balance or changing either record.
        legacy = {a for a, gap in spot.get('wallet_gaps', {}).items()
                  if gap == 'WALLET_BALANCE_MISSING' and prior.get('wallet_gaps', {}).get(a) == gap
                  and a not in prior.get('quantity_changes', {}) and a not in prior.get('verified_wallets', {})}
        version = (previous or {}).get('version', 0)
        if legacy and db is not None and version > 1:
            older = Entities(db).get('FACT_PROJECTION', OWNER, version=version - 1)
            old = (older or {}).get('payload', {}).get('scopes', {}).get('main_spot', {})
            if old.get('tool') == SPOT_TOOL and old.get('status') == 'CURRENT' and old.get('receipt_digest'):
                recovered = {a: r for a, r in old.get('verified_wallets', {}).items()
                             if a in legacy and millis(r['as_of']) < millis(prior['as_of'])}
                prior = {**prior, 'verified_wallets': {**prior.get('verified_wallets', {}), **recovered}}
    return binance_ledger.component_changes(overview, spot, prior, missing_at=missing_at)


def _earn_increment(unit, web, spot, previous, src, opened):
    """An asynchronous, positive difference can bound spending, never prove an exact total."""
    from .binance_spot import SPOT_TOOL
    prior = (previous or {}).get('payload', {})
    before = prior.get('scopes', {}).get('main_spot', {})
    api = web.get('main_api', {})
    wallets, flex = api.get('wallets', {}), api.get('flexible', {})
    old = prior.get('web', {}).get('main_api', {}).get('wallets', {})
    backing = src.get('earn_backing', {})
    if (unit not in STABLECOINS or spot.get('tool') != SPOT_TOOL or before.get('tool') != SPOT_TOOL
            or before.get('status') != 'CURRENT' or spot.get('status') != 'CURRENT'
            or api.get('scopes', {}).get('spot.account', {}).get('as_of') != spot.get('as_of')
            or any(r.get('gap') or not r.get('rows') or not r.get('as_of') for r in (wallets, old, flex))
            or not flex.get('requested_at') or not wallets.get('requested_at')
            or not (millis(old['as_of']) < millis(opened) <= millis(spot['as_of'])
                    <= millis(wallets['requested_at']) <= millis(wallets['as_of'])
                    <= millis(flex['requested_at']) <= millis(flex['as_of']))
            or src.get('included') is None or src.get('gap') not in (None, 'RECONCILE_EARN_SHARES')
            or src.get('spot_recheck') or src.get('funding_recheck') or src.get('unpaired_earn')
            or backing.get('source') != 'SIGNED_WALLETS' or backing.get('as_of') != wallets['as_of']):
        return None
    # Compare signed wallet slices, not changes from an older overview. A credit
    # to spot cannot conceal a withdrawal, a new lock or a reduction elsewhere.
    for code in (unit, 'LD' + unit):
        now = spot['view']['balances'].get(code, {})
        was = before['view']['balances'].get(code, {})
        if (Decimal(now.get('free', '0')) < Decimal(was.get('free', '0'))
                or any(Decimal(now.get(k, '0')) != Decimal(was.get(k, '0')) for k in SPOT_FIELDS[1:])):
            return None
    for name in old['rows'].keys() | wallets['rows'].keys():
        left, right = old['rows'].get(name, {}), wallets['rows'].get(name, {})
        if any((r.get('active') or Decimal(r.get('btc_equivalent', '0'))) and
               (r.get('gap') or 'assets' not in r) for r in (left, right)):
            return None
        def amount(r):
            return Decimal(r.get('assets', {}).get(unit, {}).get('quantity', '0'))
        if amount(right) < amount(left):
            return None
    plans = [r for r in flex['rows'].values() if r['asset'] == unit]
    if not plans or any(not r.get('can_redeem') or r.get('collateral') is None
                        or Decimal(r['collateral']) or Decimal(r['planning_limit']) != Decimal(r['quantity'])
                        for r in plans):
        return None
    limit = Decimal(backing['limit'])
    claim = sum(Decimal(r['quantity']) for r in plans)
    cert = spot['view']['balances'].get('LD' + unit, {})
    if (not 0 < limit < claim or Decimal(src.get('redeemable') or 0) > limit
            or Decimal(cert.get('free', '0')) > limit or any(Decimal(cert.get(k, '0')) for k in SPOT_FIELDS[1:])):
        return None
    return {'wallet_as_of': wallets['as_of'], 'flexible_as_of': flex['as_of'],
            'unverified_increase': number(claim - limit)}


def spot_totals_refresh(db, run, material, web, bots):
    """Only a newer aggregate can settle a changed component of an older total."""
    sources = _account_sources(db, run, material, preview=True)
    if not sources:
        return {'next': 'READ_MAIN_SPOT', 'gaps': {}}
    receipt, previous, scopes = sources
    spot = scopes['main_spot']
    overview = web.get('overview', {})
    from .binance_spot import SPOT_TOOL, components
    wallet_gaps = {}
    if spot.get('tool') == SPOT_TOOL:
        spot['verified_wallets'] = components(
            web, spot, gaps=wallet_gaps, opened=material['market_review']['assessed_at'], at=run['known_at'])
        if wallet_gaps:
            spot['wallet_gaps'] = wallet_gaps
    spot['quantity_changes'] = _spot_changes(web, spot, previous, opened=material['market_review']['assessed_at'],
                                              at=run['known_at'], db=db)
    current = spot if spot.get('view') else spot.get('last_success') or {}
    gaps = {}
    cut = ((web.get('main_api') or {}).get('wallets') or {}).get('as_of') or spot['as_of']
    if wallet_gaps and not (overview.get('complete') and overview.get('unfiltered')
                            and millis(overview['as_of']) >= millis(cut)):
        gaps.update({key: {'reason': reason, 'changed_as_of': cut} for key, reason in wallet_gaps.items()})
    # Directly covered bot and spot components already have their own reconciliation.
    tracked = bots.get('observations', {}).keys() | bots.get('gaps', {}).keys()
    for asset, row in overview.get('assets', {}).items():
        if asset in tracked:
            continue
        holding = binance_ledger.portfolio_holding(asset, row, current)
        if holding['quantity_changed_since_valuation'] and holding['quantity_basis'] != 'VERIFIED_WALLETS':
            item = gaps.setdefault(asset, {'reason': 'WALLET_CHANGE_REQUIRES_RECONCILIATION',
                                           'changed_as_of': (holding.get('component_change') or current)['as_of']})
            item['total_as_of'] = row['as_of']
    if spot['status'] != 'CURRENT' and not (overview.get('complete') and overview.get('unfiltered')
                                            and millis(overview['as_of']) >= millis(spot['as_of'])):
        # A dated wallet total cannot establish spendable spot cash.
        return {'next': 'LIMITED', 'gaps': gaps, 'reason': 'MAIN_SPOT_UNAVAILABLE',
                'main_spot': spot['status'], 'as_of': spot['as_of'], 'local_check': receipt.get('local_check')}
    sources, _ = cash_observation({'scopes': scopes, 'web': web,
                                   'account_window_start': material['market_review']['assessed_at']})
    for unit, item in gaps.items():
        if item['reason'] == 'EARN_EXCEEDS_WALLET' and unit in sources:
            increase = _earn_increment(unit, web, spot, previous, sources[unit], material['market_review']['assessed_at'])
            if increase:
                item['earn_increment'] = increase
    verify = [u for u, row in sources.items() if row.get('gap') == 'VERIFY_REDEMPTION_AND_CREDIT_TIME']
    differences = [u for u, row in sources.items() if row.get('gap') == 'RECONCILE_EARN_SHARES']
    for unit in differences:
        if sources[unit].get('check_earn_wallet') and unit not in gaps:
            gaps[unit] = {'reason': 'RECONCILE_EARN_SHARES', 'total_as_of': overview.get('assets', {}).get(unit, {}).get('as_of'),
                          'changed_as_of': sources[unit]['earn_as_of']}
    return {'next': 'LIMITED' if gaps else 'READY', 'gaps': gaps,
            'funding_next': 'LIMITED' if verify else 'CHECK_TRANSFER' if any(
                s.get('gap') == 'PENDING_CREDIT' or s.get('spot_recheck') or s.get('funding_recheck')
                for s in sources.values()) else (
                    'RECONCILE_EARN_SHARES' if differences else 'USE_VERIFIED_COMPONENTS'),
            'main_spot': spot['status'], 'as_of': spot['as_of'], 'cash_sources': sources,
            'local_check': receipt.get('local_check'),
            'verify_flexible': verify, 'reconcile_flexible': differences}


def _cash_floor(db, run, material, scope, market, web):
    """Prove a positive-only increment cannot change payment or size, without binding the account."""
    from . import trading, trading_entry, trading_proportional, trading_recovery
    from .binance_costs import products
    from .binance_spot import merge_payments
    _, _, scopes = _account_sources(db, run, material, preview=True)
    spot = scopes['main_spot']
    if spot.get('status') != 'CURRENT' or (web.get('main_api') and spot.get('tool') != 'BINANCE_API_READONLY'):
        return None
    # The preview and final calculation must see the same wallet components and fills.
    from .binance_spot import SPOT_TOOL, components
    if spot.get('tool') == SPOT_TOOL:
        spot['verified_wallets'] = components(
            web, spot, gaps={}, opened=material['market_review']['assessed_at'], at=run['known_at'])
    ledger = dict(web)
    if ledger.get('main_api') and (spot.get('tool') == SPOT_TOOL or 'spot_open' not in ledger):
        merge_payments(ledger)
    payload = {'web': ledger, 'scopes': scopes, 'account_window_start': material['market_review']['assessed_at']}
    policies = [p for p in scope.values() if p['kind'] == 'TOPUP']
    if len(policies) != 1 or policies[0]['inputs'].get('opportunity_basis') != 'DISCOUNT_RECOVERY':
        return None
    baskets = policies[0]['baskets']
    if not baskets or any(not scope.get(k, {}).get('day_of_month') for k in baskets):
        return None
    funds = trading.reserved_funds(db, scope, baskets, payload, run['known_at'])
    schedule = funds['scheduled_dates']
    pool = funds['pool']
    if pool.get('hold_gaps'):
        return None
    cash, _ = trading_proportional.capital(funds, {}, run['known_at'])
    # A missing mandatory leg independently excludes this basket from funded entry.
    # A policy price, a previous order or a mark is never a new executable quote.
    terms = market['payload']['result'].get('valuations', {})
    if not terms:
        return None
    instruments = products(web)
    closed = not trading_entry.equity_hours(run['known_at'])
    open_baskets = []
    for name, basket in baskets.items():
        if (trading_proportional.value_gaps(terms, basket, run['known_at'])
                or trading_recovery.impaired_assets(terms, basket['weights'])):
            continue
        if any(all(trading_recovery.missing_risk_value(v, asset, run['known_at'])
                   for v in terms.values() if (v.get('holding_estimate') or {}).get('asset') == asset
                   and not trading_entry.expired_value(v['holding_estimate'], run['known_at']))
               for asset in basket['weights']):
            continue
        if closed and any(instruments.get(a) == 'EQUITY' for a in basket['weights']):
            continue
        open_baskets.append(name)
    return verified_floor(funds, cash, schedule, open_baskets)


def reserve_coverage(funds, dates):
    """Only a full policy schedule can release capacity for supplemental buys."""
    pool = funds['pool']
    if not dates:
        return False
    if 'reserve_periods' not in pool:
        # Reproduce the original requirement only for pre-agreement evidence.
        return len(dates) >= 2
    schedule = funds.get('scheduled_dates') or {}
    coverage = pool.get('reserve_calendar')
    if not coverage or coverage != {unit: len(days) for unit, days in schedule.items()}:
        return False
    totals = {}
    for unit, days in schedule.items():
        if unit not in STABLECOINS:
            return False
        for day, value in days.items():
            totals[day] = totals.get(day, Decimal(0)) + Decimal(value)
    return (len(dates) == len(totals)
            and totals == {r['date']: Decimal(r['contribution']) for r in dates})


def verified_floor(funds, cash, schedule, open_baskets):
    """No cent threshold. A lower bound needs a proof for all affected dates and currencies."""
    sources = funds['cash_sources']
    if (cash.get('base') is None or not schedule or schedule != funds.get('scheduled_dates', schedule)
            or not reserve_coverage(funds, cash.get('after_contributions'))
            or any(Decimal(row['balance']) < 0 for row in cash['after_contributions'])
            or any(src.get('funding_recheck') or src.get('spot_recheck') or src.get('gap') == 'PENDING_CREDIT'
                   for src in sources.values())):
        return None
    by_unit = {}
    outstanding = funds['pool'].get('holds_by_currency', {})
    for unit in schedule.keys() | outstanding.keys():
        included = sources.get(unit, {}).get('included')
        dates = schedule.get(unit, {})
        if included is None or ('reserve_periods' not in funds['pool'] and dates and len(dates) < 2):
            return None
        # Deliberately ignore unconfirmed conversions, future income and disputed releases.
        required = (sum(map(Decimal, dates.values()), Decimal(0))
                    + Decimal(outstanding.get(unit, 0)))
        if Decimal(included) < required:
            return None
        by_unit[unit] = number(Decimal(included) - required)
    # Before the size comparison, a discretionary percentage can still land on
    # another lot or fee tier. Never extrapolate from last round's order size.
    if open_baskets:
        return None
    return {'reason': 'RESERVES_COVERED_NO_FUNDABLE_BASKET', 'after_reserves': by_unit,
            'remaining_by_date': schedule}


def native_blocked(status):
    return status in ('ACCOUNT_MISMATCH', 'IDENTITY_CHANGED', 'IDENTITY_UNAVAILABLE', 'READ_ONLY_NOT_VERIFIED',
                      'CANCELLED', 'KEYCHAIN_LOCKED', 'KEYCHAIN_UNAVAILABLE', 'INVALID_CREDENTIAL',
                      'READER_ACCESS_REQUIRED', 'READER_CHECK_FAILED',
                      'HTTP_401', 'HTTP_403', 'BINANCE_-2014', 'BINANCE_-2015', 'UNSAFE_PATH')


def evidence_checks(main, totals, futures, bots, fees, *, pinned=False, floor=None):
    """Separate pending native work from missing evidence. A gap never schedules a browser read."""
    checks = {}
    status = main.get('spot_blocked') or totals.get('local_check') or futures.get('local_check')
    preview = totals.get('next') != 'READ_MAIN_SPOT'
    signed = bool(main.get('spot_ref'))
    def check(name, action, reason, affects, missing=None):
        item = {'next': action, 'reason': reason, 'affects': affects}
        if missing:
            item['missing'] = missing
        checks[name] = item

    if pinned:
        check('account', 'USE', 'PINNED', 'ORIGINAL_SNAPSHOT')
        return checks
    if status == 'IMPORT_UNCONFIRMED' and not signed:
        check('account', 'RECONCILE', status, 'ORIGINAL_IMPORT')
        return checks
    if main.get('spot_blocked') and not preview:
        check('account', 'READ_NATIVE', 'RECORD_SPOT_LIMIT', 'SPOT_PREVIEW', ['main_spot'])
        return checks
    if native_blocked(status) and not main.get('spot_blocked'):
        identity = status in ('ACCOUNT_MISMATCH', 'IDENTITY_CHANGED', 'IDENTITY_UNAVAILABLE', 'READ_ONLY_NOT_VERIFIED')
        check('account', 'RECONCILE' if identity else 'LIMITED', status, 'MAIN_ACCOUNT')
        return checks
    if not preview:
        if not signed and not status and main.get('next') == 'READ_MAIN_API':
            check('account', 'READ_NATIVE', 'READ_MAIN_API', 'MAIN_ACCOUNT')
        else:
            check('account', 'READ_NATIVE', 'READ_MAIN_SPOT', 'SPOT_PREVIEW')
        return checks

    check('account', 'USE' if signed or totals.get('main_spot') == 'CURRENT' else 'LIMITED',
          'SIGNED_RECEIPT' if signed else totals.get('main_spot') or 'UNAVAILABLE', 'SPOT_CASH')
    for key, reason in main.get('gaps', {}).items():
        check('main.' + key, 'LIMITED', reason, 'SCOPED_ACCOUNT_HISTORY', [key])
    for asset, reason in bots.get('gaps', {}).items():
        check('bot.' + asset, 'RECONCILE' if reason == 'BOT_WALLET_CONFLICT' else 'LIMITED',
              reason, 'HOLDING', [asset])
    for row in bots.get('trade_checks', ()):
        if row['next'] == 'MATCHED':
            continue
        key = 'bot_history.' + row['asset'] + '.' + row['from'] + '.' + row['through']
        check(key, 'LIMITED' if row['next'] == 'CHECK_BOT_HISTORY' else 'RECONCILE',
              row.get('reason', row['next']), 'COST', [row['asset'], row['from'], row['through']])
    for pair in fees.get('pairs', ()):
        check('fee.' + pair, 'LIMITED', 'FEE_UNAVAILABLE', 'EXECUTABLE_COST', [pair])
    for pair in fees.get('unverified_fee_asset', ()):
        check('fee.' + pair, 'LIMITED', 'FEE_ASSET_UNCONFIRMED', 'NET_QUANTITY', [pair])
    position_current = (futures.get('coverage') in ('MAIN_API_AS_OF', 'MAIN_WEB_AS_OF', 'MAIN_WEB_CONTINUOUS')
                        and futures.get('confirmed_status') in ('ABSENT', 'PRESENT'))
    if not position_current:
        gap = futures.get('gap') or 'POSITION_UNVERIFIED'
        check('futures', 'RECONCILE' if gap == 'POSITION_CONFLICT' else 'LIMITED',
              gap, 'PROTECTION_SIZE', ['BTCUSDT', 'SHORT'])
    else:
        check('futures', 'USE', 'VERIFIED_POSITION', 'PROTECTION_SIZE')
    for field in ('open', 'conditional'):
        data = (futures.get('readonly_api') or {}).get(field) or {}
        if not orders_verified(data):
            check('futures.' + field, 'LIMITED', data.get('gap') or 'CHECK_PENDING_ORDERS',
                  'PENDING_ORDERS', [field])
    if main.get('spot_blocked'):
        check('account', 'LIMITED', status, 'SPOT_CASH', ['main_spot'])
    if totals.get('reason') == 'MAIN_SPOT_UNAVAILABLE':
        check('overview', 'LIMITED', totals['reason'], 'HOLDING_ONLY', ['main_spot'])
    for asset, item in totals.get('gaps', {}).items():
        if item.get('earn_increment') and signed and floor:
            check('total.' + asset, 'USE_LOWER_BOUND', floor['reason'], 'SETTLEMENT', [asset])
            checks['total.' + asset].update(total_gap=item['reason'], **item['earn_increment'])
        elif item['reason'] != 'RECONCILE_EARN_SHARES':
            check('total.' + asset, 'LIMITED', item['reason'], 'HOLDING', [asset])
    for unit, src in totals.get('cash_sources', {}).items():
        gap = src.get('gap')
        if gap == 'RECONCILE_EARN_SHARES' and src.get('check_earn_wallet'):
            if floor:
                check('earn.' + unit, 'USE_LOWER_BOUND', floor['reason'], 'SETTLEMENT', [unit])
            else:
                check('earn.' + unit, 'LIMITED', gap, 'SETTLEMENT', [unit])
        elif gap == 'VERIFY_REDEMPTION_AND_CREDIT_TIME':
            check('redemption.' + unit, 'USE_LOWER_BOUND' if floor else 'LIMITED',
                  floor['reason'] if floor else gap, 'SETTLEMENT', [unit])
        elif gap and not (gap == 'RECONCILE_EARN_SHARES' and
                          totals.get('gaps', {}).get(unit, {}).get('earn_increment')):
            check('funding.' + unit, 'LIMITED', gap, 'SETTLEMENT', [unit])
    return checks


PREVIEW_CHANGED = 'the wallet preview changed; reconcile only the affected wallet before binding'


def final_checks(checks, receipt):
    """Bind verified components even when the native sources cannot answer every question."""
    if checks['account']['next'] in ('READ_NATIVE', 'RECONCILE'):
        raise Conflict('resolve the original native account read before binding')
    if (native_blocked(checks['account'].get('reason'))
            and receipt.get('scopes', {}).get('main_spot', {}).get('status') == 'CURRENT'):
        raise Conflict('a denied account scope cannot be replaced by another lookup')
    if 'overview_check' in receipt or 'futures_check' in receipt:
        raise ValueError('a browser outcome is not an input to an hourly account snapshot')
    # A product-level disagreement blocks only that fact. Keep its evidence and original reason.
    return {key: ({**item, 'next': 'LIMITED', 'unresolved': True} if item['next'] == 'RECONCILE'
                  else dict(item)) for key, item in checks.items()}


def import_snapshot(db, run, material, *, checks):
    from .trading import material_key, reference
    if material.get('account_snapshot'):
        return material['account_snapshot']
    receipt, previous, scopes = _account_sources(db, run, material)
    objects = Entities(db)
    native_source = scopes['main_spot'].get('tool') == 'BINANCE_API_READONLY'
    payload = {'connector': 'BINANCE_API_READONLY' if native_source else 'Binance Account',
               'position_owner': 'MAIN', 'scopes': scopes,
               'account_window_start': material['market_review']['assessed_at']}
    # account_readiness recomputes these at import using the service's original facts.
    payload['evidence_checks'] = final_checks(checks, receipt)
    if 'local_check' in receipt:
        if not valid_local_check(receipt['local_check']):
            raise ValueError('invalid outcome of local futures check')
        payload['local_check'] = receipt['local_check']
    web = objects.get('FACT_PROJECTION', binance_ledger.OWNER, as_of=run['known_at'])
    if web:
        payload['web_snapshot'] = reference(web)
        payload['web'] = binance_ledger.personal_view(web['payload'])
        api_origin = web['payload'].get('main_api', {}).get('origin', {})
        if web['payload'].get('main_api') and (native_source or 'spot_open' not in web['payload']):
            from .binance_spot import merge_payments
            merge_payments(payload['web'])
        if native_source:
            from .binance_spot import components
            if web['payload'].get('main_api', {}).get('origin', {}).get('run_id') != 'local:' + scopes['main_spot']['receipt_digest']:
                raise Conflict(PREVIEW_CHANGED)
            wallet_gaps = {}
            scopes['main_spot']['verified_wallets'] = components(
                payload['web'], scopes['main_spot'], gaps=wallet_gaps,
                opened=payload['account_window_start'], at=run['known_at'])
            if wallet_gaps:
                scopes['main_spot']['wallet_gaps'] = wallet_gaps
        elif api_origin.get('binding') != fingerprint(run['ref'].encode()):
            payload['web'].pop('main_api', None)
        scopes['main_spot']['quantity_changes'] = _spot_changes(
            payload['web'], scopes['main_spot'], previous, opened=payload['account_window_start'],
            at=run['known_at'], db=db)
        if not native_source and 'spot_open' in web['payload']:
            from .binance_spot import current_orders, merge_payments, settlement_view
            opened = current_orders(web['payload'], run['ref'], payload['account_window_start'], run['known_at'])
            if opened:
                payload['web']['spot_open'] = opened
                if web['payload'].get('spot_activity'):
                    activity = settlement_view(web['payload'], orders_only=True)
                    merge_payments(payload['web'], activity)
                    if activity['unresolved']:
                        payload['web']['spot_order_gaps'] = activity['unresolved']
        payload['trading_bots_refresh'] = trading_bots_refresh(web['payload'], material, run['known_at'],
                                                              previous=previous)
        payload['bot_holdings'] = trading_bots_holdings(payload['web'], scopes['main_spot'],
                                                       payload['trading_bots_refresh'],
                                                       (previous or {}).get('payload', {}).get('bot_holdings'))
        from . import binance_costs
        marks = receipt.get('valuation_marks', {})
        if any(millis(r['as_of']) > millis(run['known_at']) or
               millis(r.get('received_at',r['as_of'])) > millis(run['known_at']) for r in marks.values()):
            raise Conflict('account valuation was not known by this snapshot')
        native = scopes['main_spot'].get('view')
        payload['cost_account'] = binance_costs.account(web['payload'], marks, underlying_positions(native) if native else {},
                                                         scopes['main_spot'] if native else None,
                                                         (previous or {}).get('payload', {}).get('cost_account'),
                                                         bot_holdings=payload['bot_holdings'])
        payload['valuation_marks'] = marks
    current = scopes['main_spot']
    if current['status'] == 'CURRENT' and 'LDBTC' in current['view']['balances']:
        mark = frozen_btc_mark(db.value(material['market']), material['market'])
        if mark:
            payload['underlying_marks'] = {'BTC': mark}
    objects.put({'kind': 'FACT_PROJECTION', 'object_id': OWNER, 'scope': 'PERSONAL',
                 'payload': payload, 'source_ref': run['ref'], 'method_version': run['method_version'],
                 'observed_at': max((s['as_of'] for s in scopes.values()), key=millis),
                 'known_at': run['known_at'], 'change_reason': 'Bind the verified main account scope to the original run'},
                expected_version=previous['version'] if previous else 0, trusted_projection=True)
    ref = reference(objects.get('FACT_PROJECTION', OWNER))
    db.metadata(material_key(run['ref']), {**material, 'account_snapshot': ref}, write=True)
    return ref


def snapshot(db, ref, *, snapshots=None):
    if ref:
        # Callers share a read-only projection only inside one service transaction.
        key = (ref['kind'], ref['object_id'], ref['version'], ref['digest'])
        if snapshots is not None and key in snapshots:
            return snapshots[key]
        record = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
        if not record or record['digest'] != ref['digest']:
            raise Conflict('the run account snapshot changed')
        original = record['payload']
        web = original.get('web', {})
        payload = {**original, 'web': {**web, 'overview': binance_ledger.decision_overview(web.get('overview', {}))},
                   'position_owner': 'MAIN',
                   'scopes': {k: v for k, v in original['scopes'].items() if k in READS}}
        if snapshots is not None:
            snapshots[key] = payload
        return payload


def spot_evidence(scopes, assets):
    scope = scopes.get('main_spot', {})
    result = {}
    for asset in sorted(assets):
        status = 'UNKNOWN'
        if scope.get('status') == 'CURRENT':
            row = scope['view']['balances'].get(asset, {})
            positive = any(Decimal(row.get(key, '0')) > 0 for key in SPOT_FIELDS)
            status = 'NONZERO' if positive else 'ZERO_IN_SCOPE'
        result[asset] = {'main_spot': status}
    return result


def underlying_positions(source, marks=None):
    """One economic holding per asset from one master-account receipt."""
    rates = {'USDT': '1', **source.get('underlying_rates_usdt', {})}
    grouped = {}
    for symbol, row in source['balances'].items():
        asset = SPOT_EARN_ASSETS.get(symbol, symbol)
        amounts = grouped.setdefault(asset, {'quantity': Decimal(0), 'value': Decimal(0),
                                              'quantity_complete': True, 'value_complete': True, 'restricted': {}})
        quantity = Decimal(row['free']) + Decimal(row['locked'])
        # free and locked are distinct. Additional restricted fields need a reconciled
        # total before adding them: they can describe balances already represented.
        complete = quantity > 0 and not any(Decimal(row.get(k, '0')) for k in ('freeze', 'withdrawing', 'ipoable'))
        amounts['quantity'] += quantity
        amounts['quantity_complete'] &= complete
        for field in SPOT_FIELDS[1:]:
            restricted = Decimal(row.get(field, '0'))
            if restricted:
                amounts['restricted'][field] = amounts['restricted'].get(field, Decimal(0)) + restricted
        if row['valuation_status'] == 'PRICED':
            amounts['value'] += Decimal(row['valuation'])
        elif complete and asset in rates:
            amounts['value'] += quantity * Decimal(rates[asset])
        else:
            amounts['value_complete'] = False
    positions = {}
    for asset, data in sorted(grouped.items()):
        quantity = number(data['quantity']) if data['quantity_complete'] else None
        value, complete = data['value'], data['value_complete']
        mark = (marks or {}).get(asset)
        basis = {}
        if not complete and quantity is not None and mark:
            value, complete = data['quantity'] * Decimal(mark['price_usdt']), True
            basis['valuation_basis'] = mark
        positions[asset] = {'status': 'NONZERO', 'known_quantity': number(data['quantity']), 'quantity': quantity,
                            'priced_value_usdt': number(value), 'fully_valued': complete, **basis,
                            'restricted': {k: number(v) for k, v in data['restricted'].items()}}
    return positions


def adopted_spot_view(db, payload):
    account = payload.get('account_basis') or {}
    ref, policy = account.get('snapshot'), payload['policy']
    if ref and policy['kind'] in {'MONTHLY', 'OPPORTUNITY'}:
        return member_view(snapshot(db, ref), ref, payload['subject'], {'kind': policy['kind'], 'inputs': policy}) or {}
    return {}


_POLICY_EXPOSURE = re.compile(r'计划|政策|基准|目标配重|目标配比|拟配置|预定投入|scheduled|policy|target weight|planned', re.I)
_ACCOUNT_NAME = re.compile(r'主(?:账|帐)[户号]|子(?:账|帐)[户号]|(?:账|帐)户|钱包|main account|sub[ -]?account|account|wallet', re.I)
_HOLDING = r'(?:已有|已经持有|现有|持有|持仓为|实持|确有|账户有|可确认的?|已确认的?|已核实的?|存在|\bholds?|\bowns?|\balready has)'
_QUANTITY = r'(?:\s|(?:已|可)确认的?|(?:已|可)核实的?|可见的?|直接的?|原生|原币|正的?|非零的?|少量|约|合计|至少|[\d,.]|confirmed|positive|native|some|about)*'
_HOLDING_NOUN = r'(?:原生|原币|现货|spot)?\s*(?:余额|持仓|敞口|头寸|仓位|数量|balance|holdings?|exposure|position)'
_UNCERTAIN = re.compile(r'未(?:见|有|能|确认|核实|取得)|无(?:法|从|据)|待(?:核|确认|折算)|不(?:能|足以|应|可|代表|等于|构成)|并非|尚难|是否|假设|假如|如(?:果|有)|若|\b(?:if|unless|cannot|does not|unconfirmed)\b', re.I)


def unbacked_spot_share(clause, token, asset, account):
    # Check a stated account percentage at its displayed precision. Basket weights have their own denominator.
    match = re.search(token + r'[^%％]{0,24}?(?:占(?:比)?|比重|权重)[^%％\d]{0,24}(\d+(?:\.\d+)?)\s*[%％]', clause, re.I)
    if not match or _UNCERTAIN.search(clause[:match.end()]):
        return False
    wording = clause[:match.end()]
    if _POLICY_EXPOSURE.search(match[0]) or not re.search(r'主(?:账|帐)[户号]|实际持仓|底层敞口|现货持仓|现货敞口|钱包', wording):
        return False
    if (account.get('status') != 'CURRENT' or not re.search(r'现货|底层敞口|可见|可读|已估值', wording) or
            (account.get('unpriced_assets') and not re.search(r'已(?:估值|计价|定价)|可估值', wording))):
        return True
    amounts = account['share_of_priced_spot_pct']
    if asset not in amounts:
        return True
    stated = Decimal(match[1])
    return abs(stated - Decimal(amounts[asset])) > Decimal(1).scaleb(stated.as_tuple().exponent) / 2


def unbacked_spot(view, passages):
    """Check economic exposure or, when explicitly claimed, the actual wallet balance."""
    evidence = view.get('native_spot', {})
    positions = view.get('holdings', {})
    account = view.get('accounts', {}).get('main_spot', {})
    if not evidence:
        return None
    for passage in passages:
        if not isinstance(passage, str):
            continue
        for clause in re.split(r'[。；;，！？\n]|(?<!\d),|,(?!\d)|但是|但', passage):
            for asset, wallets in evidence.items():
                token = r'(?<![A-Z0-9])' + re.escape(asset) + r'(?![A-Z0-9])'
                if unbacked_spot_share(clause, token, asset, account):
                    return asset
                forward = re.search(_HOLDING + _QUANTITY + token + r'\s*(?:的)?\s*(' + _HOLDING_NOUN + r')?', clause, re.I)
                reverse = re.search(token + r'\s*(?:的)?\s*' + _HOLDING_NOUN
                                    + r'\s*(?:已确认非零|为正|为非零|已存在|为\s*(\d+(?:\.\d+)?))', clause, re.I)
                if reverse and reverse[1] is not None and not Decimal(reverse[1]):
                    reverse = None
                claim = forward or reverse
                if not claim or _UNCERTAIN.search(clause[:claim.end()]) or re.match(r'\s*(?:待核|未知|未核|为\s*0(?:\D|$))', clause[claim.end():]):
                    continue
                prior = clause[:claim.end()]
                owners = _ACCOUNT_NAME.findall(prior)
                if not owners and _POLICY_EXPOSURE.search(clause):
                    continue
                if forward and not forward[1]:
                    if not owners or not re.search(r'持有|实持|持仓为|确有|(?:已有|现有|账户有)\s*\d|\b(?:holds?|owns?)\b', forward[0], re.I):
                        continue
                    quantity = re.search(r'(\d+(?:\.\d+)?)\s*' + token, forward[0], re.I)
                    if quantity and not Decimal(quantity[1]):
                        continue
                with_agent = re.search(r'主(?:账户)?[、和与及/]子|子(?:账户)?[、和与及/]主', prior)
                wallet_only = (re.search(r'原生|原币|\bnative\b', claim[0], re.I)
                               or re.search(r'(?:现货钱包|spot wallet)(?:内|里|中|已|\s)*$', clause[:claim.start()], re.I))
                positive = (wallets.get('main_spot') if wallet_only or not positions else
                            positions.get(asset, {}).get('status')) == 'NONZERO'
                if with_agent or (owners and owners[-1].lower().startswith(('子', 'sub'))) or not positive:
                    return asset
    return None


def member_claims(result, assessment=None):
    concentration = (result.get('incremental_value') or {}).get('concentration')
    return (assessment, result.get('reason'), result.get('risk'), result.get('opportunity_cost'), concentration)


# Both share classes track the Nasdaq-100. Membership affects exposure, never the order basket.
COMMON_EXPOSURES = {'NASDAQ_100': ('QQQ', 'QQQM')}


def risk_groups(funds):
    return {**COMMON_EXPOSURES, **{name: e['assets'] for name, e in (funds or {}).get('exposures', {}).items()
                                  if e.get('same_underlying')}}


def risk_members(weights, funds):
    members = set(weights)
    for peers in risk_groups(funds).values():
        if members.intersection(peers):
            members.update(peers)
    return members


def account_statement(cost):
    """Carry the priced and unpriced holdings from the bound ledger into the formal report."""
    fields = ('quantity', 'quantity_as_of', 'last_verified_quantity', 'known_quantity', 'unknown_quantity',
              'priced_cost_quantity', 'open_cost_usd', 'price_usd', 'mark_as_of', 'known_unrealized_usd',
              'missing_valuation_pair', 'gap', 'missing_history', 'last_reconciled_basis', 'last_observed_purchase', 'cost_through',
              'quality', 'reconciliation', 'quantity_bridge', 'balance_reconciliation',
              'current_components', 'last_verified_bot', 'component_change', 'history_coverage', 'settlements')
    holdings = {a: {k: row[k] for k in fields if k in row}
                for a, row in cost.get('positions', {}).items()
                if row.get('quantity') is None or Decimal(row['quantity']) != 0}
    return {**{k: cost[k] for k in ('accounting_version', 'as_of', 'status', 'known_unrealized_usd', 'account_unrealized_usd',
                                    'known_realized_usd', 'fees', 'booked_cash_results', 'flexible_reward_windows', 'derivatives',
                                    'last_reconciled_valuation') if k in cost},
            'holdings': holdings}


def marginal_cash_yield(funds, amount):
    """Compare retaining the last units of either redeemable product, including a split if necessary."""
    amount = Decimal(amount)
    if amount <= 0:
        return None
    rates = funds.get('cash_yield', {})
    sources = funds.get('cash_sources', {})
    routes = []
    for order in (STABLECOINS, STABLECOINS[::-1]):
        remaining = amount
        interest = Decimal(0)
        bounded = dated = False
        legs = {}
        balance_times = {}
        rate_times = {}
        for unit in order:
            src = sources.get(unit, {})
            take = min(remaining, Decimal(src.get('redeemable') or 0))
            if take <= 0:
                continue
            rate = rates.get(unit, {})
            kind = rate.get('rate_type')
            if kind not in ('DISPLAYED', 'TIERED', 'UPPER_BOUND') or rate.get('apr_pct') is None:
                break
            different_dates = src.get('earn_as_of') != rate.get('as_of')
            if kind == 'TIERED':
                if not rate.get('quantity') or rate.get('base_apr_pct') is None or not rate.get('bonus_tiers'):
                    break
                balance = Decimal(rate['quantity'])
                floor = Decimal(src['redeemable'])
                if src.get('earn_source') == 'FULL_PRODUCT':
                    balance = floor
                    dated |= different_dates
                elif different_dates or src.get('earn_source') in ('OBSERVED_COMPONENT', 'FLEXIBLE_AVAILABLE'):
                    last_tier = max(Decimal(b['to']) for b in rate['bonus_tiers'])
                    if floor - take >= last_tier:
                        # Every feasible balance leaves this entire withdrawal above the last bonus band.
                        balance = floor
                        dated |= different_dates
                    else:
                        kind = 'UPPER_BOUND'
            if kind == 'TIERED':
                if take > balance:
                    break
                interest += take * Decimal(rate['base_apr_pct'])
                for band in rate['bonus_tiers']:
                    overlap = min(balance, Decimal(band['to'])) - max(balance - take, Decimal(band['from']))
                    interest += max(Decimal(0), overlap) * Decimal(band['apr_pct'])
            else:
                interest += take * Decimal(rate['apr_pct'])
            legs[unit] = number(take)
            rate_times[unit] = rate.get('as_of')
            balance_times[unit] = src.get('earn_as_of')
            bounded |= kind == 'UPPER_BOUND'
            remaining -= take
        if not remaining:
            existing = next((r for r in routes if r['legs'] == legs), None)
            if existing:
                existing['first_units'].append(order[0])
            else:
                routes.append({'legs': legs, 'first_units': [order[0]], 'as_of': rate_times, 'annual_pct': number(interest / amount),
                               'balance_as_of': balance_times,
                               'rate_type': 'UPPER_BOUND' if bounded else 'DATED_MARGINAL' if dated else 'MARGINAL'})
    if not routes:
        return None
    precision = {'UPPER_BOUND': 0, 'DATED_MARGINAL': 1, 'MARGINAL': 2}
    best = max(routes, key=lambda r: (Decimal(r['annual_pct']), precision[r['rate_type']]))
    return {**best, 'routes': routes}


def _cash_wallets(web, unit, opened):
    """Only compare complete, same-window components. A wallet total never increases cash."""
    wallets = (web.get('main_api') or {}).get('wallets', {})
    if (not opened or not wallets.get('as_of') or not wallets.get('requested_at') or wallets.get('gap')
            or not millis(opened) <= millis(wallets['requested_at']) <= millis(wallets['as_of'])):
        wallets = {}
    row = web.get('overview', {}).get('assets', {}).get(unit, {})
    parts = row.get('wallets', {})
    at = row.get('as_of')
    if (not opened or not at or millis(at) < millis(opened) or not parts or not row.get('wallets_complete')
            or row.get('quantity') is None
            or any(p.get('as_of') != at or p.get('quantity') is None for p in parts.values())):
        row = {}
    return wallets, row


def _overview_earn(row):
    parts = row['wallets']
    key = '理财账户' if '理财账户' in parts else 'Earn'
    if key not in parts:
        return None
    earn = parts[key]
    other = sum(Decimal(p['quantity']) for k, p in parts.items() if k != key)
    return min(Decimal(earn['quantity']), Decimal(earn.get('available', earn['quantity'])),
               max(Decimal(0), Decimal(row['quantity']) - other))


def _cash_wallet_split(wallets, row, unit, native, at, shares):
    """Corroborate simultaneous spot and Earn slices. Never add another wallet total."""
    free = Decimal(native.get('free', '0'))
    locked = sum((Decimal(native.get(k) or 0) for k in SPOT_FIELDS if k != 'free'), Decimal(0))
    cuts = []
    if wallets:
        rows = wallets.get('rows', {})
        spot = rows.get('Spot', {})
        earn = rows.get('Earn', {})
        if spot.get('active') and 'assets' in spot:
            cap = Decimal(spot['assets'].get(unit, {}).get('free', '0'))
            detail = earn.get('assets', {}).get(unit)
            bound = Decimal(detail['quantity']) if earn.get('active') and detail else None
            cuts.append((wallets['as_of'], 'SIGNED_WALLETS', cap, bound))
    if row:
        parts = row['wallets']
        spot = parts.get('现货账户', parts.get('Spot', {}))
        quantity = Decimal(spot.get('quantity', '0'))
        cap = min(max(Decimal(0), quantity - locked), Decimal(spot.get('available', quantity)))
        cuts.append((row['as_of'], 'EARN_WALLET', cap, _overview_earn(row)))
    restricted = backing = None
    for seen, source, cap, bound in sorted(cuts, key=lambda c: millis(c[0])):
        if millis(seen) < millis(at) and (cap != free or (bound is not None and (shares or 0) > bound)):
            continue
        if cap < free:
            restricted = {'source': source, 'as_of': seen, 'original_free': native['free']}
            free = cap
        if bound is not None and (not backing or bound < Decimal(backing['limit'])):
            backing = {'source': source, 'limit': number(bound), 'as_of': seen}
    if any(Decimal(native.get(k) or 0) for k in ('freeze', 'withdrawing', 'ipoable')):
        backing = None
    return free, restricted, backing


def _earn_recheck(wallets, row, unit, last_position, redeemable, planning, change):
    """A later statement can remove stale LD even if zero Earn rows disappear.
    Never infer a new source of cash from a residual or a missing wallet.
    """
    if not planning or not last_position:
        return redeemable, planning, change
    bounds = []
    signed = wallets.get('rows', {}).get('Earn', {})
    if signed.get('active') and 'assets' in signed and millis(wallets['as_of']) >= millis(last_position):
        bounds.append((Decimal(signed['assets'].get(unit, {}).get('quantity', '0')), wallets['as_of']))
    if row and millis(row['as_of']) >= millis(last_position):
        # With no Earn slice, no part of the older observation is corroborated.
        # Do not turn a display rounding residual into a spendable amount.
        bounds.append((_overview_earn(row) or Decimal(0), row['as_of']))
    if not bounds:
        return redeemable, planning, change
    limit, seen = min(bounds, key=lambda v: v[0])
    excess = planning - limit
    # Leave sub-cent display differences in the conditional comparison only.
    if excess <= 0 or (limit and excess < Decimal('0.01') and (redeemable or 0) <= limit):
        return redeemable, planning, change
    if change:
        seen = max(change['as_of'], seen, key=millis)
        excess += Decimal(change['excluded'])
    return (min(redeemable, limit) if redeemable is not None else None, limit,
            {'as_of': seen, 'excluded': number(excess)})


def _funding_statement(row):
    parts = row.get('wallets', {})
    names = parts.keys() & {'资金账户', 'Funding'}
    if len(names) != 1:
        return None
    funding = parts[names.pop()]
    return (row, funding) if Decimal(funding['quantity']) else None


def _funding_cash(statement, wallets, unit, spot, shares, redeemable, planning):
    """Only add an independently transferable Funding slice. Reconcile both directions of a move."""
    if not statement:
        return {}, redeemable, planning, None
    row, funding = statement
    at, parts = row['as_of'], row['wallets']
    transferable = min(Decimal(funding['quantity']), Decimal(funding.get('transferable', '0')),
                       Decimal(funding.get('available', funding['quantity'])))
    # Use the simultaneous wallet amounts, not the remaining redemption quota.
    # A later credit can move into locked spot or LD as well as free spot.
    old_spot = parts.get('现货账户', parts.get('Spot', {}))
    old_earn = parts.get('理财账户', parts.get('Earn', {}))
    earn = Decimal(old_earn.get('quantity', '0'))
    total = sum(Decimal(p['quantity']) for p in parts.values())
    room = max(Decimal(0), earn + transferable - max(Decimal(0), total - Decimal(row['quantity'])))
    movable = min(transferable, room)
    checked_at = at
    if spot.get('status') == 'CURRENT' and spot.get('view') and millis(spot['as_of']) > millis(at):
        native = spot['view']['balances'].get(unit, {})
        observed = sum(Decimal(native.get(k) or 0) for k in SPOT_FIELDS)
        credited = max(Decimal(0), observed - Decimal(old_spot.get('quantity', '0')))
        ld = shares or Decimal(0)
        movable = max(Decimal(0), movable - credited - max(Decimal(0), ld - earn))
        checked_at = spot['as_of']
        # Later spot and LD on one receipt are disjoint even when an external credit
        # makes their total larger than the older wallet observation.
        room = max(ld + movable, room - credited)
    remainder = min(max(earn, shares or 0), room - movable)
    signed = wallets.get('rows', {}).get('Funding', {})
    if 'assets' in signed:
        signed_free = signed['assets'].get(unit, {}).get('free', '0') if signed.get('active') else '0'
        if Decimal(signed_free) < movable:
            movable = Decimal(signed_free)
            checked_at = max(checked_at, wallets['as_of'], key=millis)
    checked = min(redeemable, remainder) if redeemable is not None else None
    projection = min(planning, remainder) if planning is not None else None
    transfers = ({'资金账户': {'quantity': number(movable), 'as_of': at}}
                 if 'transferable' in funding else {})
    excluded = transferable - movable + (planning or 0) - (projection or 0)
    conflict = None
    if excluded >= Decimal('0.01') or checked != redeemable or movable < transferable:
        conflict = {'as_of': checked_at, 'excluded': number(excluded)}
    return transfers, checked, projection, conflict


def cash_observation(payload):
    """Combine spendable sources by unit. A redemption is never also a spot credit or a maturity."""
    spot = payload.get('scopes', {}).get('main_spot', {})
    web = payload.get('web') or {}
    limits = web.get('flexible_available', {})
    api = web.get('main_api') or {}
    flexible, redemptions = api.get('flexible', {}), api.get('redemptions', {})
    current = spot.get('status') == 'CURRENT' and bool(spot.get('view'))
    balances = spot['view']['balances'] if current else {}
    opened = payload.get('account_window_start') or spot.get('requested_at') or spot.get('as_of')
    times = [spot['as_of']] if current else []
    out = {}
    for unit in STABLECOINS:
        native = balances.get(unit, {})
        free = Decimal(native.get('free', '0')) if current else None
        certificate = balances.get('LD' + unit)
        shares = Decimal(certificate['free']) if certificate else None
        wallets, row = _cash_wallets(web, unit, opened)
        wallet_change = wallet = None
        if current and opened and millis(spot['as_of']) >= millis(opened):
            free, wallet_change, wallet = _cash_wallet_split(wallets, row, unit, native, spot['as_of'], shares)
        plans = [r for r in flexible.get('rows', {}).values() if r['asset'] == unit]
        fresh = bool(opened and 'rows' in flexible and millis(flexible['requested_at']) >= millis(opened))
        product = sum((Decimal(r['planning_limit']) for r in plans), Decimal(0)) if fresh else None
        ceiling = product if fresh else shares
        if fresh and shares is not None:
            ceiling = min(product, shares)
        detail = limits.get('balances', {}).get(unit)
        same_check = bool(detail and opened and millis(detail['as_of']) >= millis(opened))
        # Only reuse a same-day cap with current signed positions and the complete
        # prior 24 hours of debits. A product subscription quota is not a redemption limit.
        checked = bool(opened and 'rows' in redemptions and millis(redemptions['requested_at']) >= millis(opened))
        records = {key: r for key, r in redemptions.get('rows', {}).items() if r['asset'] == unit} if checked else {}
        funding = _funding_statement(row)
        same_day = bool(fresh and checked and detail and current and utc(detail['as_of']).date() == utc(spot['as_of']).date()
                        and millis(spot['as_of']) - millis(detail['as_of']) < 86400000
                        and shares is not None and all(r.get('collateral') is not None for r in plans))
        used = sum((Decimal(r['amount']) for r in records.values() if r['status'] != 'FAILED'), Decimal(0))
        # A transfer can appear in both the redemption log and the dated
        # statement. Withhold its principal, not the entire currency balance.
        # For a paid redemption to Funding the spot read may predate the payment.
        # Only a subsequent position, quota and simultaneous wallet split establish
        # a new balance. The debit still consumes quota, but not the principal twice.
        paid_seen = redemptions.get('as_of') if checked else None
        funding_refreshed = bool(funding and paid_seen and fresh and same_check
                                 and 'transferable' in funding[1]
                                 and all(r.get('collateral') is not None for r in plans)
                                 and millis(paid_seen) <= min(millis(flexible['requested_at']),
                                                             millis(detail['as_of']), millis(funding[0]['as_of'])))
        in_flight = {key: Decimal(r['amount']) for key, r in records.items()
                     if r['status'] == 'CREATED' or (r['status'] == 'PAID' and current
                         and millis(r['time']) >= millis(spot['requested_at'])
                         and not (r.get('destination') == 'FUNDING' and funding_refreshed))}
        reference = spot.get('as_of') or opened
        exclude_future = []
        for key, event in web.get('cash_events', {}).items():
            if (event['kind'] != 'MATURITY' or not event.get('active', True) or event['currency'] != unit
                    or reference and millis(event['settles_at']) <= millis(reference)):
                continue
            amount = Decimal(event['quantity'])
            other = records.get(key)
            if other and (other['status'] != 'CREATED' or Decimal(other['amount']) != amount):
                # A terminal status or conflicting amount cannot support a second future inflow.
                exclude_future.append(key)
                if Decimal(other['amount']) == amount:
                    continue
            in_flight[key] = max(in_flight.get(key, Decimal(0)), amount)
        overlap = sum(in_flight.values(), Decimal(0))
        verified = same_check or same_day
        redeemable = None
        difference = held = Decimal(0)
        backing = None
        check_wallet = False
        unpaired = Decimal(0)
        if verified:
            # The daily cap is a separate bound. Do not subtract an in-flight
            # redemption again from a quota already reduced by that debit.
            quota = max(Decimal(0), Decimal(detail['daily_limit']) - used)
            available = Decimal(detail['available'])
            if product is not None:
                available = min(available, product)
            covered = min(available, shares) if shares is not None else available
            restricted = any(Decimal((certificate or {}).get(k) or 0)
                             for k in ('locked', 'withdrawing', 'freeze', 'ipoable'))
            # LD is a component observation, not an additional asset or a hard cap
            # on a separately verified same-currency redemption. Keep old dates,
            # restrictions and unsettled transfers out of any increase.
            if current and millis(spot['as_of']) >= millis(opened):
                extra = min(available, quota) - covered
                can_extend = extra > 0 and not restricted and not overlap and not exclude_future
                overview = web.get('overview', {})
                if can_extend and fresh and checked and all(r.get('collateral') is not None for r in plans):
                    backing = {'source': 'SIGNED_FLEXIBLE', 'limit': number(product), 'as_of': flexible['as_of']}
                    covered = available
                elif can_extend and not fresh and same_check:
                    seen = overview.get('assets', {}).get(unit, {}).get('as_of')
                    check_wallet = not wallet and (not seen or millis(seen) < millis(opened)) and extra > 0
                    if wallet:
                        backing, covered = wallet, available
                # A smaller observed wallet also limits the estimate when LD is
                # higher, or when only part of a transfer has settled.
                if wallet and Decimal(wallet['limit']) < covered:
                    backing, covered = wallet, Decimal(wallet['limit'])
                elif wallet and free and covered > (shares or Decimal(0)):
                    backing = wallet
            redeemable = min(quota, max(Decimal(0), covered - overlap))
            held = min(quota, covered) - redeemable
            limit = min(quota, max(Decimal(0), available - overlap))
            if limit > redeemable and not restricted:
                difference = limit - redeemable
            # A subscription between the two reads can show up as both earlier
            # spot cash and later redeemable principal. LD and free on the same
            # receipt are disjoint. Only the uncovered increment can overlap.
            if free and not wallet:
                disjoint = max(Decimal(0), (shares or Decimal(0)) - overlap)
                unpaired = min(free, max(Decimal(0), redeemable - disjoint))
                if unpaired:
                    redeemable -= unpaired
                    difference += unpaired
                    seen = web.get('overview', {}).get('assets', {}).get(unit, {}).get('as_of')
                    check_wallet = (not seen or millis(seen) < millis(opened)) and unpaired > 0
        elif ceiling is not None:
            # A signed wallet split corroborates principal beyond LD even before
            # today's redemption limit is known. This remains conditional only.
            if (current and fresh and checked and wallet and wallet['source'] == 'SIGNED_WALLETS'
                    and spot.get('tool') == 'BINANCE_API_READONLY' and unit in spot.get('verified_wallets', {})
                    and all(r.get('collateral') is not None for r in plans)
                    and not any(Decimal((certificate or {}).get(k) or 0) for k in SPOT_FIELDS[1:])):
                ceiling = min(product, Decimal(wallet['limit']))
                backing = wallet
            held = min(ceiling, overlap)
            ceiling -= held
        planning = redeemable + difference if redeemable is not None else ceiling
        source = ('FLEXIBLE_AVAILABLE' if same_check else 'SIGNED_POSITION_AND_DAILY_LIMIT' if same_day
                  else 'SIMPLE_EARN' if fresh else 'LD_SHARES' if certificate else None)
        detail_at = (detail['as_of'] if same_check else flexible['as_of'] if fresh
                     else spot.get('as_of') if certificate else None)
        # Funding wallet is separate from both spot and margin. A wallet total,
        # free collateral or a bot's balance is never proof of transferability.
        transfers, redeemable, planning, funding_change = _funding_cash(
            funding, wallets, unit, spot, shares, redeemable, planning)
        last_position = max(filter(None, (opened, spot.get('as_of') if current else None,
                                          flexible.get('as_of') if fresh else None)), key=millis, default=None)
        redeemable, planning, funding_change = _earn_recheck(
            wallets, row, unit, last_position, redeemable, planning, funding_change)
        if redeemable is not None:
            difference = planning - redeemable
            unpaired = min(unpaired, difference)
            if funding_change and not difference:
                check_wallet = False
        movable = sum((Decimal(r['quantity']) for r in transfers.values()), Decimal(0))
        known = current or redeemable is not None or bool(transfers)
        usable = (free or Decimal(0)) + movable + (redeemable or Decimal(0))
        dates = [s for s in (spot.get('as_of') if current else None, detail_at, *(v['as_of'] for v in transfers.values())) if s]
        if backing:
            dates.append(backing['as_of'])
        if wallet_change:
            dates.append(wallet_change['as_of'])
        if funding_change:
            dates.append(funding_change['as_of'])
        times.extend(dates)
        out[unit] = {
            'spot_free': number(free) if current else None, 'spot_as_of': spot.get('as_of') if current else None,
            'spot_locked': native.get('locked', '0') if current else None, 'as_of': max(dates, key=millis) if dates else None,
            'redeemable': number(redeemable) if redeemable is not None else None,
            'earn_as_of': detail_at, 'earn_source': source, 'transferable_wallets': transfers,
            'included': number(usable) if known else None,
            'planning_earn': number(planning) if planning is not None else None,
            'planning_extra': number(planning) if planning is not None and redeemable is None else number(difference),
            'arrival': 'SAME_DAY_TO_SPOT' if redeemable else None,
            'coverage': 'CONFIRMED_COMPONENTS' if known else 'UNOBSERVED',
            **({'last_flexible_check': {**detail, 'used': verified}} if detail else {}),
            **({'redeemed_24h': number(used)} if checked else {}),
            **({'earn_overlap_held': number(held)} if held else {}),
            **({'exclude_maturities': sorted(exclude_future)} if exclude_future else {}),
            **({'ld_free': number(shares)} if shares is not None and (difference or backing) else {}),
            **({'earn_backing': backing} if backing else {}),
            **({'spot_recheck': wallet_change} if wallet_change else {}),
            **({'funding_recheck': funding_change} if funding_change else {}),
            **({'unpaired_earn': number(unpaired)} if unpaired else {}),
            **({'check_earn_wallet': True} if check_wallet else {}),
            **({'gap': 'PENDING_CREDIT'} if overlap or exclude_future else
               {'gap': 'RECONCILE_EARN_SHARES'} if difference else
               {'gap': 'VERIFY_REDEMPTION_AND_CREDIT_TIME'} if not verified and planning else
               {'gap': 'CHECK_TRANSFER'} if funding_change else {})}
    return out, max(times, key=millis) if times else None


def _wallet_holds(sources, settlement, events):
    """Only account events not reflected in the free balance can consume it again."""
    holds, gaps = {}, {}
    orders = settlement.get('open') or {}
    for unit in STABLECOINS:
        source = sources.get(unit) or {}
        observed = source.get('spot_as_of')
        if not observed:
            continue
        cutoff = millis(observed)
        # Binance free excludes locks, withdrawals and freezes. Compare the
        # whole open book with that lock once, including partially filled buys.
        needed = later = Decimal(0)
        opened_later = set()
        for ref, item in orders.get('rows', {}).items():
            if item['side'] != 'BUY' or not item['symbol'].endswith(unit):
                continue
            if item.get('time') and millis(item['time']) > cutoff:
                opened_later.add(ref)
            if item.get('open_quote') is None:
                gaps[unit] = 'UNPRICED_OPEN_ORDER'
            elif ref in opened_later:
                # An order created after the wallet read cannot use a lock
                # already reflected in it, even when the amounts coincide.
                later += Decimal(item['open_quote'])
            else:
                needed += Decimal(item['open_quote'])
        locked = Decimal(source.get('spot_locked') or 0)
        # A later trade can turn a previously frozen quote into a debit.
        # Add only changes newer than the wallet and offset the lock once.
        for event in events.values():
            if event['currency'] != unit or event['kind'] != 'SPEND' or not event.get('active', True):
                continue
            if not event.get('settles_at'):
                gaps[unit] = 'UNDATED_DEBIT'
            elif millis(event['settles_at']) > cutoff:
                debit = Decimal(event.get('disputed_amount') or event['quantity'])
                if event.get('order_ref') in opened_later:
                    later += debit
                else:
                    needed += debit
        amount = later + max(Decimal(0), needed - locked)
        if unit in gaps:
            # Do not invent an amount or withhold the other currency or
            # disjoint, observed Earn principal for a gap in the spot book.
            amount = max(amount, Decimal(source.get('spot_free') or 0))
        if amount:
            holds[unit] = number(amount)
    return holds, gaps


def _planning_principal(source):
    # Own principal may support a future plan without proving today's
    # redemption limit. Conflicting balances and duplicate shares may not.
    if (source.get('unpaired_earn') or source.get('check_earn_wallet') or source.get('funding_recheck')
            or source.get('spot_recheck') or source.get('gap') == 'RECONCILE_EARN_SHARES'):
        return Decimal(0)
    return Decimal(source.get('planning_extra') or 0)


def _wallet_coverage(spot, direct, sources, extra, settlement, hold_gaps):
    # A component floor can prove that a budget fits. To prove a deficit
    # reconcile both units to one full, signed wallet observation as well.
    current = (spot.get('status') == 'CURRENT' and spot.get('tool') == 'BINANCE_API_READONLY'
               and all(unit in direct for unit in STABLECOINS)
               and len({direct[unit]['as_of'] for unit in STABLECOINS}) == 1)
    coverage, planned = {}, {}
    for unit in STABLECOINS:
        source = sources.get(unit) or {}
        covered = (current and unit not in hold_gaps and unit not in (spot.get('wallet_gaps') or {})
                   and source.get('included') is not None and source.get('spot_as_of') == spot['as_of']
                   and (not settlement.get('wallets_as_of') or settlement['wallets_as_of'] == direct[unit]['as_of'])
                   and not Decimal((settlement.get('in_transit') or {}).get(unit) or 0)
                   and not any(source.get(k) for k in ('spot_recheck', 'funding_recheck', 'check_earn_wallet',
                                                      'unpaired_earn', 'earn_overlap_held', 'exclude_maturities')))
        if not covered:
            coverage[unit] = planned[unit] = False
            continue
        available = Decimal(source['included']) + Decimal(source.get('spot_locked') or 0)
        total = Decimal(direct[unit]['quantity'])
        coverage[unit] = available == total
        planned[unit] = available + extra.get(unit, Decimal(0)) == total
    return coverage, all(planned.values())


def wallet_valuation(payload, funds, at):
    """Revalue the entire reconciled inventory, strictly within its account read.

    The overview stays dated. Its denominator and unit exchange rates may
    never be paired with a newer holding. This is a mark, not a NAV receipt,
    payment balance, cost basis or evidence of a transaction.
    """
    from .binance_costs import dollar_mark
    from .binance_spot import WALLETS, SPOT_TOOL
    spot = (payload.get('scopes') or {}).get('main_spot') or {}
    inventory = spot.get('verified_wallets') or {}
    web = payload.get('web') or {}
    api, futures = web.get('main_api') or {}, web.get('readonly_api') or {}
    wallets = api.get('wallets') or {}
    rows = wallets.get('rows') or {}
    required = WALLETS.keys() | {'Copy Trading', 'Cross Margin', 'Isolated Margin', 'Options'}
    start, captured = payload.get('account_window_start'), wallets.get('as_of')
    if (not at or not start or not captured or not inventory or spot.get('status') != 'CURRENT'
            or spot.get('tool') != SPOT_TOOL or api.get('source') != SPOT_TOOL or not spot.get('receipt_digest')
            or spot.get('wallet_gaps') or not required <= rows.keys()
            or futures.get('channel') != 'MACOS_KEYCHAIN' or api.get('completed_at') != futures.get('completed_at')
            or (web.get('trading_bots') or {}).get('as_of') != captured
            or (web.get('trading_bots') or {}).get('gap')
            or set(inventory) != set(funds.get('wallet_valuation_basis', {}))
            or set(funds.get('bot_valuation_basis', {})) - inventory.keys()
            or set((web.get('overview') or {}).get('assets', {})) - inventory.keys()):
        return

    def within(stamp):
        return stamp and millis(start) <= millis(stamp) <= millis(at)

    if not all(map(within, [spot.get('as_of'), captured, api.get('completed_at')])):
        return
    # No netting assumptions for margin, derivatives or a wallet without
    # its instrument detail. Other analysis can still use individual marks.
    for name, row in rows.items():
        if (row.get('gap') or not isinstance(row.get('assets'), dict)
                or (not row['assets'] and (row.get('btc_equivalent') is None or Decimal(row['btc_equivalent'])))
                or (name not in WALLETS and row['assets'])):
            return
    # Match raw per-wallet units, including the funding ticker conversion
    # and the separate bot wallet. A whole missing asset must fail even if
    # its aggregate and its subtotal disappeared together.
    parts = {WALLETS.get(name, name): row['assets'] for name, row in rows.items()}
    if len(parts) != len(rows) or '交易机器人' in parts:
        return
    parts['交易机器人'] = web['trading_bots'].get('assets')
    if parts['交易机器人'] is None:
        return
    unmatched = {(name, symbol) for name, values in parts.items() for symbol in values}
    for a, wallet in inventory.items():
        quantity = Decimal(0)
        for name, detail in wallet.get('wallets', {}).items():
            symbol = detail.get('wallet_asset', a)
            if (name, symbol) not in unmatched:
                return
            unmatched.remove((name, symbol))
            source = parts[name][symbol]
            if (not source or source.get('quantity') is None or detail.get('quantity') is None
                    or detail.get('as_of') != captured or Decimal(source['quantity']) < 0
                    or Decimal(source['quantity']) != Decimal(detail['quantity'])):
                return
            quantity += Decimal(detail['quantity'])
        if wallet.get('quantity') is None or quantity != Decimal(wallet['quantity']):
            return
    if unmatched:
        return
    for view in (web, web.get('coin_futures') or {}):
        pos = view.get('positions') or {}
        if (pos.get('source') != 'BINANCE_API_READONLY' or not pos.get('complete')
                or not within(pos.get('as_of')) or pos.get('rows') not in ({}, [])):
            return
    marks = payload.get('valuation_marks') or {}
    positions = (payload.get('cost_account') or {}).get('positions', {})
    if any(p.get('quantity') is not None and Decimal(p['quantity']) for k, p in positions.items() if k not in inventory):
        return
    check = inventory.keys() | (funds.get('monthly') or {}).keys()
    check |= {marks[a]['currency'] for a in check if a in marks and marks[a].get('currency') not in (None, 'USD')}
    if any(not within(marks.get(a, {}).get(k)) for a in check for k in ('as_of', 'received_at')):
        return
    if any(not marks[a].get('currency') or not marks[a].get('price')
           or millis(marks[a]['as_of']) > millis(marks[a]['received_at']) for a in check):
        return
    totals = {}
    for a, wallet in inventory.items():
        p = positions.get(a) or {}
        quality = p.get('quality') or {}
        mark = dollar_mark(a, marks)
        if (wallet.get('as_of') != captured or wallet.get('quantity') is None
                or p.get('quantity') is None or p.get('price_usd') is None or not mark or mark[0] <= 0
                or any((quality.get(k) or {}).get('status') != 'OBSERVED'
                       or quality[k].get('as_of') != moment for k, moment in (('quantity', captured), ('valuation', mark[1])))
                or Decimal(wallet['quantity']) < 0 or Decimal(wallet['quantity']) != Decimal(p['quantity'])
                or Decimal(p['price_usd']) != mark[0]):
            return
        totals[a] = Decimal(wallet['quantity']) * mark[0]
    # Only individual wallet entries enter the denominator. Common holdings,
    # e.g. an ETF and another share class, may overlap as risk groups.
    if any(row.get('value_usd') is None or Decimal(row['value_usd']) !=
           sum((totals[a] for a in row['assets'] if a in totals), Decimal(0))
           for row in funds['exposures'].values()):
        return
    total = sum(totals.values(), Decimal(0))
    if total <= 0:
        return
    return {'basis': 'VERIFIED_WALLETS_AT_MARK', 'wallet_as_of': captured,
            'mark_start': min((marks[a]['as_of'] for a in check), key=millis),
            'mark_end': max((marks[a]['as_of'] for a in check), key=millis),
            'asset_count': len(totals), 'total_usd': number(total),
            'usd_per_unit': {a: number(pair[0]) for a in funds['monthly']
                             if (pair := dollar_mark(a, marks)) and pair[0] > 0}}


def prior_quantity_times(cost, opened):
    """Separate dated quantities from observations made in the bound account window."""
    if not opened:
        return {}
    start = millis(opened)
    return {a: row.get('quantity_as_of') for a, row in cost.get('positions', {}).items()
            if a not in STABLECOINS and row.get('quantity') is not None
            and (not row.get('quantity_as_of') or millis(row['quantity_as_of']) < start)}


def planning_funds(payload, baskets, schedule=None):
    """Plan from the account projection pinned in Docker, with distinct valuation and wallet times."""
    latest = payload.get('web', {}).get('overview') or {}
    overview = latest if latest.get('complete') else latest.get('last_complete_overview', {})
    rows = latest.get('assets', {})
    spot = payload.get('scopes', {}).get('main_spot', {})
    if spot.get('status') != 'CURRENT':
        spot = spot.get('last_success') or {}
    scheduled = {}
    for basket in baskets.values():
        unit = basket['currency']
        scheduled[unit] = scheduled.get(unit, Decimal(0)) + Decimal(basket['budget'])
    balances, eligible, wallets, observed_at, unit_usd = {}, {}, {}, {}, {}
    cash_sources, cash_at = cash_observation(payload)
    web = payload.get('web', {})
    exclude = {ref for source in cash_sources.values() for ref in source.get('exclude_maturities', ())}
    cash_events = {key: {k: v for k, v in event.items()
                         if k not in ('recommendation', 'confirmed_operation', 'client_ref', 'original')}
                   for key, event in web.get('cash_events', {}).items() if key not in exclude}
    settlement = ({'open': web['spot_open'], 'orders_only': True,
                   **({'unresolved': web['spot_order_gaps']} if web.get('spot_order_gaps') else {})}
                  if 'spot_open' in web else web.get('main_api', {}).get('settlement', {}))
    if settlement.get('open'):
        opened = settlement['open']
        # Client tags are technical reconciliation inputs, not evidence of
        # accepting a recommendation. Exclude them from decision identities.
        settlement = {**settlement, 'open': {**opened, 'rows': {
            key: {k: v for k, v in item.items() if k != 'client_ref'}
            for key, item in opened.get('rows', {}).items()}}}
    holds, hold_gaps = _wallet_holds(cash_sources, settlement, cash_events)
    extra = {u: _planning_principal(row) for u, row in cash_sources.items()}
    verified = spot.get('verified_wallets', {})
    direct = {a: item for a, item in verified.items()
              if a not in rows or millis(item['as_of']) >= millis(rows[a]['as_of'])}
    for unit in dict.fromkeys((*STABLECOINS, *scheduled)):
        row = rows.get(unit, {})
        holding = binance_ledger.portfolio_holding(unit, row, spot) if row or unit in direct else {}
        parts = holding.get('wallets', {})
        wallets[unit] = parts
        absent = not row and latest.get('complete') and latest.get('unfiltered')
        balances[unit] = holding.get('quantity', '0' if absent else None)
        if row and Decimal(row['quantity']) > 0:
            unit_usd[unit] = number(Decimal(row['value_usd']) / Decimal(row['quantity']))
        source = cash_sources.get(unit, {})
        eligible[unit] = source.get('included')
        observed_at[unit] = source.get('spot_as_of') or source.get('as_of')
    coverage, planning_complete = _wallet_coverage(spot, direct, cash_sources, extra, settlement, hold_gaps)
    dates = {}
    for unit in STABLECOINS:
        for day, amount in (schedule or {}).get(unit, {}).items():
            dates[day] = dates.get(day, Decimal(0)) + Decimal(amount)
    known = [Decimal(eligible[u]) for u in STABLECOINS if eligible[u] is not None]
    rates = {u: {k: v[k] for k in ('quantity', 'as_of', 'apr_pct', 'rate_type', 'base_apr_pct', 'bonus_tiers') if k in v}
             for u, v in web.get('flexible', {}).items() if u in STABLECOINS and v.get('apr_pct') is not None}
    total_rows = overview.get('assets', {})
    has_total = overview.get('unfiltered') or all(u in total_rows for u in STABLECOINS)
    balance_at = overview.get('as_of')
    if all(u in direct for u in STABLECOINS) and len({direct[u]['as_of'] for u in STABLECOINS}) == 1:
        total_rows, has_total, balance_at = direct, True, direct[STABLECOINS[0]]['as_of']
    pool = {
        'currency': STABLE_POOL,
        'balance': number(sum(Decimal(total_rows.get(u, {}).get('quantity', '0')) for u in STABLECOINS)) if has_total else None,
        'balance_as_of': balance_at,
        'eligible': number(sum(known)) if known else None,
        'complete': all(coverage[u] for u in STABLECOINS), 'planning_complete': planning_complete,
        'monthly': number(sum(scheduled.get(u, Decimal(0)) for u in STABLECOINS)),
        'scheduled_dates': {day: number(amount) for day, amount in sorted(dates.items())},
        'outstanding': number(sum(map(Decimal, holds.values()), Decimal(0))),
        'holds_by_currency': holds, 'hold_gaps': hold_gaps,
        'planning_extra_by_currency': {u: number(v) for u, v in extra.items() if v},
        'cash_yields': rates,
        'eligible_as_of': cash_at,
        'observation_basis': 'AVAILABLE_WALLETS_V2',
        'planning_eligible': number(sum(known) + sum(extra.values())) if known or any(extra.values()) else None,
        'funding_gaps': {u: s['gap'] for u, s in cash_sources.items() if s.get('gap')},
        'quality': {'status': 'CONFIRMED_COMPONENTS' if known else 'UNKNOWN', 'as_of': cash_at},
    }
    values = {a: Decimal(row['value_usd']) for a, row in rows.items()}
    effective = {}
    bots = payload.get('bot_holdings', {})
    for asset, holding in {**direct, **bots}.items():
        position = payload.get('cost_account', {}).get('positions', {}).get(asset, {})
        price, quantity = position.get('price_usd'), holding['quantity']
        at = position.get('mark_as_of')
        if price is None and asset not in bots and asset in rows and Decimal(rows[asset]['quantity']) > 0:
            price = Decimal(rows[asset]['value_usd']) / Decimal(rows[asset]['quantity'])
            at = rows[asset]['as_of']
        values[asset] = (Decimal(quantity) * Decimal(price)
                         if quantity is not None and price is not None else None)
        effective[asset] = {'quantity_as_of': holding.get('as_of'), 'mark_as_of': at,
                            'basis': holding.get('quantity_basis', 'VERIFIED_WALLETS')}

    def measured(assets):
        amounts = [values[a] for a in assets if a in values]
        return number(sum(amounts, Decimal(0))) if None not in amounts else None

    related = {}
    for token, stock in payload.get('trading_bots_refresh', {}).get('related_stocks', {}).items():
        related.setdefault('UNDERLYING_' + stock, [stock]).append(token)
    groups = {**{a: (a,) for a in values}, **COMMON_EXPOSURES, **related}
    exposures = {key: {'assets': list(assets), 'value_usd': measured(assets),
                       **({'same_underlying': True} if key in related else {}),
                       **({'distinct_wallet_times': True} if effective.keys() & set(assets) else {})}
                 for key, assets in groups.items() if any(a in values for a in assets)}
    # Never form a concentration percentage with the old whole-account denominator
    # and a newer partial valuation. The dated basket value remains available.
    cost = payload.get('cost_account') or {'method':'MOVING_WEIGHTED_AVERAGE','status':'UNKNOWN','positions':{},
                                             'known_unrealized_usd':None,'account_unrealized_usd':None}
    prior = prior_quantity_times(cost, payload.get('account_window_start'))
    from .binance_costs import dollar_mark
    marks=payload.get('valuation_marks',{})
    fx={unit:{'price_usd':number(mark[0]),'as_of':mark[1]} for unit in set(scheduled) | set(STABLECOINS)
        if (mark:=dollar_mark(unit,marks))}
    return {'ledger': payload.get('web_snapshot'), 'cost_account':cost,'valuation_fx':fx, 'valuation_as_of': overview.get('as_of'),
            **({'prior_quantity_times': prior} if prior else {}),
            'complete': overview.get('total_usd') is not None, 'total_usd': overview.get('total_usd'),
            'balances': balances, 'wallets': wallets, 'eligible': eligible, 'eligible_as_of': observed_at,
            'cash_sources': cash_sources, 'pool': pool, 'spot_fees': web.get('spot_fees', {}),
            'funding_coverage': coverage, 'usd_per_unit': unit_usd, 'exposures': exposures,
            'scheduled_dates': schedule or {}, 'cash_events': cash_events,
            'spot_settlement': settlement,
            'cash_yield': rates,
            'monthly': {unit: number(amount) for unit, amount in scheduled.items()},
            'floating_pnl_usd': {a: row['known_unrealized_usd'] for a,row in cost['positions'].items() if 'known_unrealized_usd' in row},
            **({'bot_valuation_basis': {a: effective[a] for a in bots}} if bots else {}),
            **({'wallet_valuation_basis': {a: effective[a] for a in direct}} if direct else {}),
            'basket_values_usd': {s: measured(b['weights']) for s, b in baskets.items()}}


def position_evidence(web, opened_at, at):
    """The reconciled main-wallet snapshot and any gap-free extension have their own clock."""
    observation = web.get('short') or {}
    last = observation.get('last_verified') if observation.get('status') == 'UNKNOWN' else observation
    historical = {'last_verified_position': last} if last and last.get('source') in MAIN_POSITION_SOURCES else {}
    if observation.get('source') not in MAIN_POSITION_SOURCES or not observation.get('as_of'):
        return historical
    when = millis(observation['as_of'])
    if at and when > millis(at):
        return {}
    if not opened_at or not at or when < millis(opened_at):
        if opened_at and at and observation.get('status') in ('PRESENT', 'ABSENT'):
            return {**historical, 'status': 'LAST_VERIFIED', 'coverage': 'HISTORICAL_ONLY'}
        return {**historical, 'coverage': 'HISTORICAL_ONLY'}
    if observation.get('status') not in ('PRESENT', 'ABSENT'):
        return {**historical, 'coverage': 'INCOMPLETE'}
    positions = web.get('positions') or {}
    complete = positions.get('last_complete_at')
    row = positions.get('rows', {}).get('BTCUSDT:SHORT') or {}
    direct = (row.get('as_of') == observation['as_of'] if observation['status'] == 'PRESENT'
              else not row and complete == observation['as_of'])
    if observation['source'] == 'BINANCE_API_READONLY':
        if (not direct or not positions.get('complete') or positions.get('source') != observation['source']
                or complete != observation['as_of'] or not positions.get('requested_at')
                or millis(positions['requested_at']) < millis(opened_at)
                or observation.get('quantity') != row.get('quantity', '0')
                or observation.get('entry_price') != row.get('entry_price')):
            return {**historical, 'coverage': 'INCOMPLETE'}
        return {'status': observation['status'], 'as_of': observation['as_of'],
                'position_observation': observation, 'coverage': 'MAIN_API_AS_OF'}
    continuous = bool(complete and any(millis(a) <= millis(complete) <= when <= millis(b)
                                       for a, b in web.get('trade_windows', ())))
    if not direct and not continuous:
        return {**historical, 'coverage': 'INCOMPLETE'}
    return {'status': observation['status'], 'as_of': observation['as_of'], 'position_observation': observation,
            'coverage': 'MAIN_WEB_AS_OF' if direct else 'MAIN_WEB_CONTINUOUS'}


def valid_local_check(value):
    # Never accept free text, credentials, positions or an asserted balance here.
    return isinstance(value, str) and (value in {
        'IMPORTED', 'NOT_CONFIGURED', 'CANCELLED', 'KEYCHAIN_LOCKED', 'KEYCHAIN_UNAVAILABLE', 'INVALID_CREDENTIAL',
        'READER_TIMEOUT', 'READER_NOT_INSTALLED', 'READER_CHECK_FAILED', 'READER_FAILED', 'UNSAFE_PATH',
        'INVALID_QUERY_PLAN', 'READER_ACCESS_REQUIRED',
        'ACCOUNT_MISMATCH', 'IDENTITY_UNAVAILABLE', 'IDENTITY_CHANGED', 'READ_ONLY_NOT_VERIFIED',
        'READ_FAILED', 'SIZE_LIMIT', 'INVALID_RESPONSE', 'NODE_UNAVAILABLE', 'IMPORT_UNCONFIRMED'
    } or re.fullmatch(r'HTTP_[1-5][0-9]{2}|BINANCE_-[0-9]{1,6}', value) is not None)


def futures_refresh(web, opened_at, at, *, pinned=False, gap=None, local_check=None):
    """Assess the live read before pinning and describe exactly what the pinned ledger can support."""
    evidence = position_evidence(web, opened_at, at)
    observed = evidence.get('position_observation')
    last = observed or evidence.get('last_verified_position') or {}
    result = {'next': 'PINNED' if pinned else 'READY' if observed else 'LIMITED',
              'product': 'USD-M', 'instrument': 'BTCUSDT', 'leg': 'SHORT',
              'confirmed_as_of': last.get('as_of'), 'confirmed_status': last.get('status'),
              'coverage': evidence.get('coverage', 'NO_OBSERVATION')}
    if local_check:
        result['local_check'] = local_check
    for name, source in (('trades', 'trade_windows'), ('orders', 'order_windows'), ('history', 'cycle_windows')):
        intervals = web.get(source) or []
        result[name + '_through'] = intervals[-1][1] if intervals else None
    if last.get('source'):
        result['confirmed_source'] = last['source']
    api = web.get('readonly_api')
    if api and opened_at and at and millis(api['completed_at']) <= millis(at):
        for field in ('commission_quote', 'usdt_balance', 'margin_assets', 'account_mode', 'contract_config'):
            quote = api.get(field) or {}
            if quote.get('requested_at') and millis(quote['requested_at']) < millis(opened_at):
                api = {k: v for k, v in api.items() if k != field}
        if millis(opened_at) <= millis(api['completed_at']):
            result['readonly_api'] = api
            if (observed and observed.get('source') == 'BINANCE_API_READONLY'
                    and observed.get('as_of') == (api.get('positions') or {}).get('as_of')):
                result['pending_short'] = _pending_short(api, binance_ledger.dec(observed['quantity']))
        else:
            # Preserve dated contract coverage separately from the web all-symbol windows.
            prior = dict(api)
            for key in ('open', 'conditional'):
                prior[key] = {k: v for k, v in api[key].items() if k != 'pending'}
            result['prior_readonly_api'] = prior
    if 'open_order_tab' in web and last.get('source') != 'BINANCE_API_READONLY':
        result['open_order_tab'] = web['open_order_tab']
    if not observed:
        if (web.get('short') or {}).get('gap') in ('LATER_TRADE', 'POSITION_CONFLICT'):
            result['gap'] = web['short']['gap']
            if gap:
                result['browser_gap'] = gap
        elif gap:
            result['gap'] = gap
        elif (web.get('short') or {}).get('status') == 'UNKNOWN':
            result['gap'] = 'UNRESOLVED_FILLS'
        elif evidence.get('coverage') == 'INCOMPLETE':
            result['gap'] = 'POSITIONS_INCOMPLETE'
        elif pinned:
            result['gap'] = 'NOT_RECORDED'
    return result


def orders_verified(part):
    """A missing or truncated scope is never a zero count."""
    orders = (part or {}).get('pending', [])
    return bool(part and part.get('as_of') and not part.get('gap') and type(part.get('target_count')) is int
                and type(part.get('count')) is int and part['count'] >= part['target_count']
                and isinstance(orders, list) and part['target_count'] == len(orders))


def _pending_short(api, short):
    """Upper bounds for two separate fill paths. A possible cover never finances a new short."""
    increase = close = Decimal(0)
    close_all, linked, reversing = False, 0, False
    dual = (api.get('account_mode') or {}).get('dual_side')
    for name in ('open', 'conditional'):
        part = api.get(name) or {}
        orders = part.get('pending', ())
        if not orders_verified(part):
            return {'gap': 'CHECK_PENDING_ORDERS'}
        for order in orders:
            if order.get('linked_open') is True:
                linked += 1
                continue
            if order.get('linked_open') is False:
                return {'gap': 'CHECK_TRIGGERED_ORDER'}
            leg, side = order['leg'], order['side']
            if leg == 'LONG' or dual is not None and dual != (leg == 'SHORT'):
                return {'gap': 'CHECK_POSITION_MODE_AND_LONG'}
            if order.get('closePosition'):
                if side == 'BUY':
                    close_all = True
                elif leg == 'SHORT':
                    return {'gap': 'CHECK_CLOSE_INSTRUCTION'}
                continue
            size = binance_ledger.dec(order['remaining'])
            if side == 'BUY':
                close += size
                reversing |= leg == 'BOTH' and not order.get('reduceOnly')
            elif not order.get('reduceOnly'):
                increase += size
    possible_close = short if close_all else min(short, close)
    return {'possible_increase_btc': number(increase), 'possible_cover_btc': number(possible_close),
            'close_all': close_all, 'linked_children': linked, 'may_reverse': reversing and close > short,
            'maximum_short_btc': number(short + increase), 'minimum_short_btc': number(short - possible_close),
            'coverable_btc': number(short - possible_close)}


def _btc_exposure(view, web, opened_at, at):
    """Dated BTC quantity comparison only. Do not convert buying power into contracts."""
    holding = view['holdings'].get('BTC') or {}
    cost = holding.get('acquisition_cost') or {}
    quality = (cost.get('quality') or {}).get('quantity') or {}
    if (view['accounts']['main_spot']['status'] != 'CURRENT'
            or holding.get('status') != 'NONZERO' or not holding.get('quantity')
            or holding.get('newer_component_change') or not holding.get('as_of')
            or cost.get('quantity') != holding['quantity'] or quality.get('status') != 'OBSERVED'
            or quality.get('as_of') != holding['as_of'] or millis(holding['as_of']) > millis(at)):
        return {'gap': 'BTC_TOTAL_UNCONFIRMED'}
    spot = binance_ledger.dec(holding['quantity'])
    position = view['position_observation']
    if position.get('quantity') is None:
        return {'gap': 'BTC_QUANTITY_CONFLICT'}
    short = binance_ledger.dec(position['quantity'])
    if not spot or bool(short) != (position['status'] == 'PRESENT'):
        return {'gap': 'BTC_QUANTITY_CONFLICT'}
    api = view['futures_refresh'].get('readonly_api') or {}
    completed = api.get('completed_at')
    # A truncated history limits attribution, not the independent, current position.
    for wallet, symbol, count in ((web, 'BTCUSDT', int(bool(short))),
                                   (web.get('coin_futures') or {}, 'BTCUSD_PERP', 0)):
        data = wallet.get('readonly_api') or {}
        actual = wallet.get('positions') or {}
        start = actual.get('requested_at')
        if (not completed or data.get('completed_at') != completed or data.get('channel') != 'MACOS_KEYCHAIN'
                or data.get('symbol') != symbol or actual.get('source') != 'BINANCE_API_READONLY'
                or actual.get('complete') is not True or not start or millis(start) < millis(opened_at)
                or actual.get('last_complete_at') != (data.get('positions') or {}).get('as_of')
                or not isinstance(actual.get('rows'), dict) or len(actual['rows']) != count
                or (data.get('last_trade_at') and millis(data['last_trade_at']) >= millis(start))):
            return {'gap': 'CHECK_BOTH_FUTURES_WALLETS'}
        for name in ('positions', 'open', 'conditional'):
            part = data.get(name) or {}
            expected = count if name == 'positions' else len(part.get('pending', ())) if wallet is web else 0
            if ('gap' in part or any(type(part.get(k)) is not int or part[k] != expected
                                     for k in ('count', 'target_count'))
                    or not part.get('as_of') or not millis(start) <= millis(part['as_of']) <= millis(completed)
                    or part.get('requested_at') and millis(part['requested_at']) < millis(opened_at)):
                return {'gap': 'CHECK_OTHER_POSITIONS_AND_ORDERS'}
    pending = view['futures_refresh'].get('pending_short') or _pending_short(api, short)
    if pending.get('gap'):
        return pending
    maximum = binance_ledger.dec(pending['maximum_short_btc'])
    return {'spot_btc': number(spot), 'spot_as_of': holding['as_of'],
            'wallets_reconciled': (holding.get('quantity_basis') == 'VERIFIED_WALLETS'
                                   or holding.get('wallets_reconciled_at_web_capture') is True),
            'short_btc': number(short), 'short_as_of': position['as_of'],
            'uncovered_btc': number(max(spot - short, 0)), 'excess_short_btc': number(max(short - spot, 0)),
            'additional_ceiling_btc': number(max(spot - maximum, 0)),
            'possible_excess_btc': number(max(maximum - spot, 0)), **pending}


def member_view(payload, ref, subject, policy, *, opened_at=None, at=None):
    kind, fields, scopes = policy['kind'], policy['inputs'], payload['scopes']
    hedge = kind == 'POSITION' and subject == 'existing-position'
    item = scopes.get('main_spot', {})
    status = item.get('status', 'UNAVAILABLE')
    last = item if status == 'CURRENT' else (item.get('last_success') or {})
    verified = last.get('verified_wallets', {})
    observed = underlying_positions(item['view'], payload.get('underlying_marks')) if status == 'CURRENT' else {}
    if hedge:
        assets = {'BTC'} | observed.keys()
    elif kind == 'MONTHLY':
        assets = set(fields.get('weights', {}))
    elif kind in ('TOPUP', 'PORTFOLIO'):
        assets = {a for basket in policy.get('baskets', {}).values() for a in basket['weights']}
    elif kind == 'OPPORTUNITY':
        assets = {fields.get('asset') or 'BTC'}
    else:
        return None
    if hedge or kind in ('TOPUP', 'MONTHLY', 'PORTFOLIO'):
        assets.update(payload.get('web', {}).get('overview', {}).get('assets', {}))
        assets.update(verified)
        assets.update(payload.get('bot_holdings', {}))
    out = {'status': status, 'as_of': item.get('as_of')}
    signature = {'status': status}
    if item.get('wallet_gaps'):
        out['wallet_gaps'] = signature['wallet_gaps'] = item['wallet_gaps']
    holdings = {a: observed.get(a, {'status': 'ZERO_IN_SCOPE' if status == 'CURRENT' else 'UNKNOWN'})
                for a in sorted(assets | observed.keys())}
    if status == 'CURRENT':
        priced = {a: Decimal(b['priced_value_usdt']) for a, b in observed.items()}
        subtotal = sum(priced.values(), Decimal(0))
        incomplete = [a for a, b in observed.items() if not b['fully_valued']]
        out.update(unit='UNDERLYING_ASSET', priced_spot_subtotal_usdt=number(subtotal), unpriced_assets=incomplete,
                   share_of_priced_spot_pct={a: number(priced.get(a, 0) * 100 / subtotal)
                                             for a in holdings if a not in incomplete} if subtotal > 0 else {})
        # A transfer between equivalent forms and a price refresh do not change the holding.
        signature['holdings'] = {a: {k: v for k, v in b.items() if k in ('known_quantity', 'quantity', 'restricted')}
                                 for a, b in observed.items()}
    else:
        old = item.get('last_success')
        out['last_success_at'] = old['as_of'] if old else None
    view = {'assets': sorted(assets), 'holdings': holdings, 'native_spot': spot_evidence(scopes, holdings),
            'accounts': {'main_spot': out}}
    stable = {'assets': sorted(assets), 'accounts': {'main_spot': signature}}
    if last.get('view'):
        out['funding_available'] = {asset: row['free'] for asset, row in last['view']['balances'].items()
                                    if asset not in SPOT_EARN_ASSETS}
        out['funding_as_of'] = last['as_of']
        stable['available'] = {a: out['funding_available'].get(a) for a in assets}
    web = payload.get('web', {})
    if web.get('overview') or verified or payload.get('bot_holdings') or not hedge:
        if not observed and last.get('view'):
            for asset, old in underlying_positions(last['view']).items():
                holdings[asset] = {**old, 'as_of': last['as_of'], 'source': 'LAST_MAIN_SPOT'}
        cached = web.get('overview', {})
        for asset in assets:
            row = cached.get('assets', {}).get(asset)
            if asset in payload.get('bot_holdings', {}):
                holdings[asset] = dict(payload['bot_holdings'][asset])
            elif row or asset in verified:
                holdings[asset] = binance_ledger.portfolio_holding(asset, row, last)
        if payload.get('trading_bots_refresh'):
            view['accounts']['trading_bots'] = payload['trading_bots_refresh']
        if cached:
            view['accounts']['web_overview'] = {
                'as_of': cached['as_of'], 'last_complete_at': cached['last_complete_at'],
                'holdings': {a: cached['assets'][a] for a in assets if a in cached['assets']},
                'threshold_pending': sorted(assets.intersection(cached.get('threshold_pending', [])))}
        stable['web_holdings'] = {
            a: {'quantity': holdings[a]['quantity'], 'basis': holdings[a]['quantity_basis'],
                'wallets': {k: {field: v[field] for field in ('quantity', 'available') if field in v}
                            for k,v in holdings[a]['wallets'].items()}}
            for a in assets if a in verified or a in cached.get('assets', {}) or a in payload.get('bot_holdings', {})}
        if kind == 'PORTFOLIO':
            stable['holding_values'] = {a: {k: row[k] for k in ('value_usd',) if k in row}
                                        for a, row in cached.get('assets', {}).items()}
        for a,row in holdings.items():
            cost = payload.get('cost_account',{}).get('positions',{}).get(a)
            if cost:
                row['acquisition_cost'] = cost
        stable['account_quality'] = {a: {
            **{k: c.get(k) for k in ('quantity', 'known_quantity', 'unknown_quantity', 'gap', 'priced_cost_quantity', 'open_cost_usd')},
            'quality': {part: {k: value for k, value in status.items() if k != 'as_of'}
                        for part, status in c.get('quality', {}).items()}}
            for a, c in payload.get('cost_account', {}).get('positions', {}).items() if a in assets}
        stable['basis_revision'] = BASIS_REVISION
        view['holdings'] = holdings
        view['native_spot'] = spot_evidence(scopes, holdings)
    if hedge:
        # Separate the observed spot exposure from the unobserved futures position.
        view.update(account='MAIN', wallet='USDⓈ-M', instrument='BTCUSDT',
                    status='UNKNOWN', coverage='MAIN_SPOT_ONLY')
        view.update(position_evidence(web, opened_at, at))
        view['futures_refresh'] = futures_refresh(web, opened_at, at, pinned=True, gap=payload.get('futures_check'),
                                                  local_check=payload.get('local_check'))
        if view['coverage'] == 'MAIN_API_AS_OF':
            view['futures_refresh']['btc_exposure'] = _btc_exposure(view, web, opened_at, at)
        stable['position_observation'] = view.get('position_observation')
        stable['last_verified_position'] = view.get('last_verified_position')
        stable['position_coverage'] = view['coverage']
        stable['futures_refresh'] = view['futures_refresh']
    funds = policy.get('planning_funds')
    if funds is not None:
        view['planning_funds'] = funds
        stable['planning_funds'] = {k: funds[k] for k in
                                    ('complete', 'total_usd', 'pool', 'balances', 'eligible', 'monthly', 'basket_values_usd', 'floating_pnl_usd',
                                     'funding_coverage', 'exposures', 'scheduled_dates', 'cash_events', 'cost_account',
                                     'prior_quantity_times') if k in funds}
        if 'wallet_mark' in funds:
            stable['planning_funds']['wallet_mark'] = {k: funds['wallet_mark'][k]
                                                        for k in ('basis', 'asset_count', 'total_usd', 'usd_per_unit')}
        if policy['kind'] == 'TOPUP':
            pending = funds.get('spot_settlement', {})
            stable['settlement_evidence'] = fingerprint(encode({
                k: pending.get(k) for k in ('open', 'coverage', 'in_transit', 'unresolved', 'locked')}))
        if policy['kind'] == 'TOPUP' and funds.get('spot_fees'):
            stable['planning_funds']['spot_fees'] = funds['spot_fees']
        if funds.get('pool'):
            pool = funds['pool']
            # The mandate owns the horizon. Its monetary effect already binds
            # each currency, amount and date below. Do not classify a derived
            # count as a changed account, but retain incomplete coverage.
            derived = {'eligible_as_of', 'quality', 'reserve_periods'}
            calendar = {unit: len(days) for unit, days in (funds.get('scheduled_dates') or {}).items()}
            if calendar and pool.get('reserve_calendar') == calendar:
                derived.add('reserve_calendar')
            stable['planning_funds']['pool'] = {k: v for k, v in pool.items() if k not in derived}
            stable['planning_funds']['pool']['quality'] = {k: v for k, v in pool.get('quality', {}).items() if k != 'as_of'}
        if funds.get('cost_account'):
            cost=funds['cost_account']
            cost_fields = ('quantity', 'known_quantity', 'unknown_quantity', 'gap', 'priced_cost_quantity',
                           'open_cost', 'open_cost_usd', 'known_unrealized_usd', 'missing_valuation_pair')
            if policy['kind'] == 'TOPUP':
                cost_fields += ('last_observed_purchase', 'last_reconciled_basis')
            stable['planning_funds']['cost_account']={
                'status':cost['status'],'positions':{a:{k:p[k] for k in cost_fields if k in p}
                    for a,p in cost['positions'].items()}}
    return {'snapshot': ref, 'basis': fingerprint(encode(stable)), **view}


def same_member_facts(payload, policy):
    previous = payload.get('account_basis') or {}
    # A decision made with agent balances cannot be reused from a recomputation of its main-only subset.
    return (previous.get('basis_revision') == BASIS_REVISION
            and previous.get('basis') == policy['account_view']['basis'])
