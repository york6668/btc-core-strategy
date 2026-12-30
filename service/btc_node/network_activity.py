"""Public network use. Execution fees, activity, and balances have different units."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import re
from time import monotonic

from .codec import millis, stamp, utc

TRON_URL = ('https://community-api.coinmetrics.io/v4/timeseries/asset-metrics'
            '?assets=trx&metrics=AdrActCnt,TxCnt&frequency=1d&page_size=92&paging_from=end')
_GAS_FIELDS = ('blockNumber', 'blockHash', 'transactionHash', 'transactionIndex',
               'gasUsed', 'cumulativeGasUsed', 'effectiveGasPrice')


def gas_receipt(staking):
    """Read exactly the observed finalized height. Preserve every charge, including failed transactions."""
    from .binance_prices import BSC_RPC, _bsc_batch, staking_snapshot
    if not staking or staking.get('url') != BSC_RPC or not staking.get('content'):
        raise ValueError('no finalized BSC observation')
    point = staking_snapshot(staking, staking['retrieved_at'])
    height = point['block']
    header, count, receipts = _bsc_batch([('eth_getHeaderByNumber', [height]),
                                          ('eth_getBlockTransactionCountByNumber', [height]),
                                          ('eth_getBlockReceipts', [height])], monotonic() + 6)
    if (header['number'] != height or header['hash'] != point['block_hash']
            or int(header['timestamp'], 16) * 1000 != millis(point['chain_as_of'])):
        raise ValueError('fee sample and staking block differ')
    # Do not store address logs or payloads. These are the complete accounting
    # fields as returned, prior to aggregation. The staking receipt binds finality.
    data = {'block': {k: header[k] for k in ('number', 'hash', 'timestamp', 'gasUsed')},
            'count': count, 'charges': [{k: row[k] for k in _GAS_FIELDS} for row in receipts]}
    content = json.dumps(data, separators=(',', ':'))
    if len(content) > 900_000:
        raise ValueError('fee sample too large to retain in full')
    return {'url': BSC_RPC, 'retrieved_at': stamp(), 'content': content}


def gas_sample(receipt, cutoff):
    """Reconcile gas and count on one block. This is not a daily or persistent demand estimate."""
    from .binance_prices import BSC_RPC

    def quantity(value):
        if not isinstance(value, str) or not re.fullmatch(r'0x(?:0|[1-9a-f][0-9a-f]{0,63})', value):
            raise ValueError('invalid BSC quantity')
        return int(value, 16)

    raw = json.loads(receipt['content'])
    header, charges = raw['block'], raw['charges']
    ts = quantity(header['timestamp'])
    if (receipt['url'] != BSC_RPC or not 0 < ts * 1000 <= millis(receipt['retrieved_at'])
            or not quantity(header['number']) or not re.fullmatch(r'0x[0-9a-f]{64}', header['hash'])
            or not charges or quantity(raw['count']) != len(charges)):
        raise ValueError('invalid BSC fee sample')
    total = charged = gas = 0
    seen = set()
    for i, row in enumerate(charges):
        used, price = quantity(row['gasUsed']), quantity(row['effectiveGasPrice'])
        gas += used
        tx = row['transactionHash']
        if (row['blockNumber'] != header['number'] or row['blockHash'] != header['hash']
                or not re.fullmatch(r'0x[0-9a-f]{64}', tx) or tx in seen
                or quantity(row['transactionIndex']) != i or not used or quantity(row['cumulativeGasUsed']) != gas):
            raise ValueError('missing, duplicate or inconsistent execution receipt')
        seen.add(tx)
        total += price * used
        charged += int(price > 0)
    if gas != quantity(header['gasUsed']):
        raise ValueError('gas charges disagree with the block')
    return {'basis': 'SINGLE_BLOCK_EXECUTION_FEES', 'block': header['number'], 'block_hash': header['hash'],
            'chain_as_of': stamp(datetime.fromtimestamp(ts, timezone.utc)),
            'after_market_cutoff': ts * 1000 > millis(cutoff), 'transactions': len(charges),
            'paying_transactions': charged, 'gas_used': gas, 'fees_bnb': '%d.%018d' % divmod(total, 10**18)}


# BSC StakeCredit.RewardReceived(rewardToAll,commission) and
# StakeHub.RewardDistributed(operatorAddress,reward) for the same payment.
REWARDS = 'BNB first block rewards'
_RECEIVED = '0xfb0e1482d62102ab9594f69d4c6d693749e3e2bf1c21af272f5456b2d5a4f6b5'
_DISTRIBUTED = '0xe34918ff1c7084970068b53fd71ad6d8b04e9f15d3886cbf006443e6cdc52ea6'


def reward_receipt(window):
    """Find the first finalized block of this UTC day. Do not assume a fixed block time."""
    from .binance_prices import BSC_RPC, _bsc_batch
    deadline = monotonic() + 6
    lo, hi = (int(window[k]['block'], 16) for k in ('start', 'end'))
    begin, end = (millis(window[k]['chain_as_of']) // 1000 for k in ('start', 'end'))
    target = end // 86400 * 86400
    if not (0 < lo < hi and begin < target <= end and begin >= target - 86400):
        raise ValueError('need finalized observations bracketing one UTC boundary')
    for _ in range(5):
        guess = lo + (hi - lo) * (target - begin) // (end - begin)
        heights = range(max(lo, guess - 4), min(hi, guess + 5) + 1)
        rows = _bsc_batch([('eth_getHeaderByNumber', [hex(n)]) for n in heights], deadline)
        if any(int(h['number'], 16) != n for h, n in zip(rows, heights)):
            raise ValueError('incorrect BSC header height')
        left = [h for h in rows if int(h['timestamp'], 16) < target]
        right = rows[len(left):]
        if left:
            lo, begin = int(left[-1]['number'], 16), int(left[-1]['timestamp'], 16)
        if right:
            hi, end = int(right[0]['number'], 16), int(right[0]['timestamp'], 16)
        if left and right:
            break
    else:
        raise ValueError('BSC day boundary not verified')
    height = hex(hi)
    header, count, receipts = _bsc_batch([('eth_getHeaderByNumber', [height]),
                                          ('eth_getBlockTransactionCountByNumber', [height]),
                                          ('eth_getBlockReceipts', [height])], deadline)
    if header['hash'] != right[0]['hash']:
        raise ValueError('day boundary changed during read')
    charges = []
    for tx in receipts:
        # Retain the accounting fields and relevant system distribution
        # events only. Do not retain users, transaction input or unrelated logs.
        events = []
        for log in tx['logs']:
            if not log['topics'] or log['topics'][0] not in (_RECEIVED, _DISTRIBUTED):
                continue
            if (log['removed'] is not False or tx['status'] != '0x1'
                    or any(log[k] != tx[k] for k in ('blockHash', 'blockNumber', 'transactionIndex', 'transactionHash'))):
                raise ValueError('reward log is not in the confirmed receipt')
            events.append({k: log[k] for k in ('address', 'topics', 'data', 'logIndex')})
        charges.append({**{k: tx[k] for k in _GAS_FIELDS}, **({'events': events} if events else {})})
    data = {'previous': {k: left[-1][k] for k in ('number', 'timestamp', 'hash')},
            'block': {k: header[k] for k in ('number', 'hash', 'timestamp', 'parentHash', 'gasUsed')},
            'count': count, 'charges': charges}
    return {'source': REWARDS, 'url': BSC_RPC, 'observed_at': stamp(datetime.fromtimestamp(end, timezone.utc)),
            'retrieved_at': stamp(), 'content': json.dumps(data, separators=(',', ':'))}


def credit_pool_map(validators):
    from .binance_prices import _credit_addresses
    credits = _credit_addresses(validators)
    return {address: '0x' + validators[2 + 64 * (4+i):2 + 64 * (5+i)].lower()
            for i, address in enumerate(credits)}


def reward_distribution(receipt, window, pools):
    """Reconcile complete gas accounting, adjacent headers and both sides of each distribution."""
    from .binance_prices import STAKE_HUB
    point = gas_sample(receipt, receipt['observed_at'])
    raw = json.loads(receipt['content'])
    header, previous = raw['block'], raw['previous']
    day = millis(window['end']['chain_as_of']) // 86400000
    height = int(header['number'], 16)
    if (receipt['source'] != REWARDS or millis(point['chain_as_of']) != millis(receipt['observed_at'])
            or not int(window['start']['block'], 16) < height <= int(window['end']['block'], 16)
            or int(previous['number'], 16) + 1 != height or previous['hash'] != header['parentHash']
            or not re.fullmatch('0x[0-9a-f]{64}', previous['hash'])
            or not millis(window['start']['chain_as_of']) <= int(previous['timestamp'], 16) * 1000
            < day * 86400000 <= millis(point['chain_as_of']) <= millis(window['end']['chain_as_of'])):
        raise ValueError('unverified BSC distribution boundary')
    seen, last, reward, commission = set(), -1, 0, 0
    for tx in raw['charges']:
        events = tx.get('events', [])
        if len(events) % 2:
            raise ValueError('incomplete BSC distribution event pair')
        for pay, hub in zip(events[::2], events[1::2]):
            credit = pay['address']
            if (credit not in pools or credit in seen or pay['topics'] != [_RECEIVED]
                    or hub['address'] != STAKE_HUB or hub['topics'] != [_DISTRIBUTED, pools[credit]]
                    or not last < int(pay['logIndex'], 16) < int(hub['logIndex'], 16)
                    or not re.fullmatch('0x[0-9a-f]{128}', pay['data'])
                    or not re.fullmatch('0x[0-9a-f]{64}', hub['data'])):
                raise ValueError('unpaired or duplicate validator payment')
            net, fee = int(pay['data'][2:66], 16), int(pay['data'][66:], 16)
            if net + fee != int(hub['data'], 16):
                raise ValueError('pool reward and commission do not match StakeHub')
            reward += net
            commission += fee
            last = int(hub['logIndex'], 16)
            seen.add(credit)
    if not seen or not reward + commission:
        raise ValueError('no measured distribution')
    return {'block': point['block'], 'block_hash': point['block_hash'], 'chain_as_of': point['chain_as_of'],
            'paid_pools': len(seen), 'reward_bnb': '%d.%018d' % divmod(reward, 10**18),
            'commission_bnb': '%d.%018d' % divmod(commission, 10**18)}


def supply_change(document, source, cutoff):
    """Compare dated UTC estimates. No inference about gross issuance, burns, unlocks or selling."""
    from . import binance_prices as bp
    spec = bp.holding_sources({})['BNB_open_interest']
    if (document['url'] != spec['url'] or document['source'] != 'BNB open_interest'
            or millis(document['observed_at']) > millis(document['known_at'])):
        raise ValueError('wrong BNB circulating observation')
    series = bp.holding_observations(spec, {**document, 'retrieved_at': document['known_at']}, cutoff)
    records = {ts: Decimal(n) for ts, n in series.get('circulating_supply', {}).get('observations', [])}
    day = 86400000
    if not records or (end := max(records)) % day or min(records.values()) <= 0:
        return
    changes = {}
    for n in (7, 28):
        start = end - n * day
        if not all(start + i * day in records for i in range(n + 1)):
            continue
        delta = records[end] - records[start]
        changes[str(n)] = {'start_bnb': str(records[start]), 'net_change_bnb': format(delta, 'f'),
                           'change_pct': format(100 * delta / records[start], 'f')}
    if changes:
        return {'basis': 'CMC_CIRCULATING_ESTIMATE', 'end_bnb': str(records[end]), 'source': source,
                'cutoff': cutoff, 'end': stamp(datetime.fromtimestamp(end / 1000, timezone.utc)),
                'known_at': document['known_at'], 'days': changes}


def pool_window(start, end):
    """Give the client only a public bracket, never a server-selected URL."""
    first, last = (millis(row['chain_as_of']) // 86400000 for row in (start, end))
    if last != first + 1 or int(start['block'], 16) >= int(end['block'], 16):
        return
    return {k: {name: row[name] for name in ('chain_as_of', 'block', 'source')}
            for k, row in (('start', start), ('end', end))}


def pool_change(db, window, reward, ref, at):
    """Subtract exactly the observed first-block distribution. Residual includes penalties and other transfers."""
    from .economic_inputs import _stake
    docs = [db.value(window[k]['source']['digest'].removeprefix('sha256:')) for k in ('start', 'end')]
    points = [{**_stake(d), 'source': window[k]['source']} for k, d in zip(('start', 'end'), docs)]
    if not window or pool_window(*points) != window:
        raise ValueError('incorrect finalized pool window')
    pools = [credit_pool_map(json.loads(doc['content'])['validators']) for doc in docs]
    if pools[0] != pools[1]:
        raise ValueError('different validator pools across the UTC boundary')
    known = max(reward['known_at'], *(doc['known_at'] for doc in docs), key=millis)
    if millis(known) > millis(at):
        raise ValueError('cannot backdate a pool observation')
    payment = reward_distribution({**reward, 'retrieved_at': reward['known_at']}, window, pools[0])
    delta = Decimal(points[1]['balance_bnb']) - Decimal(points[0]['balance_bnb'])
    residual = delta - Decimal(payment['reward_bnb']) - Decimal(payment['commission_bnb'])
    return {'basis': 'POOL_DELTA_LESS_FIRST_BLOCK_DISTRIBUTION', 'known_at': known, **window,
            'source': ref, 'distribution': payment, 'pools': len(pools[0]), 'change_bnb': format(delta, 'f'),
            'residual_bnb': format(residual, 'f')}


def prepare_supply(db, run, bnb, before, cutoff):
    """Bind one historical public anchor for the current UTC day. Quotes are never carried across runs."""
    from . import binance_prices as bp, trading_decisions as td
    from .codec import Conflict
    from .economic_inputs import _stake

    def original(ref, source):
        if not ref or ref.get('type') != 'BLOB':
            return
        digest = ref['digest'].removeprefix('sha256:')
        meta = db.metadata('trading.public.' + digest)
        if (not meta or meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('digest') != digest
                or meta.get('direct_book_receipt') or millis(meta['known_at']) > millis(run['known_at'])
                or (meta.get('valid_until') and millis(meta['valid_until']) <= millis())
                or not db.one('SELECT digest FROM blobs WHERE digest=%s', (digest,))):
            return
        doc = db.value(digest)
        if (doc.get('source') == source and doc.get('known_at') == meta['known_at']
                and doc.get('observed_at') == meta['observed_at']):
            return doc

    tests = {}
    quote = (bnb.get('open_interest') or {}).get('source')
    try:
        if quote and (doc := original(quote, 'BNB open_interest')):
            if result := supply_change(doc, quote, cutoff):
                tests['circulation'] = result
                bnb['supply_tests'] = tests
    except (Conflict, *bp.ERRORS):
        bnb['circulation_gap'] = 'CHECK_CIRCULATING_HISTORY'
    end = bnb.get('staking')
    if not end or not end.get('source'):
        return
    day = utc(end['chain_as_of']).replace(hour=0, minute=0, second=0, microsecond=0)
    old = (before.get('supply_tests') or {}).get('pools') or {}
    same_day = old and utc(old['end']['chain_as_of']).date() == day.date()
    if same_day:
        ref = old['start']['source']
    else:
        prior = td.current_market(db, 'allocation', as_of=stamp(day - timedelta(milliseconds=1)))
        inputs = ((prior or {}).get('payload') or {}).get('result', {}).get('valuations', {})
        ref = next((d['source'] for row in inputs.values() if row.get('assets') == ['BNB']
                    if (d := ((row.get('value_drivers') or {}).get('facts') or {}).get('staking_net'))
                    and d.get('basis') == 'FINALIZED_POOL_DELTA_INCLUDING_REWARDS'), None)
    start_doc = original(ref, 'BNB staking')
    end_doc = original(end['source'], 'BNB staking')
    if not start_doc or not end_doc:
        bnb['pool_gap'] = 'NO_VERIFIED_POOL_PAIR'
        return
    try:
        window = pool_window({**_stake(start_doc), 'source': ref}, end)
        if not window:
            bnb['pool_gap'] = 'NO_SINGLE_DAY_BOUNDARY'
            return
        if (credit_pool_map(json.loads(start_doc['content'])['validators'])
                != credit_pool_map(json.loads(end_doc['content'])['validators'])):
            bnb['pool_gap'] = 'VALIDATOR_SET_CHANGED'
            return
        if same_day and (doc := original(old['source'], REWARDS)):
            tests['pools'] = pool_change(db, window, doc, old['source'], run['known_at'])
            bnb['supply_tests'] = tests
        else:
            bnb['pool_window'] = window
    except (Conflict, *bp.ERRORS):
        bnb['pool_gap'] = 'RECHECK_PUBLIC_POOL_HISTORY'


def test_sources(tests):
    sources = []
    if tests.get('circulation'):
        sources.append(tests['circulation']['source'])
    if test := tests.get('pools'):
        sources.extend([test[k]['source'] for k in ('start', 'end')] + [test['source']])
    return sources


def check_supply(db, tests, sources, at):
    from .codec import Conflict
    if any(ref not in sources or ref.get('type') != 'BLOB' for ref in test_sources(tests)):
        raise Conflict('bind the public supply observations and finalized blocks')
    expected = {}
    if row := tests.get('circulation'):
        ref = row['source']
        if max(millis(row['known_at']), millis(row['cutoff'])) > millis(at):
            raise Conflict('cannot backdate circulating history')
        expected['circulation'] = supply_change(db.value(ref['digest'].removeprefix('sha256:')), ref, row['cutoff'])
    if row := tests.get('pools'):
        ref = row['source']
        window = {key: row[key] for key in ('start', 'end')}
        doc = db.value(ref['digest'].removeprefix('sha256:'))
        expected['pools'] = pool_change(db, window, doc, ref, at)
    if not expected or tests != expected:
        raise Conflict('supply comparison differs from the actual cited observations')
    return expected


def trx_activity(raw, before):
    """Daily active addresses can recur. Do not sum them as distinct accounts."""
    days = {}
    for item in raw['data']:
        point = utc(item['time'])
        if (item['asset'] != 'trx' or point.time() != datetime.min.time()
                or not re.fullmatch(r'\d{4}-\d\d-\d\dT00:00:00(?:\.0+)?Z', item['time'])):
            raise ValueError('unexpected activity clock or chain')
        day = point.date()
        if not before - timedelta(days=91) <= day < before:
            continue
        if day in days or any(not re.fullmatch('[0-9]+', item[k]) for k in ('TxCnt', 'AdrActCnt')):
            raise ValueError('duplicate or invalid TRX activity')
        days[day] = int(item['TxCnt']), int(item['AdrActCnt'])
    if not days:
        raise ValueError('no closed activity day')
    end = max(days)
    result = {'day': str(end), 'observations': len(days)}
    if end < before - timedelta(days=1):
        result['missing_complete_through'] = str(before - timedelta(days=1))
    for n in (7, 90):
        window = [end - timedelta(days=i) for i in range(n)]
        if all(d in days for d in window):
            result[f'activity_{n}d'] = {'from': str(window[-1]), 'to': str(end),
                                      'transactions': sum(days[d][0] for d in window),
                                      'address_days': sum(days[d][1] for d in window)}
    return result


def network_trends(supply, activity):
    """Compare the latest seven closed days with the preceding 83, without overlap."""
    from .trading_decisions import _amount_text as amount
    day = date.fromisoformat(supply['day'])

    def pair(rows, name):
        values = [rows.get(f'{name}_{n}d') or {} for n in (7, 90)]
        if all(row.get('from') == str(day - timedelta(days=n - 1)) and row.get('to') == str(day)
               for n, row in zip((7, 90), values)):
            return values

    issuance = pair(supply, 'issuance')
    if not issuance or not supply.get('source'):
        return {}
    result = {'basis': 'UTC_DAILY_AVERAGES', 'supply_source': supply['source']}

    def periods(key, values):
        one, both = (Decimal(row[key]) for row in values)
        return one, both - one

    metrics = {}
    for field in ('burned', 'produced', 'net', 'staked_change'):
        metrics[field + '_trx'] = periods(field, issuance)
    if activity.get('source') and activity.get('day') == str(day) and (network := pair(activity, 'activity')):
        result['activity_source'] = activity['source']
        metrics['transactions'] = periods('transactions', network)
        metrics['active_addresses'] = periods('address_days', network)
    for i, (name, n) in enumerate((('latest_7d', 7), ('prior_83d', 83))):
        row = {field: amount(v[i] / n) for field, v in metrics.items()}
        if (produced := metrics['produced_trx'][i]) > 0:
            row['burn_pct_of_issuance'] = amount(100 * metrics['burned_trx'][i] / produced)
        result[name] = row
    return result
