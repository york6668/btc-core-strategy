"""Business use, as distinct from physical presence. All clocks are UTC milliseconds."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from .codec import Conflict, encode, identity, millis, stamp
from .entities import key, links
from .lifecycle import checkpoint

HOUR = 3600000
DAY = 24 * HOUR
BATCH = 256
BYTES = 32 * 1024 * 1024
# The collector asks for 15 days to compute its closed 14d windows. The
# seller model also consumes the preceding 30 complete days for normalization.
WINDOWS = {
    **{s: 15 * DAY for s in ('stock_5m_public', 'spot_cvd_long', 'derivative_cvd_long',
        'derivative_oi_long', 'hyperliquid_oi_long', 'hyperliquid_funding_long',
        'bybit_liquidation_long', 'funding_long')},
    'stock_1h_public': 336 * HOUR, 'stock_price_public': 60000,
    'equity_positioning': 45 * DAY, 'equity_volatility': 45 * DAY,
    'stablecoin_supply_long': 40 * DAY, 'seller_exhaustion_daily': 397 * DAY,
    **{s: 240 * HOUR for s in ('binance_spot_1h', 'coinbase_spot_1h', 'kraken_spot_1h',
        'binance_index_1h', 'binance_oi_1h', 'binance_mark_1h', 'binance_futures_1h', 'binance_funding')},
    'binance_spot_1d': 90 * DAY, 'binance_spot_1w': 52 * 7 * DAY,
}
OLD_STORE = {
    'legacy_row_blobs': (4, ('database_key', 'table_name', 'row_key', 'digest')),
    'legacy_row_identity': (3, ('database_key', 'table_name', 'row_key', 'implicit_rowid', 'rowid_alias', 'source_order')),
    'legacy_rows': (3, ('database_key', 'table_name', 'row_key', 'digest')),
    'legacy_databases': (1, ('database_key', 'schema_digest', 'source_signature')),
    'mo_completion_attempt': (4, ('kind', 'review_id', 'proof_identity', 'outcome', 'completed_at',
                                  'accepted_market_assessment', 'report_fingerprint')),
    'mo_baseline': (1, ('kind', 'review_id', 'completed_at', 'proof_identity')),
    'mo_review': (1, ('review_id', 'payload', 'context_snapshot', 'created_at')),
    'mo_retrieval': (1, ('retrieval_id', 'provenance', 'retrieved_at')),
    'mo_evidence': (1, ('evidence_id', 'payload', 'first_seen')),
}
OLD_DATABASES = {'market_observation.sqlite3', 'hourly_observations.sqlite3',
                 'v4/market_observation.sqlite3', 'v4/sensing.sqlite3', 'v4/strategy.sqlite3'}
HASH = re.compile('[0-9a-f]{64}')


def since(series, at):
    """Allow only the current consumer window, including the oldest closed bar."""
    span = WINDOWS.get(series)
    if span is None:
        return None
    if series == 'binance_spot_1w':
        # Exchange weeks start on Monday. Epoch day zero was Thursday.
        return ((at // DAY + 3) // 7 * 7 - 3) * DAY - span
    unit = DAY if series in ('binance_spot_1d', 'seller_exhaustion_daily') else (
        HOUR if span == 240 * HOUR or series == 'stock_1h_public' else 1)
    return at // unit * unit - span


def pages(rows, length=lambda row: 0):
    page, size = [], 0
    for row in rows:
        n = length(row)
        if page and (len(page) == BATCH or size + n > BYTES):
            yield page
            page, size = [], 0
        page.append(row)
        size += n
    if page:
        yield page


def placeholders(n):
    return '(' + ','.join(['%s'] * n) + ')'


def selected(db, sql, ids):
    for page in pages(ids):
        yield from db.rows(sql + placeholders(len(page)), tuple(page))


def digests(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from digests(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from digests(item)
    elif isinstance(value, str) and 64 <= len(value) <= 71:
        digest = value.removeprefix('sha256:')
        if HASH.fullmatch(digest):
            yield digest


def active_runs(db):
    root = db.settings.get('release_root')
    if root:
        for path in (Path(root).parent / 'runs').glob('*.json'):
            row = json.loads(path.read_bytes())
            if row.get('status') == 'ACTIVE':
                yield row['run_id']


def comparison_until(term):
    """Allow four weekly reviews of a delivered result. Never a new collection window."""
    close = term.get('close_ms') or 0
    if (term.get('kind') in ('HEDGE', 'SPOT', 'MONTHLY', 'TOPUP') and term.get('target')
            and term.get('condition_id') and 0 < (term.get('due_ms') or 0) < close):
        return close + 28 * DAY
    return close


def same_comparison(view, term):
    return (all(view.get(k) == term[k] for k in ('target', 'condition_id', 'kind', 'due_ms'))
            and all(view.get(k) == term[k] for k in ('asset', 'basket') if term.get(k)))


def settled_comparison(row, view, term, report_id):
    """Use only the exact original, completed observation known and recorded before closure."""
    return (view.get('clock') == 'DELIVERED' and view.get('interim') is False
            and view.get('report_id') == report_id and same_comparison(view, term)
            and term['due_ms'] <= row['known_ms'] <= row['recorded_ms'] < term['close_ms']
            and view.get('end_at') and millis(view['end_at']) == term['due_ms'])


def effective_until(payload, valid):
    result = payload.get('result') if isinstance(payload, dict) else None
    result = result if isinstance(result, dict) else {}
    end = min((millis(x) for x in (valid, result.get('valid_until')) if x), default=None)
    # Only a displayed comparison is independently recoverable after
    # replacement. The current owner points to the actual original open
    # conditions. Reprinting a condition must never pin all intermediate plans.
    required = None
    if isinstance(payload, dict) and payload.get('cutoff') and (payload.get('window') or {}).get('close_at'):
        required = millis(payload['window']['close_at'])
    if isinstance(payload, dict) and payload.get('status') == 'DELIVERED' and payload.get('receipt'):
        required = max((comparison_until(t) for t in payload.get('evaluation', ()) if t.get('close_ms')), default=None)
    return end, required


def live_links(state, now):
    """An obsolete predecessor is not a dependency just because a text mentions it."""
    payload = state.get('payload') or {}
    if not isinstance(payload, dict):
        payload = {}
    source = payload
    payload = {k: v for k, v in payload.items() if k not in (
        'predecessor_reviews', 'condition_sources', 'open_prior_conditions', 'previous', 'supersedes', 'replaces')}
    # A PLAN contains a comparison copy of the market. Its condition summary
    # is a display, never a second owner of past review obligations.
    if isinstance(payload.get('market_inputs'), dict):
        payload['market_inputs'] = {
            k: {**v, 'conditions': {cid: c for cid, c in v['conditions'].items()
                                    if c.get('close_at') and c.get('observation_end') and millis(c['close_at']) > now}}
            if isinstance(v, dict) and isinstance(v.get('conditions'), dict) else v
            for k, v in payload['market_inputs'].items()}
    result = payload.get('result') or {}
    if isinstance(result, dict) and 'conditions' in result:
        payload['result'] = {**result, 'conditions': [c for c in result['conditions']
            if c.get('close_at') and c.get('observation_end') and millis(c['close_at']) > now]}
        live = {c['id'] for c in payload['result']['conditions']}
        for name in ('condition_sources', 'predecessor_reviews'):
            payload[name] = {k: v for k, v in source.get(name, {}).items() if k in live}
        payload['open_prior_conditions'] = [c for c in source.get('open_prior_conditions', ())
                                            if c.get('close_at') and millis(c['close_at']) > now]
    if isinstance(payload.get('member_reviews'), dict):
        payload['member_reviews'] = {k: {a: b for a, b in item.items() if a != 'previous'}
                                     for k, item in payload['member_reviews'].items()}
    if isinstance(result, dict) and isinstance(result.get('topup'), dict):
        # The observed alternative is a completed, numeric comparison. It
        # cannot keep every earlier plan, market and signed ledger reachable.
        topup = result['topup']
        groups = {k: {**g, 'cases': [{a: b for a, b in c.items() if a != 'research_only'}
                                      for c in g.get('cases', ())]}
                  for k, g in topup.get('groups', {}).items()}
        payload['result'] = {**payload['result'], 'topup': {**topup, 'groups': groups}}
        for group in groups.values():
            if group.get('recovery'):
                group['recovery'] = {k: v for k, v in group['recovery'].items()
                                     if k not in ('original_decision', 'resolved_tests', 'change_ref')}
    dependencies = state.get('dependencies', ())
    if source.get('replaces'):
        dependencies = [dep for dep in dependencies
                        if dep != {'type': 'ENTITY', **source['replaces']}]
    return {'payload': payload, 'dependencies': dependencies}


class Scope:
    """Reachable identities in a single database snapshot. No work queue or writes.

    Memory scales with the live read model, never with historical versions,
    historical account payloads, all file paths or the count of dependencies.
    """
    def __init__(self, db, at):
        self.db, self.at = db, at
        self.day = datetime.fromtimestamp(at / 1000, ZoneInfo('Asia/Tokyo')).date().isoformat()
        root = db.settings.get('release_root')
        self.run_generation = (Path(root).parent / 'runs').stat().st_mtime_ns if root else None
        self.runs = set(active_runs(db))
        release = Path(root).parent / 'current' / 'RELEASE.json' if root else None
        self.direct = bool(release and release.is_file() and not self.runs
                           and json.loads(release.read_bytes()).get('data_schema') == 'BTC_NODE_DIRECT'
                           and (db.metadata('writer') or {}).get('owner') == 'DOCKER')
        self.replaced = {r['database_key'] for r in db.rows(
            "SELECT database_key,path FROM legacy_databases WHERE namespace='strategy'")
            if r['path'] in OLD_DATABASES and self.direct}
        self.blobs, self.documents, self.observations, self.sources = set(), set(), set(), set()
        self.heads, self.versions, self.refs = {}, set(), set()
        self.metadata, self.receipts, self.originals, self.retrievals = set(), set(), set(), set()
        self.pending, self.paths = deque(), set()
        self.review_causes = set()
        self.materials = {'trading.material.' + identity(run) for run in self.runs}
        self.copies = set()
        self.attempts = set()
        self.live_accounts = set()
        self.committed_accounts = set()
        self.current_facts = set()
        self.catalog_paths = set()
        self.manifests, self.attachments, self.unsettled = set(), set(), set()
        self.unknown_series = set()
        self.supported = db.one('SELECT version FROM node_schema WHERE singleton=1')['version'] >= 2
        self.revision = db.one('SELECT revision FROM content_epoch WHERE singleton=1')['revision'] if self.supported else None
        self._roots()
        self._resolve()
        checkpoint()
        self._series()
        self._reader()
        self._metadata()
        checkpoint()
        self._catalog()
        self._remaining()

    def _enqueue(self, owner, version=None):
        if not version:
            version = self.heads.get(owner)
            if not version:
                row = self.db.one('SELECT current_version FROM entities WHERE entity_key=%s', (owner,))
                if not row:
                    return
                version = row['current_version']
                self.heads[owner] = version
        if (owner, version) not in self.versions:
            self.versions.add((owner, version))
            self.pending.append((owner, version))

    def _report(self, identifier):
        if isinstance(identifier, str) and identifier.startswith(('trading/report/', 'trading/feedback/')):
            self._enqueue(key('DELIVERY', identifier))

    def _original_attempt(self, record):
        """Only release a completed non-send with the receipt for that exact attempt."""
        payload = record['payload']
        status = payload.get('status') or {}
        if not isinstance(status, dict) or status.get('state') != 'NOT_SENT_CONFIRMED':
            return True
        attempt, path = status.get('attempt') or {}, status.get('receipt') or ''
        if (status.get('attempts') != 1 or attempt.get('delivery_id') != record['object_id']
                or not attempt.get('attempt_id') or attempt['attempt_id'] not in status.get('attempt_records', {})
                or not re.fullmatch('receipt-[0-9a-f]{64}[.]json', path)):
            return True
        from .trading_delivery import _archived_receipt
        receipt = _archived_receipt(self.db, record['object_id'], path)
        if not isinstance(receipt, dict):
            return True
        artifact = self.db.value(payload['artifact_digest'])
        return not (receipt.get('absence_confirmed') is True and receipt.get('attempt_id') == attempt['attempt_id']
                    and attempt.get('destination') and receipt.get('destination') == attempt['destination']
                    and artifact.get('destination') == attempt['destination']
                    and not (payload.get('recovery') or {}).get('attempts'))

    def _roots(self):
        from . import trading_decisions, trading_policy
        from .entities import Entities
        db = self.db
        objects = Entities(db)
        ended = None
        for row in db.rows("SELECT entity_key,current_version,kind,object_id,valid_until_ms FROM entities "
                "WHERE active=1 AND (object_id LIKE 'trading/%%' OR kind IN ('DELIVERY','FACT_PROJECTION','PROFILE') "
                "OR valid_until_ms>%s) OR (kind='REVIEW' AND object_id LIKE 'trading/cycle/%%/hourly')", (self.at,)):
            if not row['object_id'].startswith('trading/'):
                record = objects.get(row['kind'], row['object_id'])
                if row['kind'] == 'DELIVERY':
                    if not self._original_attempt(record):
                        continue
                elif not objects.available(record):
                    continue
            if row['kind'] == 'PLAN' and row['object_id'].startswith(trading_decisions.PERSONAL_PREFIX):
                # An effective termination ends this plan's independent use.
                # A pending delivery or open comparison can still reach it
                # through its exact version. Keep the policy's ending itself.
                if ended is None:
                    ended = trading_policy.ended_plans(db, stamp(datetime.fromtimestamp(self.at / 1000, timezone.utc)))
                if row['object_id'].removeprefix(trading_decisions.PERSONAL_PREFIX) in ended:
                    continue
            # Keep authoritative inputs, live obligations and current decisions for
            # replacement. Their execution validity is enforced at the point of use.
            if row['object_id'].startswith(('trading/forecast/', 'trading/research/')) and (
                    row['valid_until_ms'] or 0) <= self.at:
                continue
            self.heads[row['entity_key']] = row['current_version']
            self._enqueue(row['entity_key'])
            if not self.supported and row['object_id'] == 'trading/accounts/binance':
                # The one-time cost reconstruction requires the previous
                # signed state. It is not a recurring retention category.
                prior = db.one('SELECT version FROM entity_versions WHERE entity_key=%s AND version<%s '
                               'ORDER BY version DESC LIMIT 1', (row['entity_key'], row['current_version']))
                if prior:
                    self._enqueue(row['entity_key'], prior['version'])
        if self.supported:
            # Only open tests and bounded review of displayed comparisons survive
            # replacement. Neither purpose makes old advice executable.
            for row in db.rows('SELECT entity_key,version FROM revision_index WHERE required_until_ms>%s',
                               (self.at,)):
                self._enqueue(row['entity_key'], row['version'])
        # An in-flight research attempt is a transport obligation, including
        # a result whose effect has not been confirmed yet.
        from . import deep_gate
        for claim in deep_gate.status(db).get('claims', {}).values():
            if claim.get('state') in ('CLAIMED', 'UNKNOWN') and (claim.get('issue_id') or '').startswith('trading/research/'):
                self._enqueue(key('RESEARCH', claim['issue_id']))
        # A newer page can replace the base before an earlier notification
        # is verified. Only the pending index owns those older receipts.
        for r in db.rows("SELECT name,digest FROM node_metadata WHERE name LIKE 'trading.report.edition.%%' "
                         "OR name LIKE 'trading.report.page.%%' OR name LIKE 'trading.publication.notifications.%%' "
                         "OR name LIKE 'trading.reported.%%' OR name LIKE %s", ('trading.report.day.%.'+self.day,)):
            value = db.value(r['digest'])
            if r['name'].startswith('trading.publication.notifications.') and isinstance(value, list):
                for identifier in value:
                    self._report(identifier)
            elif isinstance(value, dict):
                self._report(value.get('report_id'))
                for identifier in value.get('obligation_ids', ()):
                    self._report(identifier)
        # An intraday report can settle a still-open change even when a later
        # edition already replaced it as base. A recovery must be able to prove
        # the display, including its immutable decision and exact original body.
        if db.one("SELECT 1 FROM entities WHERE active=1 AND kind='DELIVERY' "
                  "AND object_id LIKE 'trading/feedback/%%' LIMIT 1"):
            from . import trading, trading_delivery
            for notice, report in trading_delivery.confirmed_updates(db, trading.destination(db), stamp(datetime.fromtimestamp(self.at / 1000, timezone.utc))):
                self._report(report['report_id'])
                self._report(report['document'].get('base_report_id'))
        # Never retire the evidence of an unresolved writer or transport.
        for r in db.rows("SELECT request_digest,result_digest FROM operations WHERE status<>'COMMITTED'"):
            for d in r.values():
                if d:
                    self.blobs.add(d)
                    self.refs.update(digests(db.value(d)))
        # Hourly thesis checks and source-bound profile validation already
        # have owners. Propagating every previous market change back to its
        # own thesis created an unbounded circular review list.
        for row in db.rows("SELECT e.entity_key,r.cause_key,MAX(r.cause_version) AS cause_version "
                           "FROM review_requirements r JOIN entities e USING(entity_key) "
                           "JOIN entity_versions v ON v.entity_key=e.entity_key AND v.version=e.current_version "
                           "WHERE r.resolved_ms IS NULL AND r.opened_ms>=v.recorded_ms AND e.active=1 "
                           "AND e.kind NOT IN ('FACT_PROJECTION','PROFILE','DELIVERY','HYPOTHESIS','REVIEW') "
                           "AND (e.valid_until_ms IS NULL OR e.valid_until_ms>%s) GROUP BY e.entity_key,r.cause_key",
                           (self.at,)):
            if row['entity_key'] in self.heads:
                self.review_causes.add((row['entity_key'], row['cause_key'], row['cause_version']))
                if db.one('SELECT 1 FROM entity_versions WHERE entity_key=%s AND version=%s',
                          (row['cause_key'], row['cause_version'])):
                    self._enqueue(row['cause_key'], row['cause_version'])

    def _include(self, value):
        self.refs.update(digests(value))
        for target, version, kind, digest in links(value):
            if kind == 'ENTITY':
                self._enqueue(target, version)
            elif kind == 'OBSERVATION':
                self.observations.add(target)
            self.refs.add(digest)

    def _account_uses(self, state, histories):
        """Verify the whole receipt while scanning large histories one at a time.

        These independent ledger fields have no conditional expiry rules.
        Their links enter this scope once, even when many receipts refer to
        unchanged parts. No cached object or partial account leaves the scan.
        """
        from .account_storage import component
        payload = {}
        # Match codec.encode's sorted, compact JSON with one trailing newline.
        checksum = hashlib.sha256(b'{')
        for index, (name, entry) in enumerate(sorted(state['account_parts'].items())):
            if index:
                checksum.update(b',')
            checksum.update(encode(name)[:-1] + b':')
            prior = histories.get(name)
            if prior and prior[0] == entry:
                data = prior[1]
            else:
                value = component(self.db, entry)
                data = encode(value)
                if name in ('acquisition_fx', 'fills', 'finance'):
                    self._include(value)
                    histories.pop(name, None)
                    if len(data) + sum(len(v) for _, v in histories.values()) <= BYTES:
                        histories[name] = (entry, data)
                else:
                    payload[name] = value
                del value
            checksum.update(memoryview(data)[:-1])
        checksum.update(b'}\n')
        if checksum.hexdigest() != state['payload_digest']:
            raise Conflict('main-account components do not reconstruct the signed projection')
        return {'payload': payload, 'dependencies': state.get('dependencies', ())}

    def _comparisons(self, report_id, payload):
        if payload.get('status') != 'DELIVERED' or not payload.get('receipt'):
            return
        by_target = {}
        for term in payload.get('evaluation', ()):
            if comparison_until(term) > self.at:
                by_target.setdefault(term['target']['digest'], []).append(term)
        for target, terms in by_target.items():
            for row in self.db.rows('SELECT d.source_key,d.source_version,v.digest,v.known_ms,v.recorded_ms '
                    'FROM dependencies d JOIN entity_versions v ON d.source_key=v.entity_key AND d.source_version=v.version '
                    "WHERE d.target_type='BLOB' AND d.relation='BENCHMARK_TARGET' AND d.target_key=%s", (target,)):
                view = self.db.value(row['digest'])['payload'].get('benchmark_comparison') or {}
                for term in terms:
                    if self.at < term['close_ms']:
                        # Several assets in a single portfolio share the target digest.
                        # An open sibling cannot extend the life of another comparison.
                        if not same_comparison(view, term) or (view.get('clock') == 'DELIVERED'
                                                               and view.get('report_id') != report_id):
                            continue
                    elif not settled_comparison(row, view, term, report_id):
                        continue
                    self._enqueue(row['source_key'], row['source_version'])
                    break

    def _pending_position_reviews(self, notice):
        # Closing a condition ends its forecast. A draft can still need the
        # original review to prove that a later displayed hedge replaced it.
        from . import trading_decisions as decisions
        from .entities import Entities
        from .trading_delivery import _unassigned_direction, pending_position_risk
        objects, versions = Entities(self.db), {}
        if _unassigned_direction(notice):
            ref = notice['decision']
            original = objects.get('PLAN', ref['object_id'], version=ref['version'])
            if not original or decisions.binding(original) != ref:
                return
        else:
            pending = pending_position_risk(self.db, notice, notice.get('destination'))
            if not pending:
                return
            _, _, original = pending
        for condition in decisions.position_choice(original['payload']['result']).get('conditions') or ():
            origin, ids, prior = decisions._condition_review_sources(objects, original, condition, versions)
            self._enqueue(key(origin['kind'], origin['object_id']), origin['version'])
            for identifier in ids:
                self._enqueue(key('REVIEW', identifier))
            if prior:
                self._enqueue(key('REVIEW', prior['object_id']), prior['version'])

    def _resolve(self):
        db = self.db
        histories, required = {}, set()
        while self.pending:
            checkpoint()
            owner, revision = self.pending.popleft()
            row = db.one('SELECT e.kind,e.object_id,e.current_version,v.digest,v.source_ref FROM entities e JOIN entity_versions v '
                         'USING(entity_key) WHERE e.entity_key=%s AND v.version=%s', (owner, revision))
            if row is None:
                raise Conflict('missing active revision in recovery graph')
            if owner not in self.heads:
                self.heads[owner] = row['current_version']
                self._enqueue(owner)
            self.blobs.add(row['digest'])
            state = db.value(row['digest'])
            if 'account_parts' in state:
                required.update((row['digest'], part) for part in digests(state['account_parts']))
                state = self._account_uses(state, histories)
            payload = state.get('payload') or {}
            if row['kind'] == 'FACT_PROJECTION' and row['object_id'].startswith('trading/accounts/'):
                from .codec import fingerprint
                ref = row['source_ref']
                self.live_accounts.add(ref if HASH.fullmatch(ref) else fingerprint(ref.encode()))
            if row['kind'] == 'DECISION' and row['object_id'].startswith('trading/market/') and revision == row['current_version']:
                self.materials.add('trading.material.' + identity(row['source_ref']))
            if (row['kind'] == 'HYPOTHESIS' and row['object_id'].startswith('trading/cycle/')
                    and revision == row['current_version']):
                self._enqueue(key('REVIEW', row['object_id'] + '/recap/' + str(revision)))
            if row['kind'] == 'HYPOTHESIS' and row['object_id'].startswith('trading/forecast/'):
                if (payload.get('window') or {}).get('close_at') and millis(payload['window']['close_at']) > self.at:
                    for suffix in ('/comparison', '/settlement', '/resolution', '/dispute'):
                        self._enqueue(key('REVIEW', row['object_id'] + suffix))
            if row['kind'] == 'DELIVERY':
                if (revision == row['current_version'] and payload.get('status') == 'OPEN'
                        and payload.get('scope') == 'DIRECTION'):
                    self._pending_position_reviews(payload)
                self._comparisons(row['object_id'], payload)
                attempt = payload.get('attempt') or {}
                if attempt.get('attempt_id'):
                    self.attempts.add(attempt['attempt_id'])
                doc = payload.get('document') or {}
                if doc.get('public_market') and payload.get('destination'):
                    from .trading_public_report import _edition_key
                    self.copies.add(_edition_key(payload['destination'], doc['public_market'], doc.get('base_report_id')))
                if not row['object_id'].startswith('trading/'):
                    # The original outbox binds unresolved attempts by relative path.
                    def remember(item):
                        if isinstance(item, dict):
                            for child in item.values():
                                remember(child)
                        elif isinstance(item, list):
                            for child in item:
                                remember(child)
                        elif isinstance(item, str) and item.endswith(('.json', '.txt')):
                            self.paths.add(Path(item).name)
                    remember(payload)
                for name in ('report_id', 'supersedes'):
                    self._report(payload.get(name))
                for identifier in payload.get('obligation_ids', ()):
                    self._report(identifier)
                if not payload.get('decisions'):
                    self._report((payload.get('document') or {}).get('base_report_id'))
                self._report((payload.get('change') or {}).get('base_report_id'))
            elif row['kind'] in {'PLAN', 'DECISION'}:
                from .trading_decisions import _review_id
                result = payload.get('result') or {}
                for c in [*result.get('conditions', ()), *payload.get('open_prior_conditions', ())]:
                    if c.get('close_at') and c.get('observation_end') and millis(c['close_at']) > self.at:
                        cid = c['condition_id'] if 'target' in c else c['id']
                        source = c.get('target') or ((payload.get('condition_sources') or {}).get(cid) or {}).get('target')
                        if isinstance(source, dict) and source.get('kind') and source.get('version'):
                            self._enqueue(key(source['kind'], source['object_id']), source['version'])
                        origin = c.get('origin') or source or {**row, 'version': revision}
                        self._enqueue(key('REVIEW', _review_id(origin, cid)))
            self._include(live_links(state, self.at))
            # Source blobs can be cited directly, outside a typed payload.
            for edge in db.rows("SELECT target_key FROM dependencies WHERE source_key=%s "
                                "AND source_version=%s AND target_type='BLOB'", (owner, revision)):
                self.refs.add(edge['target_key'])
            del state, payload
        histories.clear()
        self.blobs.update(r['digest'] for r in selected(db, 'SELECT digest FROM blobs WHERE digest IN ', self.refs))
        if self.supported:
            for row in selected(db, 'SELECT manifest,digest FROM account_parts WHERE manifest IN ', self.blobs.copy()):
                self.manifests.add(row['manifest'])
                self.blobs.add(row['digest'])
                required.discard((row['manifest'], row['digest']))
            if required:
                raise Conflict('missing live account component binding')

    def _series(self):
        db = self.db
        for pair in db.rows('SELECT DISTINCT product,series FROM observations'):
            start = since(pair['series'], self.at)
            if start is None:
                # The reader cannot use unclassified series. Protect just
                # their data and provenance until a window is known.
                self.unknown_series.add(pair['series'])
                for row in db.iter_rows('SELECT observation_key,source_digest FROM observations '
                                        'WHERE product=%s AND series=%s', (pair['product'], pair['series'])):
                    self.observations.add(row['observation_key'])
                    self.refs.add(row['source_digest'])
                continue
            # Repeated rolling packages may have revised the same point thousands
            # of times. Only the latest known revision serves the current curve.
            rows = db.iter_rows('SELECT observation_key,digest,source_digest FROM (SELECT observation_key,'
                'digest,source_digest,ROW_NUMBER() OVER(PARTITION BY item_key ORDER BY known_ms DESC,sequence DESC) rn '
                'FROM observations WHERE product=%s AND series=%s AND observed_ms>=%s AND known_ms<=%s) w WHERE rn=1',
                (pair['product'], pair['series'], start, self.at))
            for r in rows:
                self.observations.add(r['observation_key'])
                self.blobs.add(r['digest'])
                self.sources.add(r['source_digest'])
        for r in selected(db, 'SELECT digest,source_digest FROM observations WHERE observation_key IN ', self.observations):
            self.blobs.add(r['digest'])
            self.sources.add(r['source_digest'])
        # Preserve the original bridge only where a consumer cites the actual
        # package. Extracted price points retain their source and knowledge clocks.
        for row in db.iter_rows('SELECT source_digest,original_digest FROM series_originals'):
            if row['original_digest'] in self.refs or row['source_digest'] in self.refs:
                self.sources.add(row['source_digest'])
                self.originals.add(row['source_digest'])
                self.blobs.add(row['original_digest'])
        for row in selected(db, 'SELECT source_digest,retrieval_key FROM series_retrievals WHERE source_digest IN ',
                            self.originals):
            self.retrievals.add(row['retrieval_key'])
        self.blobs.update(self.sources)
        self.blobs.update(r['identity_digest'] for r in db.rows('SELECT identity_digest FROM instruments'))

    def _reader(self):
        from .reader_retention import expired, obsolete_messages
        db = self.db
        self.receipts = {k for k, digest, size in expired(db) if digest not in self.refs}
        self.retired_reader = obsolete_messages(db, self.receipts)
        for r in db.iter_rows('SELECT chat_id,message_id,revision,raw_digest FROM collector_attachments '
                              'WHERE raw_digest IS NOT NULL'):
            if (r['chat_id'], r['message_id'], r['revision']) not in self.receipts:
                self.blobs.add(r['raw_digest'])
                self.attachments.add(r['raw_digest'])

    def _metadata(self):
        db = self.db
        # A price or disclosure can be used by the adopted material before
        # a specific valuation cites it. Its original retrieval metadata is
        # part of the same reference, regardless of metadata iteration order.
        for r in selected(db, 'SELECT digest FROM metadata_blobs WHERE name IN ', self.materials):
            self.blobs.add(r['digest'])
        for row in db.iter_rows('SELECT name,digest FROM node_metadata'):
            n = row['name']
            suffix = n.rsplit('.', 1)[-1]
            if n.startswith('failure:'):
                continue  # Failure metadata records closure. Unresolved records use the original receipt.
            if n.startswith('trading.send.recovery.') and not self.runs:
                continue  # Only the original live run can attempt another recovery send.
            if n.startswith('trading.public.copy.'):
                if n not in self.copies and not self.runs:
                    continue
            elif n.startswith('trading.request.'):
                if db.value(row['digest']) not in self.attempts:
                    continue
            elif n.startswith(('trading.public.', 'trading.hedge_sample.')) and HASH.fullmatch(suffix):
                if suffix not in self.blobs:
                    continue
            elif n.startswith('trading.horizon-book.'):
                # The review carries its own bound evidence. No later request
                # may use this transient market observation past its window.
                if db.value(row['digest'])['close_ms'] <= self.at:
                    continue
            elif n.startswith('trading.regular-close.'):
                if millis(db.value(row['digest'])['valid_until']) <= self.at:
                    continue
            elif n.startswith('trading.material.') and n not in self.materials:
                continue
            elif n.startswith('trading.report.day.') and suffix != self.day:
                continue
            elif n.startswith('seller.ref-repair:') and n.split(':', 1)[1] not in self.sources:
                continue
            elif n.startswith('trading.feedback.archive.') or n in (
                       'trading.policy.bootstrap', 'trading.legacy-continuity', 'catalog.raw-directories:strategy',
                       'catalog.dependencies:strategy', 'rollback.export', 'import:strategy'):
                continue
            self.metadata.add(n)
            self.blobs.add(row['digest'])
        pending = self.metadata.copy()
        while pending:
            references = {r['digest'] for r in selected(db, 'SELECT digest FROM metadata_blobs WHERE name IN ', pending)}
            self.blobs.update(references)
            missing = {'trading.public.' + d for d in references} - self.metadata
            pending = set()
            for r in selected(db, 'SELECT name,digest FROM node_metadata WHERE name IN ', missing):
                pending.add(r['name'])
                self.blobs.add(r['digest'])
            self.metadata.update(pending)

    def _catalog(self):
        from .codec import fingerprint
        for row in self.db.rows("SELECT v.source_ref FROM entities e JOIN entity_versions v USING(entity_key) "
                                "WHERE e.kind='FACT_PROJECTION' AND e.object_id LIKE 'trading/accounts/%%'"):
            ref = row['source_ref']
            self.committed_accounts.add(ref if HASH.fullmatch(ref) else fingerprint(ref.encode()))
        facts = (self.db.settings.get('auxiliary_namespaces') or {}).get('facts')
        if facts:
            for name in ('current', 'policy-current'):
                link = Path(facts) / name
                if link.is_symlink() and link.resolve().parent == Path(facts).resolve():
                    self.current_facts.add(link.resolve().name)
        for r in self.db.iter_rows('SELECT document_key,namespace,kind,path,digest,expires_ms FROM documents'):
            namespace, path = r['namespace'], r['path']
            if namespace in ('native_inputs', 'native_proofs','facts'):
                self.catalog_paths.add((namespace, path))
            # External configuration, real account inputs and unrelated namespaces
            # remain under their own authority. A CAS citation alone does not keep
            # every old copy of the same bytes on every former run path.
            if (namespace in ('strategy', 'native_inputs', 'native_proofs') and r['kind'] == 'FILE'
                    and r['expires_ms'] is not None and r['expires_ms'] <= self.at
                    and not self.runs and Path(path).name not in self.paths):
                # A current source citation still retains the immutable CAS
                # bytes. It does not retain every expired draft or run path.
                continue
            if r['kind'] == 'FILE' and path.endswith(('failure-receipt.json', '-failure.json', '-error.json')) and (
                    r['expires_ms'] is None or r['expires_ms'] > self.at):
                self.unsettled.add(r['document_key'])
            elif namespace == 'strategy':
                if r['kind'] == 'SQLITE' and path in OLD_DATABASES and self.direct:
                    continue
                if r['kind'] != 'SQLITE' and r['digest'] not in self.refs and Path(path).name not in self.paths:
                    continue
            elif namespace == 'facts':
                generation = Path(path).parts[0]
                if (HASH.fullmatch(generation) and self.current_facts and generation not in self.current_facts
                        and not self.runs and r['digest'] not in self.refs):
                    continue
            elif namespace in ('native_inputs', 'native_proofs'):
                if not self.runs and r['digest'] not in self.refs and Path(path).name not in self.paths:
                    continue
            elif r['expires_ms'] is not None and r['expires_ms'] <= self.at and namespace not in ('reader','facts'):
                if r['digest'] not in self.refs:
                    continue
            self.documents.add(r['document_key'])
            if r['digest']:
                self.blobs.add(r['digest'])

    def _remaining(self):
        db = self.db
        for table, column in [('legacy_databases','schema_digest'), ('legacy_rows','digest'),
                              ('legacy_row_blobs','digest')]:
            self.blobs.update(r['digest'] for r in db.iter_rows(
                'SELECT database_key,'+column+' AS digest FROM '+table) if r['database_key'] not in self.replaced)
        if self.direct:
            return
        for table, column in (('mo_evidence','payload'), ('mo_retrieval','provenance'),
                              ('mo_review','payload'), ('mo_review','context_snapshot'),
                              ('mo_completion_attempt','accepted_market_assessment')):
            self.blobs.update(r['d'] for r in db.iter_rows('SELECT SUBSTRING('+column+',7) d FROM '+table+
                                                          " WHERE "+column+" LIKE '@blob:%%'"))


    def rows(self, table):
        """Projection used by backup. Every relation is selected by actual owner."""
        db = self.db
        lookup = {
            'entities': ('entity_key', self.heads),
            'blobs': ('digest', self.blobs),
            'observations': ('observation_key', self.observations),
            'series_originals': ('source_digest', self.originals),
            'series_retrievals': ('retrieval_key', self.retrievals),
            'account_parts': ('manifest', self.manifests),
            'documents': ('document_key', self.documents),
            'node_metadata': ('name', self.metadata),
            'metadata_blobs': ('name', self.metadata),
            'collector_blobs': ('digest', self.attachments),
        }
        if table in OLD_STORE:
            if table.startswith('mo_') and self.direct:
                return
            for row in db.iter_rows('SELECT * FROM ' + table):
                if row.get('database_key') not in self.replaced:
                    yield row
        elif table in lookup:
            column, ids = lookup[table]
            if table in ('node_metadata', 'metadata_blobs'):
                # Restore never inherits permission or progress from the source node.
                ids = ids - {'maintenance.attempt', 'maintenance.daily', 'maintenance'}
            yield from selected(db, 'SELECT * FROM ' + table + ' WHERE ' + column + ' IN ', ids)
        elif table in ('entity_versions', 'revision_index', 'revision_links', 'dependencies'):
            columns = 'source_key,source_version' if table == 'dependencies' else 'entity_key,version'
            for page in pages(self.versions):
                for row in db.iter_rows('SELECT * FROM ' + table + ' WHERE (' + columns + ') IN ('
                        + ','.join(['(%s,%s)'] * len(page)) + ')', tuple(v for pair in page for v in pair)):
                    yield row
        elif table == 'review_requirements':
            for r in db.iter_rows('SELECT * FROM review_requirements WHERE resolved_ms IS NULL'):
                if (r['entity_key'], r['cause_key'], r['cause_version']) in self.review_causes:
                    yield r
        elif table == 'operations':
            yield from db.iter_rows("SELECT * FROM operations WHERE status<>'COMMITTED'")
        elif table == 'operation_fences':
            yield from db.iter_rows("SELECT identity_digest FROM operation_fences UNION ALL "
                                    "SELECT SHA2(operation_id,256) FROM operations WHERE status='COMMITTED'")
        elif table in self.retired_reader:
            from .reader_retention import DETAILS
            for r in db.iter_rows('SELECT * FROM ' + table):
                if tuple(r[k] for k in DETAILS[table]) not in self.retired_reader[table]:
                    yield r
        elif table == 'collector_attachments':
            for r in db.iter_rows('SELECT * FROM collector_attachments'):
                if (r['chat_id'], r['message_id'], r['revision']) not in self.receipts:
                    yield r
        elif table == 'projection_sources':
            for r in db.iter_rows('SELECT * FROM projection_sources'):
                if r['document_key'] in self.documents or r['digest'] in self.attachments:
                    yield r
        elif table not in ('pending_unlinks', 'document_recycling', 'content_epoch', 'expiry_progress'):
            from .backup import identifier
            yield from db.iter_rows('SELECT * FROM ' + identifier(table))
