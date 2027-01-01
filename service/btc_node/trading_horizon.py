"""One public depth observation for an already delivered protection horizon.

The delivery's original evaluation is the only enrollment. The node serving
that delivery can witness the last book while it is alive. No synthetic run,
new model work, account retrieval, order or retrospective quote.
"""
from datetime import datetime, timezone
from decimal import Decimal
from http.client import HTTPException
import sys
from threading import Event, Thread

from . import binance_prices, trading_hedge
from .codec import identity, millis, stamp, utc
from .database import Database


# Leave room for the server's normal half-second callback and receipt
# latency. Admit only an actual exchange update in the last three seconds.
LEAD_MS = 2000
MAX_DISTANCE_MS = 3000


def _name(end):
    return 'trading.horizon-book.' + str(end)


def _key(report_id, target, condition_id, end):
    return identity(report_id, target, condition_id, end)


def include_window(windows, item, report):
    """Take the exact decision, report, condition and original close, before pagination."""
    end = item['due_ms']
    for term in report.get('evaluation', ()):
        if (term.get('kind') == 'HEDGE' and term.get('due_ms') == end and term.get('close_ms', 0) > end
                and term.get('target') == item['target'] and term.get('condition_id') == item['condition_id']):
            key = _key(item['report_id'], item['target'], item['condition_id'], end)
            windows.setdefault(end, {})[key] = term['close_ms']


def _active(db):
    return (db.metadata('writer') or {}).get('owner') == 'DOCKER'


def outstanding(db):
    """Recover from the real unexpired receipts on startup or after a confirmed display."""
    from .trading_outcomes import _performance, timestamp
    windows = {}
    if _active(db):
        _performance(db, stamp(), from_at=timestamp(0), kind='HEDGE', timing='PROTECTION',
                     limit=1, open_only=True, book_windows=windows)
    return {end: bindings for end, bindings in windows.items() if not db.metadata(_name(end))}


def _validated(end, content, receipt):
    quote = trading_hedge.book(content, receipt)
    requested, received = millis(receipt['requested_at']), millis(receipt['received_at'])
    observed = millis(quote['observed_at'])
    if (not end - LEAD_MS <= requested <= received <= end or not end - MAX_DISTANCE_MS <= observed <= received
            or utc(receipt['received_at']) > datetime.fromtimestamp(end / 1000, timezone.utc)):
        raise ValueError('book outside the original closing interval')
    return quote


def read_edge(end):
    if not end - LEAD_MS <= millis() < end:
        return {'gap': 'OUTSIDE_CLOSING_INTERVAL'}
    try:
        content, receipt = binance_prices.perpetual_book(timeout=LEAD_MS / 1000)
        _validated(end, content, receipt)
    except (HTTPException, *binance_prices.ERRORS) as exc:
        return {'gap': 'NO_TIMELY_VERIFIED_BOOK', 'error': type(exc).__name__}
    return {'content': content, 'receipt': receipt}


def _warn(stage, error):
    print('Protection book ' + stage + ' unavailable: ' + type(error).__name__, file=sys.stderr, flush=True)


class HorizonBooks:
    """Use the existing socket service callback. No periodic database or network polling."""
    def __init__(self, settings):
        self.settings = settings
        self.windows = {}
        self.changed = Event()
        self.changed.set()
        self.busy = None

    def _refresh(self):
        db = Database(self.settings)
        try:
            db.execute('START TRANSACTION READ ONLY')
            self.windows = outstanding(db)
        finally:
            db.close()

    def _capture(self, end, bindings):
        # Network latency must never hold the node writer or the socket accept loop.
        result = read_edge(end)
        db = Database(self.settings)
        try:
            with db.writer(), db.transaction():
                close = max(bindings.values())
                if (_active(db) and millis() < close and not db.metadata(_name(end))
                        and not db.one("SELECT 1 FROM operations WHERE status<>'COMMITTED' LIMIT 1")):
                    db.metadata(_name(end), {'due_ms': end, 'close_ms': close, 'bindings': bindings,
                                             'recorded_at': stamp(), **result}, write=True)
        finally:
            db.close()

    def _complete(self, func, *args):
        try:
            func(*args)
        except Exception as exc:
            # Evidence failure is local to this window. Never fail a delivery,
            # print an account or retry an uncertain database mutation.
            _warn(func.__name__, exc)

    def observe(self):
        if self.busy is not None and self.busy.is_alive():
            return
        if self.windows and (end := min(self.windows)) - millis() <= LEAD_MS:
            args = (self._capture, end, self.windows.pop(end))
        elif self.changed.is_set():
            self.changed.clear()
            args = (self._refresh,)
        else:
            return
        try:
            self.busy = Thread(target=self._complete, args=args, name='protection-book', daemon=True)
            self.busy.start()
        except RuntimeError as exc:
            _warn('admission', exc)


def closing_book(db, anchor, target, condition_id, end, known):
    if anchor.get('clock') != 'DELIVERED' or not anchor.get('report_id'):
        return None
    sample = db.metadata(_name(end))
    if not sample:
        return None
    key = _key(anchor['report_id'], target, condition_id, end)
    if (sample.get('due_ms') != end or not end <= known < sample.get('bindings', {}).get(key, 0)
            or millis(sample['recorded_at']) > known):
        return None
    if 'gap' in sample:
        return {'gap': sample['gap']}
    try:
        quote = _validated(end, sample['content'], sample['receipt'])
        if millis(quote['received_at']) > millis(sample['recorded_at']):
            return {'gap': 'UNVERIFIED_HORIZON_CLOCK'}
    except binance_prices.ERRORS:
        return {'gap': 'UNVERIFIED_HORIZON_BOOK'}
    return {'quote': quote, 'receipt': sample['receipt'], 'content': sample['content']}


def compare(record, depth, entry, exit_book, funding_rows, proxy):
    """Same reference size, at displayed prices, with the original signed fee held constant.

    Opening a short sells at the first bid and covers at the last ask.
    Retaining a short postpones a buy, so subtract only the change in fees.
    This comparison cannot establish account capacity, a fill or actual slippage.
    """
    from .trading_decisions import _amount_text as amount
    start, finish = millis(entry['observed_at']), millis(exit_book['observed_at'])
    if (not start <= millis(entry['received_at']) < finish
            or exit_book['update_id'] <= entry['update_id']):
        return {'gap': 'NO_DISTINCT_DELIVERED_BOOKS'}
    policy = record['payload']['policy']
    state = policy.get('position_status')
    if state not in ('ABSENT', 'PRESENT') or not depth.get('quantity_btc'):
        return {'gap': depth.get('gap', 'NO_CONFIRMED_COMPARISON_SIZE')}
    opening = state == 'ABSENT'
    side = 'bid' if opening else 'ask'
    size = Decimal(depth['quantity_btc'])
    legs = {'entry': {'side': side, 'price': entry[side + 'Price'], 'depth_btc': entry[side + 'Qty']},
            'exit': {'side': 'ask', 'price': exit_book['askPrice'], 'depth_btc': exit_book['askQty']}}
    result = {'basis': 'OBSERVED_BOOK_FIXED_RATE', 'comparison': 'OPEN_MINUS_NONE' if opening else 'HOLD_MINUS_COVER',
              'quantity_btc': depth['quantity_btc'], **legs, 'slippage': 'UNOBSERVED',
              'account_capacity': 'NOT_INFERRED', 'entry_at': entry['observed_at'], 'exit_at': exit_book['observed_at']}
    short = [name for name, leg in legs.items() if Decimal(leg['depth_btc']) < size]
    if short or size <= 0:
        return {**result, 'gap': 'INSUFFICIENT_SAME_SIZE_DEPTH', 'short_legs': short}
    initial = Decimal(legs['entry']['price'])
    final = Decimal(legs['exit']['price'])
    gross = (initial - final) * size
    result['gross_usdt'] = amount(gross)
    result['gross_minus_trade_proxy_usdt'] = amount(
        gross - (Decimal(proxy['entry']['price']) - Decimal(proxy['exit']['price'])) * size)
    fee = trading_hedge._verified_fee(policy.get('futures_refresh') or {}, entry)
    if not fee:
        return {**result, 'gap': 'NO_VERIFIED_TAKER_RATE'}
    factor = Decimal(fee['taker_bps']) * size / 10000
    fees = (final + initial if opening else final - initial) * factor
    result.update(taker_bps=fee['taker_bps'], fee_as_of=fee['as_of'],
                  entry_taker_usdt=amount(initial * factor), exit_taker_usdt=amount(final * factor),
                  incremental_fees_usdt=amount(fees))
    if funding_rows is None:
        return {**result, 'gap': 'FUNDING_UNVERIFIED'}
    settlements = [row for row in funding_rows if start < row['fundingTime'] <= finish]
    funding = size * sum((Decimal(row['markPrice']) * Decimal(row['fundingRate'])
                          for row in settlements), Decimal(0))
    return {**result, 'settlements': len(settlements), 'funding_usdt': amount(funding),
            'net_before_unobserved_slippage_usdt': amount(gross + funding - fees)}
