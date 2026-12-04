"""Account-scoped Binance observations for the personal allocation phase."""
from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .codec import Conflict, encode, fingerprint, millis
from .entities import Entities

# The agent account is the credential for this explicitly main-account read.
READS = {'main_spot': ('sub_account.getMainAccountAsset', {'quoteAsset': 'USDT'})}
LEGACY_SCOPES = frozenset({'main_spot', 'agent_spot', 'agent_usds', 'agent_btcusdt', 'agent_coin',
                           'agent_cross', 'agent_isolated', 'agent_wallets'})
OWNER = 'trading/accounts/binance'
BASIS_REVISION = 3
SPOT_FIELDS = ('free', 'locked', 'freeze', 'withdrawing', 'ipoable')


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
    result = {}
    for row in rows(raw['assetInfoList']):
        name = label(row, 'asset')
        if name in result:
            raise ValueError('duplicate main spot asset')
        balance = amounts(row, SPOT_FIELDS)
        valuation = amounts(row, ('valuation', 'availableValuation', 'assetToQuoteAssetExchangeRate'))
        priced = Decimal(valuation['assetToQuoteAssetExchangeRate']) > 0
        if any(Decimal(x) for x in balance.values()) or Decimal(valuation['valuation']):
            result[name] = {**balance, 'quote': 'USDT', 'valuation_status': 'PRICED' if priced else 'UNPRICED',
                            'valuation': valuation['valuation'] if priced else None,
                            'available_valuation': valuation['availableValuation'] if priced else None}
    return {'balances': result}


def run_reference(db, run, *, require=True):
    from .trading import material
    ref = material(db, run).get('account_snapshot')
    if ref or not require:
        return ref
    config_path = db.settings.get('host_node_config')
    if config_path and json.loads(Path(config_path).read_bytes()).get('binance_account'):
        raise Conflict('read trading.personal through the native host to capture this run account scopes')
    return None


def import_snapshot(db, run, material):
    from .trading import material_key, reference
    if material.get('account_snapshot'):
        return material['account_snapshot']
    bridge = Path(db.settings.get('native_facts_dir', '/run/btc/facts'))
    path = bridge / 'accounts' / (fingerprint(run['ref'].encode()) + '.json')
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
            last = {k: old[k] for k in ('as_of', 'view')} if old.get('status') == 'CURRENT' else old.get('last_success')
            scopes[name] = {**item, 'last_success': last}
        else:
            raise ValueError('invalid scope receipt')
    payload = {'connector': 'Binance Account', 'position_owner': 'MAIN', 'scopes': scopes}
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
        return {**original, 'position_owner': 'MAIN',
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


def adopted_spot_view(db, payload):
    account = payload.get('account_basis') or {}
    ref, policy = account.get('snapshot'), payload['policy']
    if ref and policy['kind'] in {'MONTHLY', 'OPPORTUNITY'}:
        return member_view(snapshot(db, ref), ref, payload['subject'], {'kind': policy['kind'], 'inputs': policy}) or {}
    return {}


_POLICY_EXPOSURE = re.compile(r'计划|政策|基准|目标配重|目标配比|拟配置|预定投入|scheduled|policy|target weight|planned', re.I)
_ACCOUNT_NAME = re.compile(r'主(?:账|帐)[户号]|子(?:账|帐)[户号]|(?:账|帐)户|钱包|main account|sub[ -]?account|account|wallet', re.I)
_HOLDING = r'(?:已有|已经持有|现有|持有|持仓为|实持|确有|账户有|可确认的?|已确认的?|已核实的?|存在|\bholds?|\bowns?|\balready has)'
_QUANTITY = r'(?:\s|(?:已|可)确认的?|(?:已|可)核实的?|可见的?|直接的?|正的?|非零的?|少量|约|合计|至少|[\d,.]|confirmed|positive|native|some|about)*'
_HOLDING_NOUN = r'(?:原币|现货|spot)?\s*(?:余额|持仓|敞口|头寸|仓位|数量|balance|holdings?|exposure|position)'
_UNCERTAIN = re.compile(r'未(?:见|有|能|确认|核实|取得)|无(?:法|从|据)|待(?:核|确认|折算)|不(?:能|足以|应|可|代表|等于|构成)|并非|尚难|是否|假设|假如|如(?:果|有)|若|\b(?:if|unless|cannot|does not|unconfirmed)\b', re.I)


def unbacked_spot_share(clause, token, asset, account):
    # Check a stated account percentage at its displayed precision. Basket weights have their own denominator.
    match = re.search(token + r'[^%％]{0,24}?(?:占(?:比)?|比重|权重)[^%％\d]{0,24}(\d+(?:\.\d+)?)\s*[%％]', clause, re.I)
    if not match or _UNCERTAIN.search(clause[:match.end()]):
        return False
    wording = clause[:match.end()]
    if _POLICY_EXPOSURE.search(match[0]) or not re.search(r'主(?:账|帐)[户号]|实际持仓|现货持仓|现货敞口|钱包', wording):
        return False
    if (account.get('status') != 'CURRENT' or '现货' not in wording
            or (account.get('unpriced_assets') and not re.search(r'已(?:估值|计价|定价)|可估值', wording))):
        return True
    amounts = account['share_of_priced_spot_pct']
    if asset not in amounts:
        return True
    stated = Decimal(match[1])
    return abs(stated - Decimal(amounts[asset])) > Decimal(1).scaleb(stated.as_tuple().exponent) / 2


def unbacked_spot(view, passages):
    """Check claims about native holdings and their explicitly stated main-spot denominator."""
    evidence = view.get('native_spot', {})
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
                if with_agent or (owners and owners[-1].lower().startswith(('子', 'sub'))) or wallets.get('main_spot') != 'NONZERO':
                    return asset
    return None


def member_claims(result, assessment=None):
    concentration = (result.get('incremental_value') or {}).get('concentration')
    return (assessment, result.get('reason'), result.get('risk'), result.get('opportunity_cost'), concentration)


def member_view(payload, ref, subject, policy):
    kind, fields, scopes = policy['kind'], policy['inputs'], payload['scopes']
    hedge = kind == 'POSITION' and subject == 'existing-position'
    item = scopes.get('main_spot', {})
    if hedge:
        assets = {'BTC'} | set((item.get('view') or {}).get('balances', {}))
    elif kind == 'MONTHLY':
        assets = set(fields.get('weights', {}))
    elif kind == 'OPPORTUNITY':
        assets = {fields.get('asset') or 'BTC'}
    else:
        return None
    if not hedge and not assets.intersection({'BTC', 'BNB', 'XAUT'}):
        return None
    status = item.get('status', 'UNAVAILABLE')
    out = {'status': status, 'as_of': item.get('as_of')}
    signature = {'status': status}
    if status == 'CURRENT':
        balances = item['view']['balances']
        priced = {a: Decimal(b['valuation']) for a, b in balances.items() if b['valuation_status'] == 'PRICED'}
        subtotal = sum(priced.values(), Decimal(0))
        out.update(balances=balances, unit='NATIVE_ASSET', priced_spot_subtotal_usdt=number(subtotal),
                   unpriced_assets=sorted(balances.keys() - priced.keys()),
                   share_of_priced_spot_pct={a: number(priced[a] * 100 / subtotal)
                                             for a in sorted(assets & priced.keys())} if subtotal > 0 else {})
        if subtotal > 0:
            out['share_of_priced_spot_pct'].update({asset: '0' for asset in assets - balances.keys()})
        # Mark-to-market fluctuations are assessed by the market phase. Account changes use native amounts.
        signature['balances'] = {a: {k: v for k, v in b.items() if k not in ('valuation', 'available_valuation')}
                                 for a, b in balances.items()}
    else:
        old = item.get('last_success')
        out['last_success_at'] = old['as_of'] if old else None
    view = {'assets': sorted(assets), 'native_spot': spot_evidence(scopes, assets), 'accounts': {'main_spot': out}}
    stable = {'assets': sorted(assets), 'accounts': {'main_spot': signature}}
    if hedge:
        # Separate the observed spot exposure from the unobserved futures position.
        view.update(account='MAIN', wallet='USDⓈ-M', instrument='BTCUSDT',
                    status='UNKNOWN', coverage='MAIN_SPOT_ONLY')
        stable['position_status'] = view['status']
    return {'snapshot': ref, 'basis': fingerprint(encode(stable)), **view}


def same_member_facts(payload, policy):
    previous = payload.get('account_basis') or {}
    # A decision made with agent balances cannot be reused from a recomputation of its main-only subset.
    return (previous.get('basis_revision') == BASIS_REVISION
            and previous.get('basis') == policy['account_view']['basis'])
