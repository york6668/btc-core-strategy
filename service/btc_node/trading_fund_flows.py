"""A trailing sample of reported fund flows need not start at the change of direction."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import json
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .codec import Conflict, utc
from .entities import Entities


def _unique_keys(entries):
    obj = {}
    for key, value in entries:
        if key in obj:
            raise ValueError('duplicate fund table field or date')
        obj[key] = value
    return obj


def _columns(content):
    """Accept headed exports only. A missing constituent is never a reported zero."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError('use the original public table text')
    if content.lstrip().startswith('{'):
        data = json.loads(content, object_pairs_hook=_unique_keys)
        fields, raw = data.get('field_order'), data.get('original_rows')
    else:
        heading, *raw = content.strip().splitlines()
        fields = heading.split('|')
    if (not isinstance(fields, list) or not isinstance(raw, list) or len(fields) < 2
            or not all(isinstance(value, str) for value in fields + raw)):
        raise ValueError('preserve the original fund table header and each dated row')
    fields = [name.strip().upper() for name in fields]
    # The original ticker row has an empty date heading and a separate Total heading.
    fields[0] = fields[0] or 'DATE'
    fields[-1] = fields[-1] or 'TOTAL'
    if fields[0] not in ('DATE', 'ECONOMIC DATE ET') or len(fields) != len(set(fields)):
        raise ValueError('expected a dated table with unambiguous fund names')
    rows = {}
    for line in raw:
        row = [item.strip() for item in line.split('|')]
        day = datetime.strptime(row[0], '%d %b %Y').date()
        if day.weekday() > 4 or day in rows or len(row) != len(fields):
            raise ValueError('keep one original row per reporting date under the same header')
        rows[day] = dict(zip(fields[1:], row[1:]))
    return rows


def _amount(value):
    if value.startswith('(') and value.endswith(')'):
        value = '-' + value[1:-1]
    if not re.fullmatch(r'-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?', value):
        return None
    return Decimal(value.replace(',', ''))


def _coverage_table(content):
    """A structured daily export can locate evidence, but cannot certify an exact streak."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError('missing fund table')
    if content.lstrip().startswith('{'):
        export = json.loads(content, parse_float=Decimal, object_pairs_hook=_unique_keys)
        if export.get('unit') != 'US$m':
            raise ValueError('unexpected flow table unit')
        if 'columns' in export or 'rows' in export:
            fields, rows = export.get('columns'), export.get('rows')
            if (not isinstance(fields, list) or not fields or not all(isinstance(k, str) for k in fields)
                    or not isinstance(rows, dict)):
                raise ValueError('missing daily export columns')
            fields = [k.strip().upper() for k in fields]
            if len(set(fields)) != len(fields) or fields[-1] != 'TOTAL':
                raise ValueError('ambiguous daily export columns')
            result = {}
            for day, values in rows.items():
                dt = datetime.strptime(day, '%Y-%m-%d').date()
                if dt.weekday() > 4 or dt in result or not isinstance(values, list) or len(values) != len(fields):
                    raise ValueError('ambiguous daily export row')
                result[dt] = dict(zip(fields, map(str, values)))
            return result
        return _columns(content)
    if not (content.startswith('US$m|') or content.splitlines()[0].strip().upper().endswith('TOTAL (USD MILLIONS)')):
        raise ValueError('use a headed fund table with its US$m unit')
    # An older Farside export put the amounts unit above its dated column.
    # Keep strict row dates, ticker uniqueness and width checks in the same parser.
    header, sep, body = content.partition('|')
    if sep and header.strip() == 'US$m':
        lines = body.rstrip().splitlines()
        if lines and re.fullmatch(r'Source page dated \d{1,2} [A-Za-z]+ \d{4}\.[^|]*', lines[-1]):
            lines.pop()  # Dated source note, never a data row or proof of completeness.
        content = 'Date|' + '\n'.join(lines)
    return _columns(content)


def _amounts(row):
    return {('TOTAL' if k == 'TOTAL (USD MILLIONS)' else k): _amount(value) for k, value in row.items()}


def is_flow_source(url):
    link = urlsplit(url)
    return (link.scheme == 'https' and link.hostname == 'farside.co.uk'
            and link.username is None and link.password is None
            and link.path in ('/btc/', '/bitcoin-etf-flow-all-data/'))


def _dated_table(ref, doc):
    table = _coverage_table(doc['content'])
    if not table:
        raise ValueError('missing dated fund table rows')
    for row in table.values():
        if (len(row) < 2 or 'DATE' in row or len(row.keys() & {'TOTAL', 'TOTAL (USD MILLIONS)'}) != 1 or
                any(not re.fullmatch('[A-Z][A-Z0-9.-]*', k) for k in row if k != 'TOTAL (USD MILLIONS)')):
            raise ValueError('retain every named column and a single total')
    if max(table) > utc(ref['known_at']).astimezone(ZoneInfo('America/New_York')).date():
        raise ValueError('future row')
    return table


def _table_for_read(ref, doc, tables):
    # Request-local only. A revised source has a different immutable receipt.
    if tables is None or not ref.get('digest'):
        return _dated_table(ref, doc)
    key = ref['digest']
    if key not in tables:
        try:
            tables[key] = _dated_table(ref, doc)
        except (TypeError, ValueError, OverflowError):
            tables[key] = None
            raise
    if tables[key] is None:
        raise ValueError('unreadable fund table')
    return tables[key]


def comparison_rows(url, ref, doc, *, tables=None):
    """Read each admitted table once per public read. Never infer a missing or withdrawn value."""
    if not is_flow_source(url):
        return None
    try:
        return {day.isoformat(): _amounts(row) for day, row in _table_for_read(ref, doc, tables).items()}
    except (TypeError, ValueError, OverflowError):
        return {}


def edition_changes(earlier, later):
    """Report only comparable economic days. A new edition cannot decide any individual market condition."""
    if not earlier or not later:
        return {'status': 'CHECK_ORIGINAL'}
    def cell(row, key):
        return str(row[key]) if row.get(key) is not None else None

    changes = {}
    for day in sorted(earlier.keys() & later.keys()):
        old, new = earlier[day], later[day]
        if old == new:
            continue
        cells = {k: {'before': cell(old, k), 'after': cell(new, k)}
                 for k in sorted(old.keys() | new.keys()) if k not in old or k not in new or old[k] != new[k]}
        missing = sorted(k for k, amount in new.items() if amount is None)
        if old.keys() != new.keys():
            status = 'CHECK_COLUMNS'
        elif missing:
            status = 'INCOMPLETE'
        elif sum(v for k, v in new.items() if k != 'TOTAL') != new['TOTAL']:
            status = 'CHECK_TOTAL'
        else:
            status = 'RECONCILED'
        changes[day] = {'status': status, 'cells': cells, 'missing': missing,
                        'removed': sorted(old.keys() - new.keys()), 'added': sorted(new.keys() - old.keys())}
    return {'status': 'COMPARED', 'unit': 'US$m', 'changed_rows': changes,
            'new_dates': sorted(later.keys() - earlier.keys()), 'prior_only_dates': sorted(earlier.keys() - later.keys())}


def prior_basis(sources, histories, *, tables=None):
    """Reuse the last registered edition only for the dates and tickers it actually covers."""
    sessions = {k: h['last_session'] for k, h in histories.items() if h.get('last_session')}
    result = {'next': 'READ_NATIVE', 'comparison_sessions': sessions, 'scope': 'REPORTED_US_BTC_ETF_FLOWS'}
    editions = []
    unreadable = []
    for url, ref, doc in sources:
        if not is_flow_source(url):
            continue
        try:
            table = _table_for_read(ref, doc, tables)
            end = max(table)
        except (TypeError, ValueError, OverflowError):
            unreadable.append(ref)
            continue
        editions.append((end, utc(ref['known_at']), ref, table))
    if not editions:
        return {**result, 'reason': 'NO_USABLE_EDITION'}
    end, known, ref, table = max(editions, key=lambda item: (item[0], item[1], item[2]['digest']))
    row = table[end]
    fields = [k for k in row if re.fullmatch('[A-Z][A-Z0-9.-]*', k) and k != 'TOTAL']
    missing = [k for k in fields if _amount(row[k]) is None]
    total = [k for k in row if k in ('TOTAL', 'TOTAL (USD MILLIONS)')]
    result.update(source={'type': 'BLOB', 'digest': ref['digest']}, known_at=ref['known_at'],
                  economic_date=end.isoformat(), dates=sorted(d.isoformat() for d in table)[-5:],
                  funds=fields, missing=missing)
    if any(utc(r['known_at']) >= known for r in unreadable):
        return {**result, 'reason': 'UNREAD_LATER_EDITION'}
    if any(day == end and _amounts(t[end]) != _amounts(row) for day, _, _, t in editions):
        return {**result, 'reason': 'CHECK_REVISED_EDITION'}
    comparisons = [{'source': {'type': 'BLOB', 'digest': original['digest']},
                    'known_at': original['known_at'], 'dates': sorted(d.isoformat() for d in other)[-5:]}
                   for day, _, original, other in editions if day == end and original != ref]
    if comparisons:
        result['same_day_editions'] = sorted(comparisons, key=lambda x: x['known_at'])
    if (not fields or missing or len(total) != 1 or len(fields) + 1 != len(row)
            or _amount(row[total[0]]) is None):
        return {**result, 'reason': 'INCOMPLETE_ROW'}
    if sum(_amount(row[k]) for k in fields) != _amount(row[total[0]]):
        return {**result, 'reason': 'CHECK_ROUNDING_OR_COVERAGE'}
    if set(sessions.values()) != {end.isoformat()}:
        return {**result, 'reason': 'COMPARE_SESSION_DATES'}
    # A matching US session does not prove a holiday, issuer accounting or the
    # absence of a subsequent revision. No automatic extension of a streak.
    return {**result, 'next': 'USE', 'reason': 'DATED_ROW_ONLY'}


# A public address or a transcription of a few totals is not an original
# edition. Use the column headings, economic dates and the received unit.
def validate_original(original, *, ref=None, tables=None):
    if not is_flow_source(original['url']):
        return
    try:
        _table_for_read(ref or original, original, tables)
    except (TypeError, ValueError, OverflowError, KeyError, AttributeError) as error:
        raise ValueError('use the original dated US$m fund table, never a summary or a web excerpt. '
                         'If unavailable, omit fund_flow and state the gap without quoting amounts') from error


def _net(amount):
    if not amount:
        return '净额为零'
    return ('净流入' if amount > 0 else '净流出') + format(abs(amount), 'f') + ' 百万美元'


def observation(db, selection, evidence, at):
    """Bind exactly the selected dates to one original. No missing value becomes a zero."""
    if (not isinstance(selection, dict) or selection.keys() - {'source', 'dates', 'funds'}
            or not {'source', 'dates'} <= selection.keys()):
        raise ValueError('fund_flow takes source, dates and optional fund tickers')
    source, dates = selection['source'], selection['dates']
    names = selection.get('funds', [])
    if (not isinstance(source, dict) or source.get('type') != 'BLOB' or source not in evidence
            or not isinstance(source.get('digest'), str)
            or not isinstance(dates, list) or not dates or not all(isinstance(d, str) for d in dates)
            or len(dates) != len(set(dates)) or not isinstance(names, list)
            or not all(isinstance(n, str) and n != 'TOTAL' for n in names) or len(names) != len(set(names))):
        raise ValueError('cite one original from this market, distinct economic dates and distinct fund tickers')
    doc = db.value(source['digest'].removeprefix('sha256:'))
    if (not isinstance(doc, dict) or not isinstance(doc.get('url'), str) or not is_flow_source(doc['url'])
            or not doc.get('known_at') or utc(doc['known_at']) > utc(at)):
        raise ValueError('use one registered original available at this market decision')
    rows = comparison_rows(doc['url'], doc, doc)
    if not rows:
        raise ValueError('missing dated fund columns. Omit fund_flow and limit the claim to the evidence gap')
    readings = []
    for day in sorted(dates):
        row = rows.get(day)
        if row is None or not set(names) <= row.keys():
            raise ValueError('select actual dates and ticker columns from the same original')
        missing = sorted(n for n in row if n != 'TOTAL' and row[n] is None)
        reported = {n: v for n, v in row.items() if n != 'TOTAL' and v is not None}
        total = row['TOTAL']
        if not missing and total is not None and total != sum(reported.values()):
            raise ValueError('reconcile the fund columns with the reported total before using this date')
        summary = f'美东 {day} 美国现货比特币基金，'
        if missing or total is None:
            summary += f'已报 {len(reported)} 项，表内合计待核'
        else:
            summary += f'表内 {len(reported)} 项合计' + _net(total)
        subset = None
        if names and not set(names).intersection(missing):
            subset = sum(row[n] for n in names)
            summary += '，其中 ' + '、'.join(names) + (' 合计' if len(names) > 1 else ' ') + _net(subset)
        readings.append({'date': day, 'reported': len(reported), 'missing': missing,
                         'total_usd_millions': str(total) if not missing and total is not None else None,
                         'selected_usd_millions': str(subset) if subset is not None else None,
                         'summary': summary + '。'})
    return {'source': source, 'known_at': doc['known_at'], 'funds': names, 'rows': readings}


def assessment(observation):
    return ''.join(row['summary'] for row in observation['rows'])


def unbound_assessment(result):
    value = (result.get('assessments') or {}).get('BTC_ETF')
    proof = result.get('fund_flow')
    return bool(value and (not proof or value != assessment(proof)))


# Most economic reasoning and future tests are ordinary prose. Check the
# particular reporting claim, not all numbers in a paragraph about BTC.
_BTC_FUND = re.compile(r'IBIT|FBTC|Farside|(?:BTC|比特币)(?:现货)?(?:ETF|基金)|现货比特币基金', re.I)
_ETF = re.compile(r'现货(?:基金|ETF)|基金(?:申赎|报表|净流|完整经济日)', re.I)
_OTHER_FUND = re.compile(r'黄金|债券|以太坊|ETH|白银|原油', re.I)
_MONEY = r'(?:[-+−]?\d[\d.,]*(?:亿美元|万美元|百万美元|美元|亿|万|[MB](?![A-Z]))|(?:US)?\$[-+−]?\d)'
_NET_FLOW = r'(?:净流[入出]|净申购|净赎回|(?:合计|总计|总|单日|资金|基金|ETF|IBIT|FBTC)流[入出]|净额|申赎)'
_READING = re.compile(
    rf'(?:{_NET_FLOW}|已报|报齐|贡献|占|合计|总计)(?:额|为|约|共|达|计|估计|分别|了|:|：)*{_MONEY}'
    rf'|{_MONEY}(?:的)?{_NET_FLOW}', re.I)


# A taker-flow reading may be followed by a disclaimer about fund flows.
# Exempt only a complete trading clause, never the rest of the sentence.
_TRADED_NET = re.compile(
    r'(?:USDT|USDC|USD)(?:[与和、及/](?:USDT|USDC|USD))?(?:现货|永续)(?:主动成交|主动)净额'
    r'(?:分别)?(?:为|约)?[-+−]?\d+(?:\.\d+)?(?:万|亿)?(?:USDT|USDC|USD|美元)?'
    r'(?:[、/][-+−]?\d+(?:\.\d+)?(?:万|亿)?(?:USDT|USDC|USD|美元)?)?', re.I)


def check_amounts(text, proof):
    """Only an exact dated reading can carry a BTC fund amount into another conclusion."""
    if not text:
        return
    text = re.sub(r'[ \t]', '', text)
    for item in (proof or {}).get('rows', ()):
        text = text.replace(re.sub(r'[ \t]', '', item['summary'].rstrip('。')), '')
    for sentence in re.split(r'[。；！？\n]', text):
        if not _BTC_FUND.search(sentence) and (not _ETF.search(sentence) or _OTHER_FUND.search(sentence)):
            continue
        # Price levels and future tests in the same paragraph are not reported subscriptions.
        sentence = re.sub(r'(?<=\d),(?=\d{3}(?:\D|$))', '', sentence)
        for clause in re.split('[，,]', sentence):
            if (not _READING.search(clause) or re.match(r'^(如果|若|假如|一旦)', clause)
                    or (_OTHER_FUND.search(clause) and not _BTC_FUND.search(clause))):
                continue
            if _TRADED_NET.fullmatch(clause):
                continue
            if not (_BTC_FUND.search(clause) or _ETF.search(clause) or re.search(_NET_FLOW, clause)):
                continue
            raise Conflict('quote the exact dated BTC fund_flow row for an amount or describe the investment '
                           'implication without repeating the number. A pending row cannot support a total')


def usable_assessments(result):
    """Keep the original immutable. Exclude unsupported amounts in other named assessments as well."""
    values = dict(result.get('assessments') or {})
    if unbound_assessment(result):
        del values['BTC_ETF']
    for name, value in list(values.items()):
        if isinstance(value, str):
            try:
                check_amounts(value, result.get('fund_flow'))
            except Conflict:
                del values[name]
    return values


def derive(db, selection, evidence, at):
    """Bind a named group to one admitted edition, not a mosaic of daily and historical updates."""
    source = selection.get('source') if isinstance(selection, dict) else None
    funds = selection.get('funds') if isinstance(selection, dict) else None
    if (not isinstance(source, dict) or source.get('type') != 'BLOB' or source not in evidence
            or not isinstance(funds, list) or not funds
            or not all(isinstance(f, str) and re.fullmatch('[A-Z][A-Z0-9.-]*', f) for f in funds)
            or len(set(funds)) != len(funds) or 'TOTAL' in funds):
        raise ValueError('fund_flow_window needs named funds and an original source in market evidence')
    record = db.value(source['digest'].removeprefix('sha256:'))
    if not isinstance(record, dict) or not record.get('known_at') or not isinstance(record.get('url'), str):
        raise ValueError('use the source registered with its retrieval time')
    if not is_flow_source(record['url']) or utc(record['known_at']) > utc(at):
        raise ValueError('use an available, dated Farside table for this comparison')
    content = record.get('content')
    if not isinstance(content, str) or (content.lstrip().startswith('{') and 'original_rows' not in json.loads(content)):
        raise ValueError('streaks require the original heading and dated rows, not a daily summary')
    rows = _dated_table(record, record)
    if not rows or not set(funds) <= rows[max(rows)].keys():
        raise ValueError('retain the original fund names and economic dates')
    end = max(rows)
    start = boundary = direction = None
    days = 0
    day = end
    while day in rows:
        values = [_amount(rows[day][f]) for f in funds]
        if None in values:
            break
        sign = 'IN' if min(values) > 0 else 'OUT' if max(values) < 0 else None
        if not days and not sign:
            break
        if days and sign != direction:
            boundary = day.isoformat()
            break
        direction, start = sign, day.isoformat()
        days += 1
        # A holiday or an omitted weekday limits the claim. Do not guess the exchange calendar.
        day -= timedelta(days=3 if day.weekday() == 0 else 1)
    columns = sorted(k for k in rows[end] if re.fullmatch('[A-Z][A-Z0-9.-]*', k) and k != 'TOTAL')
    return {'source': source, 'funds': sorted(funds), 'columns': columns,
            'direction': direction, 'days': days, 'start': start,
            'end': end.isoformat(), 'previous_different': boundary, 'known_at': record['known_at']}


_COUNT = re.compile(r'连续(?:第)?([一二两三四五六七八九十\d]{1,5})个?(?:披露|交易|公布)?[日天]')
_FUND = re.compile(r'IBIT|FBTC|Farside|(?:主要|两大|现货|比特币|BTC)(?:基金|ETF)', re.I)
_FLOW = re.compile(r'(?:均|都|仍|已报|为|合计|整体|出现|录得|呈|双双|同向|大额|小幅)*(净流出|净赎回|净流入|净申购)')
_DATED = re.compile(r'\d{1,2}[/月-]\d{1,2}(?:日)?[、至到–—~](?:\d{1,2}[/月-])?\d{1,2}')
_CHINESE = dict(zip('一二三四五六七八九十两', (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 2)))


def require_window(text, window=None):
    """Use a bounded observation, or verify the stated duration against the named group and its predecessor."""
    for sentence in re.split(r'[。；！？\n]', re.sub(r'[ \t]', '', text)):
        if not _COUNT.search(sentence):
            continue
        named = re.sub(r'BTC(?=现货|基金|价格|买盘|下跌|反弹|ETF)', '', sentence)
        names = set(re.findall(r'[A-Z][A-Z0-9.-]*', named)) & set((window or {}).get('columns', ()))
        if not names and not _FUND.search(sentence):
            continue
        for count in _COUNT.finditer(sentence):
            clause = sentence[:count.start()].rsplit('，', 1)[-1]
            if (re.search(r'若|假如|如果|是否|能否|尚未|此前误|误称|原称|撤回|黄金|债券|以太坊|ETH基金', clause)
                    or '第' not in count[0] and (clause.endswith('至少') or _DATED.search(sentence))):
                continue
            flow = _FLOW.match(sentence, count.end())
            if not flow:
                continue
            n = int(count[1]) if count[1].isdigit() else _CHINESE.get(count[1])
            direction = 'OUT' if flow[1] in ('净流出', '净赎回') else 'IN'
            if (window and window['previous_different'] and n == window['days']
                    and direction == window['direction'] and names == set(window['funds'])
                    and not re.search('合计|整体', clause + flow[0])):
                continue
            raise Conflict('A recent fund sample is not the length of the streak. Name the dates actually checked '
                           'or say 最近几日均 with the observed count. For an exact run, cite the named funds and '
                           'bind result.fund_flow_window to a table including the preceding different day.')


def check_report(db, binding, text):
    compact = re.sub(r'[ \t]', '', text)
    if _COUNT.search(compact) or _BTC_FUND.search(compact) or _ETF.search(compact):
        market = Entities(db).get(binding['kind'], binding['object_id'], version=binding['version'])
        if not market or market['digest'] != binding['digest']:
            raise Conflict('check the fund period on the bound public decision')
        result = market['payload']['result']
        check_amounts(text, result.get('fund_flow'))
        require_window(text, result.get('fund_flow_window'))
