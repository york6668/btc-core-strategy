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
