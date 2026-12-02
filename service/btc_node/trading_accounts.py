"""Account-scoped Binance observations for the personal allocation phase."""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .codec import Conflict, encode, fingerprint, millis
from .entities import Entities

# Each call and its account identity are fixed, including the isolated-margin lookup.
READS = {
    'main_spot': ('sub_account.getMainAccountAsset', {'quoteAsset': 'USDT'}),
    'agent_spot': ('spot.getAccount', {}),
    'agent_usds': ('futures_usds.accountInformationV3', {}),
    'agent_btcusdt': ('futures_usds.positionInformationV2', {'symbol': 'BTCUSDT'}),
    'agent_coin': ('futures_coin.accountInformation', {}),
    'agent_cross': ('margin.queryCrossMarginAccountDetails', {}),
    'agent_isolated': ('tool_execute', {'toolName': 'margin.queryIsolatedMarginAccountInfo', 'arguments': {}}),
    'agent_wallets': ('wallet.queryUserWalletBalance', {'quoteAsset': 'USDT'}),
}
OWNER = 'trading/accounts/binance'
CASH = {'USDT', 'USDC', 'FDUSD', 'USD'}
SPOT = ('free', 'locked')
MARGIN = ('free', 'locked', 'borrowed', 'interest', 'netAsset')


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


def balances(values, fields):
    result = {}
    for row in rows(values):
        name = label(row, 'asset')
        if name in result:
            raise ValueError('duplicate account asset')
        result[name] = amounts(row, fields)
    return {k: v for k, v in result.items() if any(Decimal(i) for i in v.values())}


def positions(values, *, dedicated=False):
    result = []
    for row in rows(values):
        symbol, side = label(row, 'symbol'), label(row, 'positionSide')
        if side not in {'BOTH', 'SHORT', 'LONG'} or dedicated and symbol != 'BTCUSDT':
            raise ValueError('unexpected futures instrument or side')
        amount = number(row['positionAmt'])
        if dedicated or Decimal(amount):
            result.append({'symbol': symbol, 'side': side, 'quantity': amount,
                           **amounts(row, [k for k in ('entryPrice', 'notional', 'notionalValue') if k in row])})
    keys = [(r['symbol'], r['side']) for r in result]
    if len(keys) != len(set(keys)):
        raise ValueError('duplicate futures position')
    return sorted(result, key=lambda r: (r['symbol'], r['side']))


def read_scope(scope, response):
    if response.get('isError') is True:
        raise ValueError('connector rejected account read')
    raw = response.get('structuredContent')
    if raw is None:
        blocks = response['content']
        if len(blocks) != 1 or blocks[0]['type'] != 'text':
            raise ValueError('missing account result')
        raw = json.loads(blocks[0]['text'])
    if scope == 'main_spot':
        result = {}
        for row in rows(raw['assetInfoList']):
            name = label(row, 'asset')
            if name in result:
                raise ValueError('duplicate main spot asset')
            balance = amounts(row, (*SPOT, 'freeze', 'withdrawing', 'ipoable'))
            valuation = amounts(row, ('valuation', 'availableValuation', 'assetToQuoteAssetExchangeRate'))
            priced = Decimal(valuation['assetToQuoteAssetExchangeRate']) > 0
            if any(Decimal(x) for x in balance.values()) or Decimal(valuation['valuation']):
                result[name] = {**balance, 'quote': 'USDT', 'valuation_status': 'PRICED' if priced else 'UNPRICED',
                                'valuation': valuation['valuation'] if priced else None,
                                'available_valuation': valuation['availableValuation'] if priced else None}
        return {'balances': result}
    if scope == 'agent_spot':
        return {'balances': balances(raw['balances'], SPOT)}
    if scope in ('agent_usds', 'agent_coin'):
        return {'balances': balances(raw['assets'], ('walletBalance', 'availableBalance', 'unrealizedProfit')),
                'positions': positions(raw['positions']),
                'quantity_unit': 'CONTRACTS' if scope == 'agent_coin' else 'BASE_ASSET'}
    if scope == 'agent_btcusdt':
        return {'positions': positions(raw, dedicated=True), 'quantity_unit': 'BTC'}
    if scope in ('agent_cross', 'agent_isolated'):
        totals = amounts(raw, ('totalAssetOfBtc', 'totalLiabilityOfBtc', 'totalNetAssetOfBtc'))
        if scope == 'agent_cross':
            return {'totals_btc': totals, 'balances': balances(raw['userAssets'], MARGIN)}
        pairs = {}
        for row in rows(raw['assets']):
            symbol = label(row, 'symbol')
            if symbol in pairs:
                raise ValueError('duplicate isolated pair')
            pairs[symbol] = balances([row['baseAsset'], row['quoteAsset']], MARGIN)
        return {'totals_btc': totals, 'pairs': {k: v for k, v in pairs.items() if v}}
    wallets = {}
    for row in rows(raw):
        name = label(row, 'walletName')
        if name in wallets:
            raise ValueError('duplicate wallet')
        wallets[name] = number(row['balance'])
    return {'quote': 'USDT', 'wallet_balances': wallets}


def run_reference(db, run, *, require=True):
    from .trading import material
    ref = material(db, run).get('account_snapshot')
    if ref or not require:
        return ref
    config_path = db.settings.get('host_node_config')
    if config_path and json.loads(Path(config_path).read_bytes()).get('binance_account'):
        raise Conflict('read trading.personal through the native host to capture this run account scopes')
    return None


def owner(db):
    from . import trading_policy
    try:
        document = (trading_policy._source_directory(db) / trading_policy.NAMES[0]).read_text()
    except FileNotFoundError:
        return 'UNKNOWN'
    choices = set(re.findall(r'^原 BTCUSDT 保护性空单所属币安账户[：:]\s*(主账户|子账户)[。.]?\s*$', document, re.M))
    return {'主账户': 'MAIN', '子账户': 'AGENTIC'}.get(next(iter(choices)), 'UNKNOWN') if len(choices) == 1 else 'UNKNOWN'


def import_snapshot(db, run, material):
    from .trading import material_key, reference
    if material.get('account_snapshot'):
        return material['account_snapshot']
    bridge = Path(db.settings.get('native_facts_dir', '/run/btc/facts'))
    path = bridge / 'accounts' / (fingerprint(run['ref'].encode()) + '.json')
    receipt = json.loads(path.read_bytes())
    if (receipt['run'] != run['ref'] or receipt['release'] != run['method_version']
            or set(receipt['scopes']) != READS.keys()):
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
        if item['status'] == 'CURRENT' and isinstance(item.get('view'), dict):
            scopes[name] = item
        elif item['status'] == 'UNAVAILABLE':
            old = prior.get(name, {})
            last = {k: old[k] for k in ('as_of', 'view')} if old.get('status') == 'CURRENT' else old.get('last_success')
            scopes[name] = {**item, 'last_success': last}
        else:
            raise ValueError('invalid scope receipt')
    payload = {'connector': 'Binance Account', 'position_owner': owner(db), 'scopes': scopes}
    objects.put({'kind': 'FACT_PROJECTION', 'object_id': OWNER, 'scope': 'PERSONAL',
                 'payload': payload, 'source_ref': run['ref'], 'method_version': run['method_version'],
                 'observed_at': max((s['as_of'] for s in scopes.values()), key=millis),
                 'known_at': run['known_at'], 'change_reason': 'Read the separately identified Binance account scopes'},
                expected_version=previous['version'] if previous else 0, trusted_projection=True)
    ref = reference(objects.get('FACT_PROJECTION', OWNER))
    db.metadata(material_key(run['ref']), {**material, 'account_snapshot': ref}, write=True)
    return ref


def snapshot(db, ref):
    if ref:
        record = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
        if not record or record['digest'] != ref['digest']:
            raise Conflict('the run account snapshot changed')
        return record['payload']


def short_status(scopes):
    candidates = []
    for name in ('agent_btcusdt', 'agent_usds'):
        item = scopes[name]
        if item['status'] != 'CURRENT':
            continue
        positions = [p for p in item['view']['positions'] if p['symbol'] == 'BTCUSDT']
        short = next((p for p in positions if p['side'] == 'SHORT' or
                      p['side'] == 'BOTH' and Decimal(p['quantity']) < 0), None)
        if short and Decimal(short['quantity']):
            candidates.append(('PRESENT', short))
        elif name == 'agent_usds' or any(p['side'] in ('SHORT', 'BOTH') for p in positions):
            candidates.append(('ABSENT', None))
    if not candidates or len({(s, p['quantity'] if p else None) for s, p in candidates}) > 1:
        return {'status': 'UNKNOWN'}
    state, pos = candidates[0]
    return {'status': state, **({'quantity_btc': pos['quantity'], 'exchange_entry_price': pos.get('entryPrice')} if pos else {})}


def exposure(scope, current, assets):
    """Keep collateral, positions, margin liabilities and wallet totals in their own units."""
    relevant = assets | CASH
    if scope == 'agent_wallets':
        values = current['wallet_balances']
        return ({'quote': current['quote'], 'summary_only': values},
                {'nonzero_wallets': sorted(k for k, v in values.items() if Decimal(v)), 'covered': sorted(values)})
    if scope == 'agent_isolated':
        pairs = {k: b for k, b in current['pairs'].items() if b.keys() & relevant}
        return {'pairs': pairs}, {'pairs': pairs}
    selected = {a: b for a, b in current['balances'].items() if a in relevant}
    if scope == 'agent_cross':
        return {'balances': selected}, {'balances': selected}
    contracts = [p for p in current['positions'] if any(re.match(re.escape(a) + r'(?:USDT|USD|USDC)(?:_|$)', p['symbol'])
                 for a in assets)]
    basis = {'balances': {a: {k: v for k, v in b.items() if k != 'unrealizedProfit'} for a, b in selected.items()},
             'positions': [{k: v for k, v in p.items() if k not in ('notional', 'notionalValue')} for p in contracts]}
    return {'balances': selected, 'positions': contracts, 'quantity_unit': current['quantity_unit']}, basis


def member_view(payload, ref, subject, policy):
    kind, fields, scopes = policy['kind'], policy['inputs'], payload['scopes']
    if kind == 'POSITION' and subject == 'existing-position':
        account = payload['position_owner']
        bound = short_status(scopes) if account == 'AGENTIC' else {'status': 'UNKNOWN'}
        view = {'account': account, 'wallet': 'USDⓈ-M', 'instrument': 'BTCUSDT', **bound}
        if account == 'MAIN':
            view['coverage'] = 'MAIN_SPOT_ONLY'
        stable = view
    else:
        assets = set(fields.get('weights', {})) if kind == 'MONTHLY' else {fields.get('asset') or 'BTC'} if kind == 'OPPORTUNITY' else set()
        if not assets.intersection({'BTC', 'BNB', 'XAUT'}):
            return None
        view = {'assets': sorted(assets), 'accounts': {}}
        stable = {'assets': sorted(assets), 'accounts': {}}
        for key in (k for k in READS if k != 'agent_btcusdt'):
            item = scopes[key]
            out = {'status': item['status']}
            signature = dict(out)
            if item['status'] == 'CURRENT' and key not in ('main_spot', 'agent_spot'):
                detail, basis = exposure(key, item['view'], assets)
                out.update(detail)
                signature.update(basis)
            elif item['status'] == 'CURRENT':
                # Other spot positions contribute to the account denominator even when the basket never buys them.
                shown = item['view']['balances']
                out.update(balances=shown, unit='NATIVE_ASSET')
                if key == 'main_spot':
                    priced = {a: b['valuation'] for a, b in shown.items() if b['valuation_status'] == 'PRICED'}
                    out.update(priced_spot_subtotal_usdt=number(sum(map(Decimal, priced.values()), Decimal(0))),
                               unpriced_assets=sorted(shown.keys() - priced.keys()))
                signature['balances'] = {a: {k: v for k, v in b.items() if k not in ('valuation', 'available_valuation')}
                                         for a, b in shown.items()}
            else:
                old = item.get('last_success')
                out['last_success_at'] = old['as_of'] if old else None
            view['accounts'][key], stable['accounts'][key] = out, signature
    return {'snapshot': ref, 'basis': fingerprint(encode(stable)), **view}

def same_member_facts(db, payload, policy):
    view, previous = policy['account_view'], payload.get('account_basis') or {}
    if previous.get('basis') == view['basis']:
        return True
    if previous.get('basis_revision') is None and previous.get('snapshot'):
        # The first receipt already contained every spot balance and the priced subtotal.
        # Compare those original quantities under the expanded projection before requesting a new decision.
        ref = previous['snapshot']
        prior = member_view(snapshot(db, ref), ref, payload['subject'], policy)
        return prior is not None and prior['basis'] == view['basis']
    return False
