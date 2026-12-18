"""Account-scoped Binance observations for the personal allocation phase."""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import binance_ledger
from .binance_ledger import MAIN_POSITION_SOURCES
from .codec import Conflict, encode, fingerprint, millis
from .entities import Entities

# The agent account is the credential for this explicitly main-account read.
READS = {'main_spot': ('sub_account.getMainAccountAsset', {'quoteAsset': 'USDT'})}
# These are outcomes of an attempted read, never substitutes for a position or a fill.
WEB_GAPS = {
    'VERIFICATION_REQUIRED': '币安网页要求本人安全验证',
    'LOGIN_REQUIRED': '币安主账户网页需要重新登录',
    'IDENTITY_UNAVAILABLE': '网页未能核对主账户身份',
    'ACCOUNT_MISMATCH': '网页账户与原主账户不符',
    'BROWSER_UNAVAILABLE': '本轮无法使用已登录的桌面浏览器',
    'POSITIONS_INCOMPLETE': '网页未能完整读取合约仓位',
    'IMPORT_FAILED': '本机未确认收到新仓位',
}
OVERVIEW_GAPS = (set(WEB_GAPS) - {'POSITIONS_INCOMPLETE'}) | {'OVERVIEW_INCOMPLETE'}
LEGACY_SCOPES = frozenset({'main_spot', 'agent_spot', 'agent_usds', 'agent_btcusdt', 'agent_coin',
                           'agent_cross', 'agent_isolated', 'agent_wallets'})
OWNER = 'trading/accounts/binance'
BASIS_REVISION = 12
BOT_WALLET = '交易机器人'
STABLECOINS = ('USDC', 'USDT')
STABLE_POOL = 'USDC+USDT'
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


def spot_fees_refresh(web, policies, products, at):
    """Only refresh the dated spot pairs used for active original-weight recovery comparisons."""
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
    missing = [f'{asset}_{unit}' for asset, unit in sorted(pairs)
               if not binance_ledger.current_spot_fee(fees.get(asset + unit), at)]
    return {'next': 'CHECK_MAIN_WEB' if missing else 'READY' if pairs else 'NOT_TRACKED', 'pairs': missing}


def trading_bots_refresh(ledger, material, at):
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
    for row in ledger.get('finance', {}).get('bot_trades', {}).get('records', {}).values():
        asset = row['asset']
        if asset in instruments:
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
    kinds = products(ledger)
    # A confirmed US share and the bStock carry related risk, but separate
    # prices, settlement units and ownership. Never use one as a price proxy.
    related = {a: ref['symbol'] for a, ref in underlying.items() if ref['market'] == 'US'
               and kinds.get(ref['symbol']) == 'EQUITY' and Decimal(rows.get(ref['symbol'], {}).get('quantity', '0')) > 0}
    return {'next': 'CHECK_MAIN_WEB' if gaps else 'READY' if selected else 'NOT_TRACKED',
            'observations': selected, 'gaps': gaps, 'web_fallback': fallback,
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


def _account_sources(db, run, material, *, preview=False):
    """Read the same original main-spot evidence at preview and at binding."""
    bridge = Path(db.settings.get('native_facts_dir', '/run/btc/facts'))
    path = bridge / 'accounts' / (fingerprint(run['ref'].encode()) + '.json')
    if preview:
        try:
            receipt = json.loads(path.with_suffix('.spot').read_bytes())
        except FileNotFoundError:
            if not path.exists():
                return None
            receipt = json.loads(path.read_bytes())
    else:
        receipt = json.loads(path.read_bytes())
    if (receipt['run'] != run['ref'] or receipt['release'] != run['method_version']
            or receipt['scopes'].keys() not in (READS.keys(), LEGACY_SCOPES)):
        raise Conflict('account receipt does not match this original run and its scopes')
    objects = Entities(db)
    previous = objects.get('FACT_PROJECTION', OWNER)
    prior = previous['payload']['scopes'] if previous else {}
    scopes = {}
    for name, (endpoint, arguments) in READS.items():
        item = receipt['scopes'][name]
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


def _spot_changes(overview, spot, previous):
    prior = (previous or {}).get('payload', {}).get('scopes', {}).get('main_spot', {})
    return binance_ledger.component_changes(overview, spot, prior)


def spot_totals_refresh(db, run, material, web, bots):
    """Only a newer aggregate can settle a changed component of an older total."""
    sources = _account_sources(db, run, material, preview=True)
    if not sources:
        return {'next': 'READ_MAIN_SPOT', 'gaps': {}}
    _, previous, scopes = sources
    spot = scopes['main_spot']
    overview = web.get('overview', {})
    spot['quantity_changes'] = _spot_changes(overview, spot, previous)
    current = spot if spot.get('view') else spot.get('last_success') or {}
    gaps = {}
    # Directly covered bot and spot components already have their own reconciliation.
    tracked = bots.get('observations', {}).keys() | bots.get('gaps', {}).keys()
    for asset, row in overview.get('assets', {}).items():
        if asset in tracked:
            continue
        holding = binance_ledger.portfolio_holding(asset, row, current)
        if holding['quantity_changed_since_valuation']:
            gaps[asset] = {'reason': 'WALLET_CHANGE_REQUIRES_RECONCILIATION',
                           'total_as_of': row['as_of'],
                           'changed_as_of': (holding.get('component_change') or current)['as_of']}
    if spot['status'] != 'CURRENT' and not (overview.get('complete') and overview.get('unfiltered')
                                            and millis(overview['as_of']) >= millis(spot['as_of'])):
        # A total can be recovered from the web. It cannot establish spendable spot cash.
        return {'next': 'CHECK_MAIN_WEB', 'gaps': gaps, 'reason': 'MAIN_SPOT_UNAVAILABLE',
                'main_spot': spot['status'], 'as_of': spot['as_of']}
    return {'next': 'CHECK_MAIN_WEB' if gaps else 'READY', 'gaps': gaps,
            'main_spot': spot['status'], 'as_of': spot['as_of']}


def import_snapshot(db, run, material):
    from .trading import material_key, reference
    if material.get('account_snapshot'):
        return material['account_snapshot']
    receipt, previous, scopes = _account_sources(db, run, material)
    objects = Entities(db)
    payload = {'connector': 'Binance Account', 'position_owner': 'MAIN', 'scopes': scopes}
    if 'overview_check' in receipt:
        if receipt['overview_check'] not in OVERVIEW_GAPS:
            raise ValueError('invalid outcome of main account overview check')
        payload['overview_check'] = receipt['overview_check']
    if 'local_check' in receipt:
        if not valid_local_check(receipt['local_check']):
            raise ValueError('invalid outcome of local futures check')
        payload['local_check'] = receipt['local_check']
    if 'futures_check' in receipt:
        if receipt['futures_check'] not in WEB_GAPS:
            raise ValueError('invalid outcome of main account browser check')
        payload['futures_check'] = receipt['futures_check']
    web = objects.get('FACT_PROJECTION', binance_ledger.OWNER, as_of=run['known_at'])
    if web:
        scopes['main_spot']['quantity_changes'] = _spot_changes(
            web['payload'].get('overview', {}), scopes['main_spot'], previous)
        payload['web_snapshot'] = reference(web)
        payload['web'] = binance_ledger.personal_view(web['payload'])
        payload['trading_bots_refresh'] = trading_bots_refresh(web['payload'], material, run['known_at'])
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
        for key, event in payload['web'].get('cash_events', {}).items():
            if event['kind'] != 'SPEND' or event.get('recommendation'):
                continue
            uses = set()
            for purpose in ('topup', 'monthly'):
                fact = objects.get('FACT_PROJECTION', 'confirmed:OPERATIONS:' + purpose + '/' + key, as_of=run['known_at'])
                data = (fact or {}).get('payload', {})
                use = data.get('fields', {}).get('recommendation')
                if isinstance(use, str) and use and any(ref.get('file') == '操作记录.md' and
                        key in ref.get('quote', '') and use in ref['quote'] for ref in data.get('source_refs', ())):
                    uses.add(use)
            if len(uses) == 1:
                event['recommendation'] = uses.pop()
    current = scopes['main_spot']
    if current['status'] == 'CURRENT' and 'LDBTC' in current['view']['balances']:
        mark = frozen_btc_mark(db.value(material['market']), material['market'])
        if mark:
            payload['underlying_marks'] = {'BTC': mark}
    objects.put({'kind': 'FACT_PROJECTION', 'object_id': OWNER, 'scope': 'PERSONAL',
                 'payload': payload, 'source_ref': run['ref'], 'method_version': run['method_version'],
                 'observed_at': max((s['as_of'] for s in scopes.values()), key=millis),
                 'known_at': run['known_at'], 'change_reason': 'Read main account spot through the Binance account connector'},
                expected_version=previous['version'] if previous else 0, trusted_projection=True)
    ref = reference(objects.get('FACT_PROJECTION', OWNER))
    db.metadata(material_key(run['ref']), {**material, 'account_snapshot': ref}, write=True)
    return ref


def snapshot(db, ref):
    if ref:
        record = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
        if not record or record['digest'] != ref['digest']:
            raise Conflict('the run account snapshot changed')
        original = record['payload']
        web = original.get('web', {})
        return {**original, 'web':{**web,'overview':binance_ledger.decision_overview(web.get('overview',{}))},
                'position_owner': 'MAIN',
                'scopes': {k: v for k, v in original['scopes'].items() if k in READS}}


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
              'missing_valuation_pair', 'gap', 'missing_history', 'last_reconciled_basis', 'cost_through',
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
            take = min(remaining, Decimal(src.get('redeemable') or 0), Decimal(src.get('included') or 0))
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


def cash_observation(payload):
    """Use one observed cohort. A later partial wallet never preserves older cash."""
    spot = payload.get('scopes', {}).get('main_spot', {})
    unavailable = spot.get('status') not in (None, 'CURRENT')
    failed_at = spot.get('requested_at') or spot.get('as_of')
    if spot.get('status') != 'CURRENT':
        spot = {}
    flexible = payload.get('web', {}).get('flexible', {})
    limits = payload.get('web', {}).get('flexible_available') or {}
    times = [r['as_of'] for u, r in flexible.items() if u in STABLECOINS and r.get('as_of')]
    if limits:
        times.append(limits['as_of'])
    if spot.get('view'):
        times.append(spot['as_of'])
    if not times:
        return {}, None
    at = max(times, key=millis)
    if unavailable and (not failed_at or millis(at) <= millis(failed_at)):
        # A failed new observation cannot certify that older cash remains spendable.
        # Historical totals remain in the account view, outside the current floor.
        return {}, None
    native = bool(spot.get('view') and millis(spot['as_of']) == millis(at))
    balances = spot.get('view', {}).get('balances', {})
    result = {}
    for unit in STABLECOINS:
        detail = limits.get('balances', {}).get(unit)
        # A product's total and an enabled button do not prove the amount available.
        # Keep both observation times if another source changed during this check.
        observations = (spot.get('as_of'), failed_at, flexible.get(unit, {}).get('as_of'))
        current = (detail and millis(limits['as_of']) == millis(at)
                   and all(millis(x) <= millis(detail['as_of']) for x in observations if x))
        if current:
            earn = min(Decimal(detail['available']), Decimal(detail['daily_limit']))
            free = Decimal(balances.get(unit, {}).get('free', '0')) if native else None
            result[unit] = {'spot_free': number(free) if native else None, 'spot_as_of': at if native else None,
                            'redeemable': number(earn), 'earn_as_of': detail['as_of'],
                            'earn_source': 'FLEXIBLE_AVAILABLE', 'included': number(earn + (free or 0)),
                            'transferable_wallets': {}, 'coverage': 'OBSERVED_COMPONENTS' if native else 'FLEXIBLE_ONLY'}
        elif native:
            free = Decimal(balances.get(unit, {}).get('free', '0'))
            earn = Decimal(balances.get('LD' + unit, {}).get('free', '0'))
            result[unit] = {'spot_free': number(free), 'spot_as_of': at,
                            'redeemable': number(earn), 'earn_as_of': at,
                            'earn_source': 'OBSERVED_COMPONENT', 'included': number(free + earn),
                            'transferable_wallets': {}, 'coverage': 'OBSERVED_COMPONENTS'}
        else:
            result[unit] = {'spot_free': None, 'spot_as_of': None, 'redeemable': None,
                            'earn_as_of': None, 'earn_source': None, 'included': None,
                            'transferable_wallets': {}, 'coverage': 'UNOBSERVED_IN_COHORT'}
        if detail:
            result[unit]['last_flexible_check'] = {**detail, 'used': bool(current)}
    return result, at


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
    balances, eligible, wallets, observed_at, coverage, unit_usd = {}, {}, {}, {}, {}, {}
    spot_rows = spot.get('view', {}).get('balances', {})
    cash_sources, cash_at = cash_observation(payload)
    web = payload.get('web', {})
    for unit in dict.fromkeys((*STABLECOINS, *scheduled)):
        row = rows.get(unit, {})
        holding = binance_ledger.portfolio_holding(unit, row, spot) if row else {}
        parts = holding.get('wallets', {})
        wallets[unit] = parts
        absent = not row and latest.get('complete') and latest.get('unfiltered')
        balances[unit] = holding.get('quantity', '0' if absent else None)
        if row and Decimal(row['quantity']) > 0:
            unit_usd[unit] = number(Decimal(row['value_usd']) / Decimal(row['quantity']))
        source = cash_sources.get(unit, {})
        eligible[unit] = source.get('included')
        observed_at[unit] = source.get('spot_as_of') or source.get('earn_as_of')
        coverage[unit] = False  # Components do not establish full-wallet coverage.
    dates = {}
    for unit in STABLECOINS:
        for day, amount in (schedule or {}).get(unit, {}).items():
            dates[day] = dates.get(day, Decimal(0)) + Decimal(amount)
    known = [Decimal(eligible[u]) for u in STABLECOINS if eligible[u] is not None]
    rates = {u: {k: v[k] for k in ('quantity', 'as_of', 'apr_pct', 'rate_type', 'base_apr_pct', 'bonus_tiers') if k in v}
             for u, v in web.get('flexible', {}).items() if u in STABLECOINS and v.get('apr_pct') is not None}
    total_rows = overview.get('assets', {})
    has_total = overview.get('unfiltered') or all(u in total_rows for u in STABLECOINS)
    pool = {
        'currency': STABLE_POOL,
        'balance': number(sum(Decimal(total_rows.get(u, {}).get('quantity', '0')) for u in STABLECOINS)) if has_total else None,
        'balance_as_of': overview.get('as_of'),
        'eligible': number(sum(known)) if known else None,
        'complete': all(coverage[u] for u in STABLECOINS),
        'monthly': number(sum(scheduled.get(u, Decimal(0)) for u in STABLECOINS)),
        'scheduled_dates': {day: number(amount) for day, amount in sorted(dates.items())},
        'outstanding': '0',
        'cash_yields': rates,
        'eligible_as_of': cash_at,
        'observation_basis': 'SINGLE_COHORT_COMPONENTS',
        'quality': {'status': 'CONFIRMED_COMPONENTS' if known else 'UNKNOWN', 'as_of': cash_at},
    }
    values = {a: Decimal(row['value_usd']) for a, row in rows.items()}
    effective = {}
    for asset, holding in payload.get('bot_holdings', {}).items():
        position = payload['cost_account']['positions'].get(asset, {})
        price, quantity = position.get('price_usd'), holding['quantity']
        values[asset] = (Decimal(quantity) * Decimal(price)
                         if quantity is not None and price is not None else None)
        effective[asset] = {'quantity_as_of': holding.get('as_of'), 'mark_as_of': position.get('mark_as_of'),
                            'basis': holding['quantity_basis']}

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
    from .binance_costs import dollar_mark
    marks=payload.get('valuation_marks',{})
    fx={unit:{'price_usd':number(mark[0]),'as_of':mark[1]} for unit in set(scheduled) | set(STABLECOINS)
        if (mark:=dollar_mark(unit,marks))}
    return {'ledger': payload.get('web_snapshot'), 'cost_account':cost,'valuation_fx':fx, 'valuation_as_of': overview.get('as_of'),
            'complete': overview.get('total_usd') is not None, 'total_usd': overview.get('total_usd'),
            'balances': balances, 'wallets': wallets, 'eligible': eligible, 'eligible_as_of': observed_at,
            'cash_sources': cash_sources, 'pool': pool, 'spot_fees': web.get('spot_fees', {}),
            'funding_coverage': coverage, 'usd_per_unit': unit_usd, 'exposures': exposures,
            'scheduled_dates': schedule or {}, 'cash_events': web.get('cash_events', {}),
            'cash_yield': rates,
            'monthly': {unit: number(amount) for unit, amount in scheduled.items()},
            'floating_pnl_usd': {a: row['known_unrealized_usd'] for a,row in cost['positions'].items() if 'known_unrealized_usd' in row},
            **({'bot_valuation_basis': effective} if effective else {}),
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
        'IMPORTED', 'NOT_CONFIGURED', 'KEYCHAIN_LOCKED', 'KEYCHAIN_UNAVAILABLE', 'INVALID_CREDENTIAL',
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
    result = {'next': 'PINNED' if pinned else 'READY' if observed else 'CHECK_MAIN_WEB',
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
        for field in ('commission_quote', 'usdt_balance'):
            quote = api.get(field) or {}
            if quote.get('requested_at') and millis(quote['requested_at']) < millis(opened_at):
                api = {k: v for k, v in api.items() if k != field}
        if millis(opened_at) <= millis(api['completed_at']):
            result['readonly_api'] = api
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
    # Both lists cover all symbols. Other contracts or pending orders require separate exposure attribution.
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
                or (data.get('execution_check') or {}).get('partial') is not False
                or (data.get('last_trade_at') and millis(data['last_trade_at']) >= millis(start))):
            return {'gap': 'CHECK_BOTH_FUTURES_WALLETS'}
        for name in ('positions', 'open', 'conditional'):
            part = data.get(name) or {}
            expected = count if name == 'positions' else 0
            if ('gap' in part or any(type(part.get(k)) is not int or part[k] != expected
                                     for k in ('count', 'target_count'))
                    or not part.get('as_of') or not millis(start) <= millis(part['as_of']) <= millis(completed)):
                return {'gap': 'CHECK_OTHER_POSITIONS_AND_ORDERS'}
    return {'spot_btc': number(spot), 'spot_as_of': holding['as_of'],
            'wallets_reconciled': holding.get('wallets_reconciled_at_web_capture') is True,
            'short_btc': number(short), 'short_as_of': position['as_of'],
            'uncovered_btc': number(max(spot - short, 0)), 'excess_short_btc': number(max(short - spot, 0))}


def member_view(payload, ref, subject, policy, *, opened_at=None, at=None):
    kind, fields, scopes = policy['kind'], policy['inputs'], payload['scopes']
    hedge = kind == 'POSITION' and subject == 'existing-position'
    item = scopes.get('main_spot', {})
    status = item.get('status', 'UNAVAILABLE')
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
        assets.update(payload.get('bot_holdings', {}))
    out = {'status': status, 'as_of': item.get('as_of')}
    signature = {'status': status}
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
    last = item if status == 'CURRENT' else (item.get('last_success') or {})
    if last.get('view'):
        out['funding_available'] = {asset: row['free'] for asset, row in last['view']['balances'].items()
                                    if asset not in SPOT_EARN_ASSETS}
        out['funding_as_of'] = last['as_of']
        stable['available'] = {a: out['funding_available'].get(a) for a in assets}
    web = payload.get('web', {})
    if web.get('overview') or payload.get('bot_holdings') or not hedge:
        if not observed and last.get('view'):
            for asset, old in underlying_positions(last['view']).items():
                holdings[asset] = {**old, 'as_of': last['as_of'], 'source': 'LAST_MAIN_SPOT'}
        cached = web.get('overview', {})
        for asset in assets:
            row = cached.get('assets', {}).get(asset)
            if asset in payload.get('bot_holdings', {}):
                holdings[asset] = dict(payload['bot_holdings'][asset])
            elif row:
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
            for a in assets if a in cached.get('assets', {}) or a in payload.get('bot_holdings', {})}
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
                                     'funding_coverage', 'exposures', 'scheduled_dates', 'cash_events', 'cost_account') if k in funds}
        if policy['kind'] == 'TOPUP' and funds.get('spot_fees'):
            stable['planning_funds']['spot_fees'] = funds['spot_fees']
        if funds.get('pool'):
            pool = funds['pool']
            stable['planning_funds']['pool'] = {k: v for k, v in pool.items() if k not in ('eligible_as_of', 'quality')}
            stable['planning_funds']['pool']['quality'] = {k: v for k, v in pool.get('quality', {}).items() if k != 'as_of'}
        if funds.get('cost_account'):
            cost=funds['cost_account']
            stable['planning_funds']['cost_account']={
                'status':cost['status'],'positions':{a:{k:p[k] for k in ('quantity','known_quantity','unknown_quantity',
                    'gap','priced_cost_quantity','open_cost','open_cost_usd','known_unrealized_usd','missing_valuation_pair') if k in p}
                    for a,p in cost['positions'].items()}}
    return {'snapshot': ref, 'basis': fingerprint(encode(stable)), **view}


def same_member_facts(payload, policy):
    previous = payload.get('account_basis') or {}
    # A decision made with agent balances cannot be reused from a recomputation of its main-only subset.
    return (previous.get('basis_revision') == BASIS_REVISION
            and previous.get('basis') == policy['account_view']['basis'])
