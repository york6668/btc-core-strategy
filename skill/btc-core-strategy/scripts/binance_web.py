"""Move an observation from the logged-in desktop browser into this node's private fact bridge."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import secrets
import subprocess
import tempfile
import time
import zipfile
from urllib.error import URLError
from urllib.request import urlopen
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from binance_accounts import now


def account_id(uid):
    if not isinstance(uid, str) or not uid.isascii() or not uid.isdigit():
        raise ValueError('expected the UID displayed on the Binance account dashboard')
    return hashlib.sha256(('binance-main:' + uid).encode()).hexdigest()


FILL_COLUMNS = {
    'uid': ('用户ID', 'User ID', 'User_ID', 'UID'), 'time': ('时间', 'Time', 'Date'),
    'symbol': ('代币名称/币种名称/币对', 'Symbol', 'Pair'), 'side': ('方向', 'Side'),
    'price': ('价格', 'Price'), 'quantity': ('数量', 'Quantity', 'Qty'),
    'fee': ('手续费', 'Fee', 'Commission'), 'realized': ('已实现利润', 'Realized Profit', 'Realized PNL'),
    'trade_id': ('交易 ID', 'Trade ID', 'Trade Id'), 'order_id': ('订单编号', 'Order ID', 'Order Id')}

EMPTY_EXPORT = {'没有符合条件的数据。', 'No data matching your criteria.'}


def no_data(row):
    values = [v.strip() for v in row.values() if isinstance(v, str) and v.strip()]
    return len(values) == 1 and values[0] in EMPTY_EXPORT


def trade_rows(stream, account, zone):
    reader = csv.DictReader(io.TextIOWrapper(stream, encoding='utf-8-sig', newline=''))
    names = set(reader.fieldnames or ())
    columns = {key: next((c for c in choices if c in names), None) for key, choices in FILL_COLUMNS.items()}
    if not all(columns.values()):
        raise ValueError('unrecognized Binance futures trade export columns')
    for raw in reader:
        if no_data(raw):
            continue
        row = {key: raw[col].strip() for key, col in columns.items()}
        if account_id(row.pop('uid')) != account:
            raise ValueError('the futures export and the browser belong to different accounts')
        row['time'] = datetime.strptime(row['time'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=zone).isoformat()
        leg = raw.get('Position Side') or raw.get('持仓方向')
        if leg:
            row['leg'] = leg.upper()
        yield row


def export_rows(path, read_rows):
    if path.suffix.lower() == '.csv':
        with path.open('rb') as stream:
            return list(read_rows(stream))
    with zipfile.ZipFile(path) as archive:
        csvs = [i for i in archive.infolist() if not i.is_dir() and i.filename.lower().endswith('.csv')]
        if not csvs or sum(i.file_size for i in csvs) > 256 * 1024**2:
            raise ValueError('expected a Binance CSV or its original ZIP')
        rows = []
        for member in csvs:
            with archive.open(member) as stream:
                rows.extend(read_rows(stream))
        return rows


def closed_rows(stream, zone):
    reader = csv.DictReader(io.TextIOWrapper(stream, encoding='utf-8-sig', newline=''))
    required = {'代币名称/币种名称/币对', '持仓方向', '入场价格', '平均收盘价', '已平仓量', '结算盈亏', '已打开', '已关闭', '状态'}
    if not required <= set(reader.fieldnames or ()):
        raise ValueError('unrecognized Binance position history export')
    def date(value):
        return datetime.strptime(value, '%Y-%m-%d %H:%M:%S').replace(tzinfo=zone).isoformat()
    for row in reader:
        if no_data(row):
            continue
        if row['状态'] in ('Closed', '全部平仓'):
            yield {'symbol': row['代币名称/币种名称/币对'], 'leg': row['持仓方向'].upper(),
                   'opened_at': date(row['已打开']), 'closed_at': date(row['已关闭']),
                   'entry_price': row['入场价格'], 'exit_price': row['平均收盘价'],
                   'closed_quantity': row['已平仓量'], 'realized': row['结算盈亏']}


def order_rows(stream, account, zone):
    reader = csv.DictReader(io.TextIOWrapper(stream, encoding='utf-8-sig', newline=''))
    needed = {'用户ID', '订单编号', '代币名称/币种名称/币对', '方向', '执行金额', '状态',
              '时间', '更新时间', '类型', '金额', '价格'}
    if not needed <= set(reader.fieldnames or ()):
        raise ValueError('unrecognized Binance order export')
    for row in reader:
        if no_data(row):
            continue
        if account_id(row['用户ID']) != account:
            raise ValueError('order export belongs to a different account')
        dates = {k: datetime.strptime(row[col], '%Y-%m-%d %H:%M:%S').replace(tzinfo=zone).isoformat()
                 for k, col in [('time', '时间'), ('updated_at', '更新时间')]}
        yield {**dates, 'symbol': row['代币名称/币种名称/币对'], 'order_id': row['订单编号'], 'side': row['方向'],
               'quantity': row['金额'], 'price': row['价格'], 'type': row['类型'],
               'executed': row['执行金额'], 'status': row['状态'],
               'leg': row.get('持仓方向') or row.get('Position Side')}


# These exports omit the UID on some products. Bind the original filename,
# type, request minute and window to the row in the authenticated download centre.
FINANCE_FILES = {
    'spot_trades': ('现货 - 交易历史', ('现货交易历史', 'SpotTradeHistory')),
    'bot_trades': ('交易机器人 - 交易历史', ('交易机器人交易历史', 'TradingBotsTradeHistory')),
    'convert_orders': ('闪兑 - 订单历史', ('闪兑订单历史', 'ConvertOrderHistory')),
    'recurring_orders': ('闪兑 - 定投历史', ('闪兑定投历史', 'ConvertRecurring')),
    'account_activity': ('资金流水', ('交易流水', '资金流水', 'TransactionHistory', 'CapitalFlow')),
    'earn_reward_export': ('理财 - 赚币', ('赚币—活期历史记录',)),
    'rwusd_redemptions': ('理财 - 赚币', ('赚币—RWUSD-历史记录',)),
}
BROWSER_SCOPES = {'spot_fees', 'overview', 'flexible', 'flexible_available', 'cash_activity', 'positions', 'history', 'download',
                  'stock_orders', 'stock_conversion', 'recurring_history', 'bot_history', 'earn_rewards', *FINANCE_FILES}


def finance_file(path, scope, meta, owner):
    from btc_node.binance_ledger import export_window
    expected, prefixes = FINANCE_FILES[scope]
    start, end, zone = export_window(meta)
    requested = datetime.strptime(meta['requested'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=zone)
    minute = requested.astimezone(timezone.utc).strftime('%Y%m%d%H%M')
    if (meta['url'] != 'https://www.binance.com/zh-CN/my/download-center' or meta['kind'] != expected
            or minute not in path.name or not any(p.casefold() in path.name.replace(' ', '').casefold() for p in prefixes)):
        raise ValueError('select the matching original file from the authenticated download row')
    uid_names = ('用户ID', '用户 ID', 'User_ID', 'User ID', 'UID')
    columns = {'时间', '账户', '操作', '币种', '变更'} if scope == 'account_activity' else {
        '时间', '交易对', '方向', '价格', '已执行', '金额', '手续费'}
    def read(stream):
        reader = csv.DictReader(io.TextIOWrapper(stream, encoding='utf-8-sig', newline=''))
        if scope == 'recurring_orders':
            # The native CSV calls both adjacent columns 到 (quantity, currency).
            headers = list(reader.fieldnames or ())
            at = headers.index('到')
            if headers[at:at + 2] != ['到', '到'] or headers.count('到') != 2:
                raise ValueError('cannot identify the original received quantity and currency')
            headers[at:at + 2] = ['到账数量', '到账币种']
            reader.fieldnames = headers
        names = set(reader.fieldnames or ())
        required = {
            'earn_reward_export': {'时间', '币种', '金额', '类型'},
            'rwusd_redemptions': {'赎回日期', '赎回金额', '已收到', '手续费', '预计到达日期', '状态'},
            'convert_orders': {'时间', '卖出', '买入', '更新日期', '状态'},
            'recurring_orders': {'创建时间', '付款明细', '从', '到账数量', '到账币种', '结算日期', '计划 ID', '状态'},
        }.get(scope, columns)
        if not required <= names or (scope == 'account_activity' and not names.intersection(uid_names)):
            raise ValueError('unrecognized main-account financial history columns')
        for row in reader:
            if no_data(row):
                continue
            uid = next((row[k] for k in uid_names if row.get(k)), None)
            if scope == 'account_activity' and uid is None or uid is not None and account_id(uid) != owner:
                raise ValueError('select the verified main account in this financial export')
            if scope == 'convert_orders':
                yield {'created': row['时间'], 'spent': row['卖出'], 'received': row['买入'],
                       'settled': row['更新日期'], 'status': row['状态']}
            elif scope == 'recurring_orders':
                yield {'created': row['创建时间'], 'spent': row['付款明细'] + ' ' + row['从'],
                       'received': row['到账数量'] + ' ' + row['到账币种'], 'plan': row['计划 ID'],
                       'settled': row['结算日期'], 'status': row['状态']}
            else:
                yield {k: v for k, v in row.items() if k is not None and k not in uid_names}
    rows = export_rows(path, read)
    with path.open('rb') as original:
        hasher = hashlib.sha256()
        for chunk in iter(lambda: original.read(1024 * 1024), b''):
            hasher.update(chunk)
        digest = hasher.hexdigest()
    return {**meta, 'start': start, 'end': end, 'rows': rows, 'file_digest': digest}


def futures_file(path, meta, product, kind, owner):
    from btc_node.binance_ledger import export_window
    _, _, zone = export_window(meta)
    url = urlsplit(meta['url'])
    if ((url.scheme, url.netloc, url.path) != ('https', 'www.binance.com', '/zh-CN/my/download-center')
            or meta['kind'] != kind or meta['product'] != product or meta['selected_product'] != product):
        raise ValueError('check the product and type on the original Binance download row')
    requested = datetime.strptime(meta['requested'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=zone)
    minute = requested.astimezone(timezone.utc).strftime('%Y%m%d%H%M')
    decode = {'合约 - 交易历史': lambda stream: trade_rows(stream, owner, zone),
              '合约 - 订单历史': lambda stream: order_rows(stream, owner, zone),
              '合约 - 持仓历史': lambda stream: closed_rows(stream, zone)}[kind]
    rows = export_rows(path, decode)
    # Empty rows and the position history lack a UID. Keep their native generation minute.
    if (not rows or kind == '合约 - 持仓历史') and minute not in path.name:
        raise ValueError('match the original filename to the selected download time')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    meta['file_digest'] = digest.hexdigest()
    return rows


def stage(directory, observation, trade_file, position_file=None, order_file=None, finance_files=None):
    if observation.pop('identity_url', '') != 'https://www.binance.com/zh-CN/my/dashboard':
        raise ValueError('read the main account identity from the Binance dashboard')
    uid = account_id(observation.pop('uid'))
    if uid != account_id(observation.pop('uid_after')):
        raise ValueError('the browser account changed during capture')
    allowed = BROWSER_SCOPES
    if not observation or set(observation) - allowed:
        raise ValueError('expected a Binance browser observation')
    for scope in observation.keys() & FINANCE_FILES.keys():
        path = (finance_files or {}).get(scope)
        if not path:
            raise ValueError('provide the native file for ' + scope)
        observation[scope] = finance_file(path, scope, observation[scope], uid)
    if trade_file or position_file or order_file:
        download = observation['download']
        if download.keys() & {'fills', 'orders', 'cycles', 'file_digest', 'contract_specification'}:
            raise ValueError('futures history comes from the original exchange files')
        product = download['product']
        if trade_file:
            download['fills'] = futures_file(trade_file, download, product, '合约 - 交易历史', uid)
        elif not order_file or position_file:
            raise ValueError('use a standalone order export or attach position history to the trade file')
        if product == 'COIN-M' and download.get('fills'):
            endpoint = 'https://dapi.binance.com/dapi/v1/exchangeInfo'
            instruments = {r['symbol'] for r in download['fills']}
            try:
                # Public contract specifications, shared by all accounts.
                with urlopen(endpoint, timeout=8) as response:
                    specs = json.load(response)['symbols']
                selected = {s['symbol']: {k:s[k] for k in ('contractSize', 'marginAsset')} for s in specs
                            if s.get('symbol') in instruments and 'contractSize' in s and 'marginAsset' in s}
                download['contract_specification'] = {'url': endpoint, 'as_of': now(), 'symbols': selected}
            except (URLError, OSError, ValueError, KeyError):
                pass  # Store the executions; the exchange can confirm their contract terms on a later overlap.
        for key, file, kind in [('cycles', position_file, '合约 - 持仓历史'), ('orders', order_file, '合约 - 订单历史')]:
            if file:
                meta = download['exports'][key] if trade_file else download
                if meta['period'] != download['period']:
                    raise ValueError('the supplementary export does not cover the selected period')
                download[key] = futures_file(file, meta, product, kind, uid)
    elif 'download' in observation:
        raise ValueError('supply the generated futures file for this window')
    body = json.dumps({'account': uid, 'scopes': observation}, ensure_ascii=False,
                      sort_keys=True, separators=(',', ':')).encode()
    key = hashlib.sha256(body).hexdigest()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, directory / (key + '.json'))
        finally:
            tmp.unlink(missing_ok=True)
    return key


def price_receipt(directory, key):
    from btc_node import binance_costs, binance_prices
    path = directory / (key + '.json')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != key:
        raise ValueError('the original browser receipt changed')
    body = json.loads(raw)
    for name, item in body['scopes'].items():
        if name not in binance_costs.SCOPES:
            continue
        finance = {}
        binance_costs.ingest(finance, name, item)
        moves, _ = binance_costs.movements(finance['finance'])
        requests = binance_prices.price_requests(moves)
        for order in finance['finance'].get('rwusd_redemptions', {}).get('records', {}).values():
            for at in (order['time'], order['expected_arrival']):
                requests['USDC'].add(binance_prices.previous_hour(at))
        rates = binance_prices.history(requests, directory / 'valuation-fx')
        if rates:
            item['acquisition_fx'] = rates
    if not any('acquisition_fx' in item for item in body['scopes'].values()):
        return key
    body['original_receipt'] = body.get('original_receipt',key)
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True,separators=(',',':')).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    with tempfile.NamedTemporaryFile(dir=directory,delete=False) as f:
        f.write(encoded)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name,directory/(digest+'.json'))
    return digest


def commit(command, key):
    query = {'method': 'trading.import_web_accounts', 'params': {'receipt': key},
             'operation_id': 'binance-web-cost-v2:' + key}
    reply = subprocess.run(command, input=json.dumps(query).encode(), capture_output=True)
    result = json.loads(reply.stdout)
    if not result.get('ok'):
        raise ValueError(str(result.get('message') or result.get('error', 'Docker account import failed')))
    return result['result']


def receive(config, command, *, trade_file=None, position_file=None, order_file=None, resume=None, finance_files=None):
    directory = Path(config['docker_service']['fact_bridge_dir']) / 'binance-web'
    if resume:
        if len(resume)!=64 or any(c not in '0123456789abcdef' for c in resume):
            raise ValueError('expected a native receipt digest')
        return commit(command, price_receipt(directory,resume))
    route = '/' + secrets.token_urlsafe(24)
    result = {}
    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def valid(self):
            return self.path == route and self.headers.get('Host') == authority

        def do_GET(self):
            if not self.valid():
                return self.send_error(404)
            body = ('<!doctype html><meta charset="utf-8"><title>本机币安对账</title>'
                    '<form method="post"><label>网页读取结果<textarea name="observation"></textarea></label>'
                    '<button>保存至本机 Docker</button></form>').encode()
            self.send_response(200)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'same-origin')
            self.send_header('Content-Security-Policy', "default-src 'none'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not self.valid() or self.headers.get('Origin') != 'http://' + authority:
                return self.send_error(403)
            size = int(self.headers.get('Content-Length', 0))
            if not 0 < size <= 8 * 1024**2:
                return self.send_error(413)
            try:
                data = parse_qs(self.rfile.read(size).decode(), strict_parsing=True)
                capture = json.loads(data['observation'][0])
                identity = {k: capture.pop(k) for k in ('identity_url', 'uid', 'uid_after')}
                if not capture or set(capture) - BROWSER_SCOPES:
                    raise ValueError('missing Binance browser scopes')
                result['scopes'] = {}
                for name, scope in capture.items():
                    saved = {}
                    result['scopes'][name] = saved
                    try:
                        files = (trade_file, position_file, order_file) if name == 'download' else (None, None, None)
                        key = stage(directory, {**identity, name: scope}, *files, finance_files=finance_files)
                        saved['receipt'] = key
                        saved.update(commit(command, price_receipt(directory,key)))
                    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
                        saved['error'] = str(error)
                        result['error'] = 'some browser scopes require resumption'
            except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
                result['error'] = str(error)
            self.send_response(200 if 'error' not in result else 422)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(('已接收' if 'error' not in result else '请查看本机导入结果').encode())

    with HTTPServer(('127.0.0.1', 0), Receiver) as server:
        authority = '127.0.0.1:' + str(server.server_port)
        server.timeout = 1
        print(json.dumps({'local_capture_url': 'http://' + authority + route}), flush=True)
        deadline = time.monotonic() + 600
        while not result and time.monotonic() < deadline:
            server.handle_request()
    if not result:
        return {'state': 'NO_BROWSER_CAPTURE'}
    return result
