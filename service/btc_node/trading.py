"""Normal trading workflow. The node commits results, the host runs the model and transport."""
from __future__ import annotations

import json
import re
from calendar import monthrange
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from . import deep_gate, fact_views, trading_decisions, trading_policy, trading_portfolio, trading_public_report, trading_report, trading_theses
from . import binance_ledger, trading_accounts, trading_forecasts, trading_fund_flows, trading_macro
from .codec import Conflict, encode, fingerprint, identity, millis, stamp, utc
from .entities import Entities

MARKET = 'allocation'
SERVICE_SOURCES = ('api.py', 'contracts.py', 'execution.py', 'mcp.py', 'business_versions.py', 'entities.py', 'account_storage.py', 'tasks.py',
                   'database.py', 'codec.py', 'schema.py', 'retention.py', 'collection.py', 'expiry_files.py', 'lifecycle.py', 'backup.py', 'catalog.py',
                   'reader_retention.py', 'reader_store.py', 'reader_prices.py', 'series.py', '__main__.py',
                   'failures.py', 'acceptance.py', 'fact_views.py', 'trading.py', 'trading_accounts.py', 'binance_ledger.py',
                   'binance_portfolio.py', 'binance_spot.py', 'binance_costs.py', 'binance_prices.py', 'listed_minutes.py', 'network_activity.py', 'trading_decisions.py',
                   'trading_delivery.py', 'trading_policy.py', 'trading_entry.py', 'trading_topup.py', 'trading_proportional.py', 'trading_recovery.py', 'trading_comparison.py', 'trading_portfolio.py', 'trading_theses.py',
                   'trading_hedge.py', 'trading_horizon.py', 'trading_outcomes.py', 'trading_report.py', 'trading_report_inputs.py',
                   'trading_public_report.py', 'trading_risk_seed.py', 'economic_inputs.py', 'hkex_statements.py',
                   'trading_valuation.py', 'trading_access.py', 'trading_quality.py', 'trading_publication.py', 'trading_brief.py', 'trading_work.py',
                   'market_events.py', 'trading_forecasts.py', 'trading_fund_flows.py', 'trading_macro.py')
READS = {'trading.web_sync_status', 'trading.public', 'trading.personal', 'trading.personal_ready', 'trading.feedback', 'trading.source',
         'trading.research_result', 'trading.preview_report'}
WRITES = {'trading.open', 'trading.evidence', 'trading.book_quote', 'trading.market', 'trading.portfolio_decision',
          'trading.forecast', 'trading.forecast_quote', 'trading.forecast_settle',
          'trading.review', 'trading.thesis_recap', 'trading.review_public_baseline', 'trading.research', 'trading.report', 'trading.begin_delivery',
          'trading.record_delivery', 'trading.receiver', 'trading.assess_feedback',
          'trading.bind_policy', 'trading.import_accounts', 'trading.hedge_advice',
          'trading.import_web_accounts', 'trading.import_portfolio_accounts', 'trading.import_local_futures'}


def plain(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(field + ' is required')
    return value


def _registered_run(db, run_ref):
    key = fingerprint(plain(run_ref, 'original run identity').encode())
    root = Path(db.settings['release_root']).resolve()
    return json.loads((root.parent / 'runs' / (key + '.json')).read_bytes())


def run_record(db, run_ref):
    record = _registered_run(db, run_ref)
    root = Path(db.settings['release_root']).resolve()
    commit = record.get('commit', '')
    if (record.get('run_id') != run_ref or record.get('status') != 'ACTIVE' or len(commit) != 40
            or any(c not in '0123456789abcdef' for c in commit)):
        raise Conflict('run is not active on the original installed release')
    release = root / commit
    selected = (root.parent / 'current').resolve()
    info = json.loads((release / 'RELEASE.json').read_bytes())
    if (info['commit'] != commit or info.get('data_schema') != 'BTC_NODE_DIRECT' or selected != release):
        raise Conflict('installed release does not match the run')
    run = {'ref': run_ref, 'known_at': stamp(), 'method_version': commit}
    return run, release


def destination(db):
    from . import trading_delivery

    source = db.settings.get('host_node_config')
    try:
        config = json.loads(Path(source).read_bytes()) if isinstance(source, str) and source else None
        if not isinstance(config, dict) or config.get('schema') != 'BTC_NODE_CONFIG_V1':
            raise ValueError('host node configuration is unavailable')
        return trading_delivery.validate_destination(config.get('report_destination'))
    except (OSError, ValueError) as error:
        raise Conflict('the authorized reporting destination is unavailable from the host node configuration') from error


def material_key(run_ref):
    return 'trading.material.' + identity(run_ref)


def material(db, run):
    value = db.metadata(material_key(run['ref']))
    if not value or value['release'] != run['method_version']:
        raise Conflict('prepare the same run with its original public evidence first')
    return value


def reference(record):
    return {key: record[key] for key in ('kind', 'object_id', 'version', 'digest')}


def open_run(db, run, release, *, market, bstocks=None, fund_histories=None, holding_histories=None,
             refresh_of=None):
    from .trading_brief import refresh_required, HOUR
    identity_key = material_key(run['ref'])
    existing = db.metadata(identity_key)
    if existing and refresh_of is None:
        raise Conflict('use the public read operation to resume an already prepared run')
    if refresh_of is not None:
        if (not existing or existing.get('release') != run['method_version']
                or refresh_of != {'type': 'BLOB', 'digest': existing['market']}):
            raise Conflict('the original public material has changed. Read the same run with view=work')
        if (existing.get('account_snapshot') or existing.get('market_review')
                or not refresh_required(existing, millis(run['known_at']))):
            raise Conflict('replace only a superseded public input before independent market adoption')
        if (millis(market['cutoff']) != millis(run['known_at']) // HOUR * HOUR
                or millis(market['cutoff']) <= millis(existing['public_cutoff'])):
            raise Conflict('collect the latest closed hour from the original public sources')
        for field, supplied in (('fund_histories', fund_histories), ('holding_inputs', holding_histories),
                                ('bstocks', bstocks)):
            if field in existing and supplied is None:
                raise Conflict('a fresh collection must check the original source universe')
    from .execution import load_methods
    load_methods(release)
    from market_observation import bstock_url, validate_evidence
    validate_evidence(market)
    if millis(market['cutoff']) > millis(run['known_at']):
        raise ValueError('market cutoff is after the actual knowledge time')
    if any(millis(receipt['retrieved_at']) > millis(run['known_at'])
           for receipt in market['retrievals'].values()):
        raise ValueError('market retrieval occurs after the actual knowledge time')
    market_digest = db.put_blob(encode(market))
    if db.metadata('trading.public.' + market_digest) is None:
        db.metadata('trading.public.' + market_digest,
                    {'digest': market_digest, 'observed_at': market['cutoff'], 'known_at': run['known_at'],
                     'provider': 'ANONYMOUS_MARKET_COLLECTION'}, write=True)
    value = {'release': run['method_version'], 'market': market_digest,
             'btc_usd_day_lows': trading_decisions.btc_usd_day_lows(market),
             'public_known_at': run['known_at'], 'public_cutoff': market['cutoff']}
    if existing:
        # Retain independent observations, outstanding notices and verified
        # receipts. The superseded public data is no longer a usable input.
        replaced = {*value, 'auxiliary', 'fund_histories', 'holding_inputs', 'holding_input_gaps',
                    'bstocks', 'issuer_periods', 'thesis_recap_at'}
        value.update({k: v for k, v in existing.items() if k not in replaced})
    from .reader_store import observations
    from v4.collector import capture
    try:
        auxiliary = capture(None, items=observations(db.settings))
    except (OSError, ValueError, Conflict):
        auxiliary = {'status': 'UNAVAILABLE', 'reason': 'reader source unavailable'}
    auxiliary_digest = db.put_blob(encode(auxiliary))
    value['auxiliary'] = auxiliary_digest
    if db.metadata('trading.public.' + auxiliary_digest) is None:
        db.metadata('trading.public.' + auxiliary_digest, {'digest': auxiliary_digest, 'provider': 'AUXILIARY_READER',
                    'observed_at': None, 'known_at': run['known_at']}, write=True)
    db.metadata(identity_key, value, write=True)
    if fund_histories is not None:
        from . import binance_prices
        funds = {}
        for symbol in binance_prices.PUBLIC_FUNDS:
            receipt = fund_histories.get(symbol)
            if not receipt:
                continue
            try:
                facts = binance_prices.fund_observations(symbol, receipt, market['cutoff'])
            except binance_prices.ERRORS:
                continue
            source = register_evidence(db, run, source=symbol + ' market history and distributions',
                    url=binance_prices.fund_url(symbol), observed_at=receipt['retrieved_at'],
                    retrieved_at=receipt['retrieved_at'], content=receipt['content'])
            facts = binance_prices.bind_regular_close(db, symbol, receipt, market['cutoff'], facts, source)
            funds[symbol] = {**facts, 'source': source}
        value['fund_histories'] = funds
        db.metadata(identity_key, value, write=True)
    if bstocks is not None:
        underlyings = bstocks['underlyings']
        if (not isinstance(underlyings, dict) or bstocks['quotes'].keys() - underlyings.keys()
                or any(set(stock) != {'market', 'symbol'} or stock['market'] not in {'HK', 'US'}
                       or not re.fullmatch(r'[A-Z0-9.]{1,12}', stock['symbol']) for stock in underlyings.values())):
            raise ValueError('provide the public ticker and listing market for each bStock')
        quotes = {}
        for asset, row in bstocks['quotes'].items():
            url = bstock_url(asset)
            if row['url'] != url or millis(row['observed_at']) > millis(row['retrieved_at']):
                continue
            evidence = register_evidence(db, run, source='Binance spot ' + asset + '/USDT', url=url,
                    observed_at=row['observed_at'], retrieved_at=row['retrieved_at'], content=encode(row).decode())
            quotes[asset] = {**row, 'evidence': evidence}
        value['bstocks'] = {'underlyings': underlyings, 'currency': 'USDT', 'quotes': quotes,
                            'spot_pairs': {asset: asset + 'USDT' for asset in underlyings},
                            'unavailable': sorted(underlyings.keys() - quotes.keys())}
        db.metadata(identity_key, value, write=True)
    if holding_histories is not None:
        from . import binance_prices
        inputs, closes, gaps = {}, {}, {}
        sources = binance_prices.holding_sources((bstocks or {}).get('underlyings', {}), cutoff=market['cutoff'])
        for key, spec in sources.items():
            receipt = holding_histories.get(key)
            if not receipt:
                gaps[key] = {'reason': 'NO_RECEIPT', 'url': spec['url']}
                continue
            if receipt.get('gap') == 'NATIVE_READ_FAILED' and receipt.get('url') == spec['url']:
                if millis(receipt['checked_at']) > millis(run['known_at']):
                    raise ValueError('valuation source attempt is later than its knowledge time')
                gaps[key] = {'reason': receipt['gap'], 'url': spec['url'], 'checked_at': receipt['checked_at'],
                             'error': receipt.get('error')}
                continue
            try:
                facts = binance_prices.holding_observations(spec, receipt, market['cutoff'], closes=closes)
                if spec['series'] == 'gas_sample':
                    stake = inputs.get('BNB', {}).get('staking') or {}
                    if not stake.get('source') or any(facts[k] != stake.get(k) for k in
                                                     ('block', 'block_hash', 'chain_as_of')):
                        raise ValueError('execution fees must match the observed finalized height')
                    facts['finality'] = stake['source']
            except binance_prices.ERRORS as error:
                gaps[key] = {'reason': 'UNUSABLE_RECEIPT', 'url': spec['url'],
                             'error': type(error).__name__, 'checked_at': receipt.get('retrieved_at')}
                continue
            proof = register_evidence(db, run, source=spec['asset'] + ' ' + spec['series'], url=spec['url'],
                                      observed_at=facts.get('chain_as_of') or facts.get('observed_at') or receipt['retrieved_at'],
                                      retrieved_at=receipt['retrieved_at'], content=receipt['content'])
            if spec['series'] == 'underlying' and spec['currency'] == 'USD':
                facts = binance_prices.bind_regular_close(db, spec['symbol'], receipt, market['cutoff'], facts, proof)
            inputs.setdefault(spec['asset'], {})[spec['series']] = {**facts, 'source': proof}
            if facts.get('missing_times'):
                gaps[key] = {'reason': 'PARTIAL_COVERAGE', 'url': spec['url'], 'source': proof,
                             'missing_times': facts['missing_times'], 'checked_at': receipt['retrieved_at']}
        from . import listed_minutes
        financing = {}
        pairs, pair_gaps = listed_minutes.compare(
            sources, holding_histories, market['cutoff'], run['known_at'],
            lambda **doc: register_evidence(db, run, **doc), financing=financing)
        for asset, fx in financing.items():
            inputs.setdefault(asset, {})['financing_fx'] = fx
        gaps.update(pair_gaps)
        for asset, pair in pairs.items():
            stock = inputs.get(asset, {}).get('underlying', {})
            if stock.get('symbol') == pair['symbol'] and stock.get('currency') == 'HKD':
                inputs[asset]['listed_minute'] = {**pair, 'session_source': stock['source']}
        burn = binance_prices.bnb_burn_share(inputs.get('BNB', {}))
        if burn:
            inputs['BNB']['fee_burn'] = burn
        paired = binance_prices.relative_observations(inputs, holding_histories.get('BNB_fees'), closes=closes)
        if paired:
            inputs['BNB']['relative_history'] = paired
        staking = inputs.get('BNB', {}).get('staking')
        before = {}
        from .economic_inputs import prepare_issuer_history, ISSUERS
        prior = (trading_decisions.current_market(db, MARKET, as_of=run['known_at'])
                 if staking or ISSUERS.keys() & inputs.keys() else None)
        if staking:
            before = (db.metadata(material_key(prior['source_ref'])) or {}) if prior else {}
            last = before.get('holding_inputs', {}).get('BNB', {}).get('staking')
            if (last and last.get('metric') == staking['metric'] and last.get('clock') == staking['clock']
                    and millis(last['chain_as_of']) < millis(staking['chain_as_of'])):
                staking['prior'] = {k: last[k] for k in ('balance_bnb', 'pools', 'chain_as_of', 'block', 'source')}
                staking['balance_change_bnb'] = str(Decimal(staking['balance_bnb']) - Decimal(last['balance_bnb']))
        if inputs.get('BNB'):
            from .network_activity import prepare_supply
            prepare_supply(db, run, inputs['BNB'], before.get('holding_inputs', {}).get('BNB', {}), market['cutoff'])
        value['holding_inputs'] = inputs
        prepare_issuer_history(db, run, value, prior)
        value['holding_input_gaps'] = gaps
        db.metadata(identity_key, value, write=True)
    return {'prepared': True, **value}


def _btc_days(db, snapshot, packet=None):
    return snapshot.get('btc_usd_day_lows') or trading_decisions.btc_usd_day_lows(packet or db.value(snapshot['market']))


def _recent_valuation_tests(current, at):
    """Point to the most recently formed tests, irrespective of when they are next checked."""
    payload = current['payload']
    result, sources = payload['result'], payload.get('condition_sources', {})
    conditions = {row['id']: row for row in result.get('conditions', []) if trading_decisions.live_window(row, at)}
    recent = {}
    for name, value in result.get('valuations', {}).items():
        origins = {cid: sources.get(cid, {}).get('target', {}).get('version', current['version'])
                   for cid in value.get('condition_ids', []) if cid in conditions}
        if origins:
            latest = max(origins.values())
            recent[name] = [conditions[cid] for cid, version in origins.items() if version == latest]
    return recent


def _distinct_valuation_tests(current, proposed, at):
    """A new check time alone does not create a new economic test on a continuing valuation."""
    previous = current['payload']['result']
    prior = {row['id']: row for row in previous.get('conditions', []) if trading_decisions.live_window(row, at)}
    added, related = {}, {}
    valuations = proposed.get('valuations', {})
    if not isinstance(valuations, dict) or not isinstance(proposed.get('conditions'), list):
        raise ValueError('market conditions must be a list and valuations a mapping')
    for name, value in valuations.items():
        before = previous.get('valuations', {}).get(name, {})
        refs = prior.keys() & set(before.get('condition_ids', []))
        if refs:
            if not isinstance(value, dict) or not isinstance(value.get('condition_ids', []), list):
                raise ValueError('the valuation needs a list of applicable condition ids')
            for cid in value.get('condition_ids', []):
                related.setdefault(plain(cid, 'condition id'), []).append(refs)
    for row in proposed['conditions']:
        cid = plain(row.get('id') if isinstance(row, dict) else None, 'condition id')
        if cid not in related:
            continue
        original = prior.get(cid)
        if original and all(row.get(k) == original.get(k) for k in ('criterion', 'observation_end', 'review_at')):
            if millis(row['close_at']) > millis(original['close_at']):
                raise Conflict('a continuing observation cannot extend its original close_at')
            continue
        comparable = set().union(*related[cid])
        end = millis(row['observation_end']) if row.get('observation_end') else None
        for key in sorted(comparable):
            other = prior[key]
            if (row.get('criterion') == other['criterion']
                    and end == (millis(other['observation_end']) if other.get('observation_end') else None)):
                raise Conflict(f'{cid} repeats {key}. Keep the original id and review_at. Record the new observation '
                               'in thesis_reviews and review the original condition when due')
        test = row.get('distinct_test')
        if (not isinstance(test, dict) or test.get('kind') not in ('THRESHOLD', 'DIRECTION', 'PREMISE', 'FORECAST')
                or not isinstance(test.get('against'), str) or test['against'] not in comparable):
            raise Conflict(f'{cid} adds a test on a continuing valuation. Use thesis_reviews for another hourly look. '
                           'For a distinct prediction give distinct_test {against:prior condition id, '
                           'kind:THRESHOLD|DIRECTION|PREMISE|FORECAST,difference}. See review.recent_valuation_tests')
        other = prior[test['against']]
        if test['kind'] == 'FORECAST' and (end is None or
                (other.get('observation_end') and end == millis(other['observation_end']))):
            raise Conflict('a separate forecast window needs its own observation_end, not just another review_at')
        added[cid] = {'against': test['against'], 'kind': test['kind'],
                      'difference': plain(test.get('difference'), 'what new observation changes this judgement')}
    return added


def public_context(db, run):
    from . import binance_prices, trading_decisions as decisions
    from .trading_recovery import holding_value_review
    snapshot = binance_prices.current_histories(material(db, run), run['known_at'])
    market = db.value(snapshot['market'])
    days = _btc_days(db, snapshot, market)
    binding = snapshot.get('market_binding')
    as_of = snapshot.get('thesis_recap_at') or snapshot['public_known_at']
    if binding:
        current = Entities(db).get(binding['kind'], binding['object_id'], version=binding['version'])
        as_of = snapshot.get('market_review', {}).get('assessed_at') or run['known_at']
    else:
        current = decisions.current_market(db, MARKET, as_of=as_of)
    review = None
    if current:
        if current['payload'].get('market_method') != decisions.MARKET_METHOD:
            review = {'status': 'NEEDS_REVIEW', 'method_reassessment': True, 'conditions': []}
        else:
            review = decisions.decision_state(db, current, at=run['known_at'])
    flow_tables = {}
    if review:
        due = _open_market_checks(review)
        review['market_review_progress'] = _review_progress(due)
        if due:
            review['unchecked_market_conditions'] = due
            if not binding:
                updates, missing, shared = _updated_review_sources(db, current, review, reader=(run, snapshot), flow_tables=flow_tables)
                if shared:
                    review['shared_observations'] = shared
                if updates:
                    review['updated_sources'] = updates
                if missing:
                    review['unreadable_source_digests'] = sorted(missing)
    if review and not current['payload']['result'].get('findings'):
        review['investment_findings_to_adopt'] = True
    elif review and not binding:
        session = decisions.us_session_review(current['payload']['result'], snapshot.get('fund_histories', {}))
        if session:
            review['us_session_to_reassess'] = session
        stale = decisions.btc_low_review(current['payload']['result'], days)
        if stale:
            review['btc_usd_lows_to_reassess'] = stale
        pair = decisions.btc_cost_review(current['payload']['result'], snapshot.get('holding_inputs', {}))
        if pair:
            review['btc_realized_cost_to_reassess'] = pair
        affected = decisions.monitoring_details(current['payload']['result'])
        if affected:
            review['investment_findings_to_reassess'] = affected
        if decisions.needs_risk_selection(current['payload']['result']['findings']['risks']):
            review['risk_selection_to_adopt'] = 'Select the decisive conditions for the reader with findings.risks[].report=true.'
    if review and trading_theses.bindings(current) and not current['payload']['result'].get('scenario_sources'):
        review['economic_scenarios_to_bind'] = True
    targets = []
    research = research_records(db, 'PUBLIC', at=as_of if binding else run['known_at'])
    if current:
        valuations = decisions.analysis_view(current, run['known_at'])['payload']['result'].get('valuations', {})
        if not binding:
            recent = _recent_valuation_tests(current, run['known_at'])
            if recent:
                review['recent_valuation_tests'] = recent
            received = valuation_research(research, current, run['known_at'], db=db)
            completed, compared = _research_to_compare(db, current, run['known_at'], received, review)
            if compared:
                review['valuation_research_already_compared'] = compared
            if completed:
                review['valuation_research_to_compare'] = completed
            try:
                decisions.check_fund_periods(current['payload']['result'])
            except Conflict as issue:
                review['fund_period_to_reassess'] = str(issue)
        if not current['payload']['result'].get('cross_market'):
            review['cross_market_to_assess'] = True
        if valuations and not any(v.get('holding_case') for v in valuations.values()):
            review['holding_cases_to_assess'] = list(valuations)
        pending_scope = decisions.unscoped_theses(current['payload']['result'])
        if not binding and pending_scope:
            review['valuation_theses_to_check'] = {
                'valuations': sorted(valuations), 'theses': pending_scope,
                'question': 'Link each applicable thesis to the affected valuations via thesis_keys. '
                            'Explain only genuinely unrelated theses in result.unlinked_theses[key].'}
        nav_review = [name for name, value in valuations.items() if decisions.needs_nav_review(name, value)]
        missing = [name for name, value in valuations.items()
                   if 'reference' not in value or not value.get('price_implication') or name in nav_review]
        covered = {asset for name, value in valuations.items() for asset in value.get('assets', [name])}
        required = set((snapshot.get('bstocks') or {}).get('underlyings', ()))
        # Research only the public instrument here. Account usage is assessed
        # later even if no substantiated public terminal value can be obtained.
        required.update(a for a in ('TRX', 'BFUSD') if snapshot.get('holding_inputs', {}).get(a))
        missing.extend(sorted(required - covered - set(missing)))
        if missing:
            review['valuations_to_compare'] = missing
        review.update(holding_value_review(valuations, as_of if binding else run['known_at']))
        if not binding:
            questions = valuation_questions(valuations, review, research, snapshot.get('holding_inputs', {}))
            if questions:
                review['valuation_questions'] = questions
        if nav_review:
            review['fund_price_review'] = {
                'valuations': nav_review, 'reason': 'Check the fund NAV fixing against the market quote. Different times '
                'measure different observations. Correct any inferred entry cost in assessment and price_implication. '
                'Set nav_comparison to {market_at,nav_at}, or null when no comparable marks are used.'}
        targets.extend({'subject': current['payload']['subject'], **condition}
                       for condition in review['conditions'] if _pending_check(condition))
    # Resolve existing editions inside the original public binding before any
    # search. Financial calendars and an issuer book have separate cutoffs.
    # A revision can still identify a review after its usable market window.
    # Its registered originals cannot seed another round once it expires.
    originals = (_source_index(db, current, snapshot, reader=(run, snapshot), flow_tables=flow_tables)
                 if not binding and current and Entities(db).available(current) else {})
    missing = set()
    rates = []
    supplements = _run_originals(db, run['ref'], millis(run['known_at']), missing, reader=(run, snapshot),
                                 rates=rates)
    if supplements or missing:
        originals['run_originals'] = {'sources': supplements, 'unreadable_source_digests': sorted(missing)}
        if rates:
            originals['run_originals']['real_yields'] = sorted(rates, key=lambda r: millis(r['inputs']['known_at']))
    from . import trading_valuation, economic_inputs
    frozen = None
    if not binding:
        originals['live_books'] = _live_books(db, run, snapshot)
    elif current:
        frozen = {item['assets'][0]: item['value_drivers']
                  for item in current['payload']['result'].get('valuations', {}).values()
                  if item.get('value_drivers') and len(item.get('assets') or []) == 1}
    drivers = trading_valuation.requests(snapshot, books=originals.get('live_books', ()), frozen=frozen)
    observations, tests = economic_inputs.observations(db, run, snapshot, current,
                                                       requests=drivers if not binding else None)
    if not binding:
        economic_inputs.conditional_gets(db, run, current, drivers)
    for name, observed in observations.items():
        if name in tests:
            drivers[name]['operating_test'] = tests[name]
        if drivers[name].get('entry') and (test := trading_valuation.funding_hurdle(
                name, {'facts': observed, 'operating_test': tests.get(name)},
                Decimal(drivers[name]['price']), drivers[name]['unit'], at=run['known_at'])):
            drivers[name]['funding_hurdle'] = test
        drivers[name]['observed'] = observed
        drivers[name]['missing'] = sorted(set(drivers[name]['drivers']) - observed.keys())
        prior = economic_inputs.prior_drivers(current, name)
        drivers[name]['progress'] = economic_inputs.progress(
            name, prior, drivers[name]['missing'], tests.get(name), drivers[name].get('supply_tests'), snapshot=snapshot)
    from .trading_work import live_premises
    prior_risk = decisions.unpriced_states(current) if not binding else {}
    current, renew = live_premises(db, run, snapshot, decisions.analysis_view(current, run['known_at']))
    if review and current and not binding:
        # Only a rate still available on this edition can answer the question.
        # An earlier decision may name a baseline whose source was just withdrawn.
        prior = current['payload']['result']
        indexed = originals.get('source_index', {}).get('market') == decisions.binding(current)
        rate = prior.get('rate_expectation') if indexed else None
        if rate:
            review['rate_evidence_clocks'] = trading_macro.rate_clocks(db, rate)
        review.update(trading_macro.rate_review(prior.get('valuations', {}), rate))
    if renew:
        review = {**(review or {}), 'replace_inputs': renew, 'status': 'NEEDS_REVIEW'}
    from .trading_brief import derivative_observations
    auxiliary = db.value(snapshot['auxiliary'])
    return {'as_of': snapshot['public_known_at'], 'market_cutoff': snapshot['public_cutoff'], **originals,
            'derivative_observations': derivative_observations(market, auxiliary, snapshot['public_known_at']),
            'driver_requests': drivers, 'prior_unpriced_states': prior_risk,
            'btc_usd_day_lows': days,
            'market_evidence': {'type': 'BLOB', 'digest': snapshot['market']},
            'fund_histories': snapshot.get('fund_histories', {}), 'bstocks': snapshot.get('bstocks'),
            'regular_closes': binance_prices.regular_closes(snapshot, run['known_at']),
            'holding_inputs': snapshot.get('holding_inputs', {}),
            'holding_input_gaps': snapshot.get('holding_input_gaps', {}),
            'closed_hour': _closed_hour(market),
            'windows': market['windows'], 'gaps': market['gaps'], 'retrievals': market['retrievals'],
            'limitations': market['limitations'], 'current_market': current,
            'auxiliary': auxiliary, 'auxiliary_evidence': {'type': 'BLOB', 'digest': snapshot['auxiliary']},
            'review': review, 'review_targets': targets, 'theses': trading_theses.context(db, current, as_of),
            'research': research, 'pending_forecasts': trading_forecasts.pending(db, as_of if binding else run['known_at']),
            'event_forecasts': snapshot.get('event_forecasts', {})}


def register_evidence(db, run, *, source, url, observed_at, retrieved_at, content, _issuer_http=None):
    """Preserve bytes obtained via the actual authorized public retrieval, with its clock."""
    from . import hkex_statements, network_activity
    snapshot = material(db, run)
    parsed = urlsplit(plain(url, 'public source URL'))
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.fragment or any(key.lower() in {'key', 'api_key', 'apikey', 'token', 'signature'}
                                      for key, _ in parse_qsl(parsed.query))):
        raise ValueError('evidence URL must be a public HTTPS source without credentials')
    if not millis(observed_at) <= millis(retrieved_at) <= millis(run['known_at']):
        raise ValueError('evidence timing must preserve observation, retrieval and recording order')
    source = plain(source, 'source name')
    asset = None
    prefix = next((s for s in (hkex_statements.SOURCE, hkex_statements.CAPITAL_SOURCE) if source.startswith(s)), None)
    revalidated = None
    if _issuer_http is not None:
        if (not prefix or not isinstance(_issuer_http, dict) or _issuer_http.get('status') not in (200, 304)
                or not hkex_statements.modification_date(_issuer_http.get('last_modified'), retrieved_at)):
            raise ValueError('invalid disclosure validator')
        if _issuer_http['status'] == 304 or 'digest' in _issuer_http:
            revalidated = _issuer_http
        elif set(_issuer_http) != {'status', 'last_modified'}:
            raise ValueError('HTTP 200 requires the complete disclosure')
    if prefix:
        from .economic_inputs import statement_receipt
        asset = source.removeprefix(prefix)
        content = statement_receipt(db, run, snapshot, asset, url, content, observed_at, retrieved_at,
                                    capital=prefix == hkex_statements.CAPITAL_SOURCE, revalidated=revalidated)
        doc = json.loads(content)
        slot = asset + '/cash' if doc.get('basis') == 'INTERIM_CASH_STATEMENT' else asset
        if doc.get('basis') == 'HKEX_CAPITAL_DISCLOSURE':
            slot = asset + '/' + doc['edition']
        if revalidated:
            # Keep the exact evidence and both original clocks. A conditional
            # 304 or a byte-identical 200 is not a new reporting period.
            ref = {'type': 'BLOB', 'digest': revalidated['digest']}
            checks = dict(snapshot.get('issuer_checks', {}))
            checks[slot] = {**_issuer_http, 'run': identity(run['ref']), 'checked_at': stamp(retrieved_at)}
            if _issuer_http['status'] == 200:
                checks[slot]['pdf_sha256'] = doc['pdf_sha256']
            linked = {**snapshot.get('issuer_statements', {}), slot: ref}
            db.metadata(material_key(run['ref']), {**snapshot, 'issuer_statements': linked,
                                                   'issuer_checks': checks}, write=True)
            return ref
    if len(plain(content, 'observed source content').encode()) > 2_000_000:
        raise ValueError('split source evidence exceeding 2 MB')
    evidence = {'source': source, 'url': url, 'observed_at': stamp(observed_at),
                'known_at': stamp(retrieved_at), 'content': content}
    trading_fund_flows.validate_original(evidence)
    distribution = None
    if source == network_activity.REWARDS:
        bnb = snapshot.get('holding_inputs', {}).get('BNB', {})
        if (not bnb.get('pool_window') or snapshot.get('market_review') or snapshot.get('account_snapshot')):
            raise Conflict('no unfilled public BSC distribution request for this snapshot')
        distribution = network_activity.pool_change(db, bnb['pool_window'], evidence, None, run['known_at'])
    digest = db.put_blob(encode(evidence))
    trading_forecasts.note_exposure(db, url, content, evidence['known_at'])
    metadata = {'digest': digest, 'observed_at': evidence['observed_at'],
                'known_at': evidence['known_at'], 'provider': 'PUBLIC_SOURCE_RETRIEVAL',
                'run': identity(run['ref'])}
    if _issuer_http:
        metadata['issuer_http'] = {**_issuer_http, 'slot': slot, 'reader': hkex_statements.reader_revision()}
    if content.startswith('base64:') and (parsed.hostname in ('fred.stlouisfed.org', 'www.federalreserve.gov')
                                         or url in trading_macro.RATE_ORIGINALS.values()):
        metadata['clock'] = 'RETRIEVAL_ONLY'
    db.metadata('trading.public.' + digest, metadata, write=True)
    if distribution:
        distribution['source'] = {'type': 'BLOB', 'digest': digest}
        bnb.setdefault('supply_tests', {})['pools'] = distribution
        bnb.pop('pool_window')
        db.metadata(material_key(run['ref']), snapshot, write=True)
    if asset:
        # The operation authenticates the received bytes. Only the checked
        # lines and their page/period references remain in the working set.
        linked = {**snapshot.get('issuer_statements', {}), slot: {'type': 'BLOB', 'digest': digest}}
        db.metadata(material_key(run['ref']), {**snapshot, 'issuer_statements': linked}, write=True)
    return {'type': 'BLOB', 'digest': digest}


def _current_citations(db, digests):
    """One bounded lookup for both source listings and exact reads."""
    if not digests:
        return set()
    rows = db.rows("SELECT DISTINCT d.target_key FROM dependencies d JOIN entities e ON d.source_key=e.entity_key "
                   "AND d.source_version=e.current_version WHERE d.target_key IN (" +
                   ','.join(['%s'] * len(digests)) + ") AND d.target_type='BLOB' "
                   "AND e.scope='PUBLIC' AND e.active=1 AND (e.valid_until_ms IS NULL OR e.valid_until_ms>%s) "
                   "AND (e.kind<>'RESEARCH' OR e.valid_until_ms IS NOT NULL)", (*digests, millis()))
    return {r['target_key'] for r in rows}


def source_available(db, run, digest, meta, *, snapshot=None, citations=None):
    if meta.get('digest') != digest or not meta.get('known_at') or millis(meta['known_at']) > millis(run['known_at']):
        return False
    if meta.get('valid_until') and millis(meta['valid_until']) <= millis():
        return False
    if snapshot is None:
        snapshot = material(db, run)
    if digest in (snapshot.get('market'), snapshot.get('auxiliary')):
        return True
    if meta.get('run') == identity(run['ref']):
        return True
    if meta.get('provider') == 'PUBLIC_SOURCE_RETRIEVAL' and not meta.get('direct_book_receipt'):
        from .binance_prices import current_histories
        from .retention import digests
        if http := meta.get('issuer_http'):
            slot = http['slot']
            check = snapshot.get('issuer_checks', {}).get(slot)
            if (check and http.get('status') == 200 and check.get('digest') == digest
                    and check.get('run') == identity(run['ref']) and check.get('last_modified') == http['last_modified']
                    and millis(meta['known_at']) <= millis(check['checked_at']) <= millis(run['known_at'])
                    and snapshot.get('issuer_statements', {}).get(slot) == {'type': 'BLOB', 'digest': digest}):
                if check.get('status') == 304:
                    return True
                if (check.get('status') == 200 and check.get('pdf_sha256')
                        and check['pdf_sha256'] == json.loads(db.value(digest)['content']).get('pdf_sha256')):
                    return True
        visible = current_histories(snapshot, run['known_at'])
        if any(digest in digests(visible.get(field)) for field in
               ('holding_inputs', 'fund_histories', 'btc_usd_day_lows', 'bstocks')):
            return True
    # Dated research can outlive its collecting run only while actually
    # cited by a current assessment. Quotes never inherit this privilege.
    if meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('direct_book_receipt'):
        return False
    return digest in (citations if citations is not None else _current_citations(db, [digest]))


def public_evidence(db, refs, *, required=True, run=None):
    if not isinstance(refs, list) or (required and not refs):
        raise ValueError('cite the actual public sources or observation records')
    trading_decisions._evidence(refs, required=required)
    snapshot = material(db, run) if run and refs else None
    known = millis(run['known_at']) if run else millis()
    verified = set()
    for i, ref in enumerate(refs):
        if ref['type'] == 'BLOB':
            digest = ref['digest'].removeprefix('sha256:')
            if digest in verified:
                continue
            meta = db.metadata('trading.public.' + digest)
            if (not meta or (run and not source_available(db, run, digest, meta, snapshot=snapshot))
                    or (not run and meta.get('valid_until') and millis(meta['valid_until']) <= millis())):
                raise ValueError(f'evidence[{i}] is unavailable for this run. Check the original public '
                                 'source, observation time and active version')
            verified.add(digest)
        elif ref['type'] == 'ENTITY':
            owner = Entities(db).get(ref['kind'], ref['object_id'], version=ref.get('version'))
            if (not owner or owner['scope'] != 'PUBLIC' or owner['digest'] != ref['digest']
                    or owner['known_ms'] > known):
                raise ValueError('use the exact public entity known at assessment')
            if ((run or owner['kind'] == 'RESEARCH') and not Entities(db).available(owner)):
                raise Conflict('an expired or replaced response cannot enter a new assessment')
        elif ref['type'] == 'OBSERVATION':
            from .retention import since
            start = since(ref['series'], millis())
            if start is None:
                raise ValueError('unregistered observation use')
            # Feedback records the outcome directly, without creating an entity
            # dependency. Enforce the same clocks and revision here as well.
            row = db.one('SELECT observation_key,observed_ms,digest FROM observations '
                         'WHERE product=%s AND series=%s AND item_key=%s AND known_ms<=%s '
                         'ORDER BY known_ms DESC,sequence DESC LIMIT 1',
                         (ref['product'], ref['series'], ref['item_key'], known))
            if (not row or row['observation_key'] != ref['observation_key']
                    or not start <= row['observed_ms'] <= known
                    or ref.get('digest', row['digest']) != row['digest']):
                raise Conflict('use the current unexpired observation known at assessment')
    return refs


def _review_before_market(db, run, current, rows):
    # The enclosing trading.market write owns one transaction, including the condition histories.
    if not current or not isinstance(rows, list) or not rows:
        raise ValueError('compare condition_reviews against an existing public market decision')
    required = {'target', 'condition_id', 'outcome', 'explanation', 'evidence'}
    seen = set()
    accepted = []
    latest = reference(current)
    for row in rows:
        if (not isinstance(row, dict) or not required <= row.keys()
                or row.keys() - required - {'impact', 'next_review_at', 'judgement_change'}):
            raise ValueError('supply original public condition reviews without personal actions')
        # The current market can be large. Only reuse its already loaded, exact immutable binding.
        target = (current if row['target'] == latest and type(row['target']['version']) is int else
                  trading_decisions._bound_record(Entities(db), row['target']))
        if (target['kind'] != 'DECISION' or target['scope'] != 'PUBLIC'
                or target['object_id'] != current['object_id'] or target['version'] > current['version']):
            raise Conflict('review this market’s earlier public decisions before adopting its replacement')
        evidence = public_evidence(db, row['evidence'], run=run, required=row['outcome'] != 'UNKNOWN')
        checked = trading_decisions._review_bound(db, target, current, run=run, **{**row, 'evidence': evidence})
        if checked['object_id'] in seen:
            raise ValueError('assess each original condition once per adoption')
        seen.add(checked['object_id'])
        accepted.append(reference(checked))
    return accepted


def _assessment_binding(snapshot):
    bound = snapshot.get('market_binding')
    review = snapshot.get('market_review') or {}
    if bound and (review.get('public_market') != bound or not review.get('assessed_at')):
        raise Conflict('the independent market assessment is incomplete. Preserve original receipts and defer '
                       'new personal work to the next independent run')
    return bound


def spot_claim_check(db, snapshot, refs, proposed, known_at, *, run=None, additions=None, thesis_reviews=None):
    from . import trading_decisions as decisions
    claims = list(decisions.spot_claims(proposed, snapshot.get('public_cutoff'), thesis_reviews=thesis_reviews))
    if not claims:
        return [], {}
    # The post-run inspection can execute in a fresh service process.
    from .execution import load_methods
    load_methods(_collector_release(db))
    from btc_windows import admitted_spot_net
    cutoff = millis(snapshot['public_cutoff'])
    digests = {r['digest'].removeprefix('sha256:') for r in refs if r.get('type') == 'BLOB'}
    hourly = ()
    if snapshot['market'] in digests:
        hourly = _hour_rows(db.value(snapshot['market']), 'USDT', cutoff - 3_600_000, cutoff)
    # A public observation can have been obtained before the worksheet
    # changed. Only admit settled originals of this very run at freeze.
    # Post-run inspection must rely solely on what was actually adopted.
    candidates = set()
    if run and additions is not None:
        candidates = {r['digest'] for r in _run_originals(db, run['ref'], millis(known_at), set(),
                                                          reader=(run, snapshot))
                      if r['source'] in ('BTC USDT closed public window', 'BTC USDC closed public window')
                      and cutoff - 3_600_000 < millis(r['observed_at']) <= millis(known_at)} - digests
    sources = list(_registered_sources(db, digests | candidates, millis(known_at), set(),
                                       after=cutoff - 3_600_000))
    used = set()
    pairs = admitted_spot_net(cutoff // 1000, hourly, sources, used=used)
    # An intrahour observation supplements the anchored hour. Reuse the
    # originals once per named end without shifting any other comparison.
    later = {}
    for _, window, _ in claims:
        length, _, end = (window or '').partition('@')
        if not end:
            continue
        stop = millis(end)
        if not cutoff < stop <= millis(known_at) or stop % 300000:
            continue
        if stop not in later:
            later[stop] = admitted_spot_net(stop // 1000, (), sources, used=used)
        if length in later[stop]:
            pairs[window] = later[stop][length]
    if candidates and used.intersection(candidates):
        extra = [{'type': 'BLOB', 'digest': d} for d in sorted(used.intersection(candidates))]
        additions.extend(public_evidence(db, extra, run=run))
    problems = decisions.spot_mismatches(claims, pairs)
    # A directional claim without a complete matched window must also
    # be visible to the post-run audit. Never infer zero or a direction.
    for field, span, _ in claims:
        if span in ('UNANCHORED', 'AMBIGUOUS'):
            gap = field + (' 后续短窗缺明确起止。按原件写 HH:MM–HH:MM JST 或 UTC，勿借用整点前的净额'
                           if span == 'UNANCHORED' else
                           ' 末段或短窗未指明时长。按 spot_intervals 写确切起止和时区，不能推作整小时或任选一档')
            if gap not in problems:
                problems.append(gap)
            continue
        if (span or '60m') not in pairs:
            gap = field + ' 缺同截止两计价 ' + (span or '60m') + ' 完整原件'
            if gap not in problems:
                problems.append(gap)
    return problems, pairs


def check_spot_claims(db, snapshot, refs, proposed, known_at, *, run=None, thesis_reviews=None):
    additions = []
    bad, pairs = spot_claim_check(db, snapshot, refs, proposed, known_at, run=run, additions=additions,
                                  thesis_reviews=thesis_reviews)
    if bad:
        rows = '，'.join(span + ' USDT ' + p['USDT'] + ' / USDC ' + p['USDC'] for span, p in pairs.items())
        raise Conflict('、'.join(bad) + ' 的现货主动净额未通过窗口核验。截止 ' + snapshot['public_cutoff']
                       + ('，' + rows if rows else '') + '。先核同期原件。分开整点前和整点后，后续短窗写明确起止及时区。'
                       '缺一侧只陈述已核一侧。仍待核的影响在本句给明确观察事件。仅改受影响的判断并重新核权衡。')
    return [*refs, *additions]


def market_ready(db, run, *, evidence, market=None, expected_version=None, result=None, reason=None, notification=None,
                 public_copy=None, thesis_reviews=None, forecast_comparisons=None, condition_reviews=None):
    from . import trading_decisions as decisions
    snapshot = material(db, run)
    original_binding = _assessment_binding(snapshot)
    from .trading_brief import refresh_required
    if refresh_required(snapshot, millis(run['known_at'])):
        raise Conflict('new closed hour. Read trading.public with view=work, then reassess changes on this run')
    independent = not original_binding
    if original_binding and market != original_binding:
        raise Conflict('本轮已冻结公开判断，不能改写。发现误述时在本轮反馈说明原句、正确观察窗和影响，核更正责任，'
                       '下一独立轮重评。到期条件或度量用 trading.review，核原送达用 trading.record_delivery。')
    refs = public_evidence(db, evidence, run=run)
    if not deep_gate.check_scope(db, scope='btc/market')['allowed']:
        raise Conflict('known market defect limits new market conclusions')
    current = decisions.current_market(db, MARKET)
    original = trading_theses.bindings(current)
    if isinstance(result, dict):
        trading_macro.check_rate_quote(db, result.get('rate_expectation'))
    if isinstance(result, dict) and result.get('valuations'):
        from .economic_inputs import attach
        result, refs = attach(db, run, snapshot, current, result, refs)
        public_evidence(db, refs, run=run)
    checks = {} if thesis_reviews is None else thesis_reviews
    if not isinstance(checks, dict):
        raise ValueError('hourly reviews must be keyed by their stable cycle subjects')
    if independent and result is None and snapshot.get('issuer_statements'):
        # Only newly reconciled editions enter this run's material. Historic
        # citations already in the market can still be carried on a review.
        raise Conflict('review the newly reconciled issuer statements in driver_requests before adoption: '
                       + ', '.join(sorted(snapshot['issuer_statements'])))
    if independent and result is None and current and current['payload'].get('market_method') != decisions.MARKET_METHOD:
        raise Conflict('reassess the market with current facts, bounded conditions and product-specific value drivers')
    if independent and result is None and current and any(
            value.get('holding_case') and not (value.get('holding_estimate') or value.get('holding_value_gap'))
            for value in current['payload']['result'].get('valuations', {}).values()):
        raise Conflict('publish the missing holding estimates or the specific unavailable economic inputs before reuse')
    if independent and result is None and original and not current['payload']['result'].get('scenario_sources'):
        raise Conflict('bind the economic paths to their current public cycle theses before reusing this market')
    if independent and result is None and current:
        decisions.require_thesis_scope(current['payload']['result'])
        decisions.require_consistent_fund_flows(current['payload']['result'])
        prior_risks = (current['payload']['result'].get('findings') or {}).get('risks', [])
        if decisions.needs_risk_selection(prior_risks):
            raise Conflict('the earlier market did not select its decisive invalidations. Mark the relevant findings.risks with report:true at market adoption before reuse')
        affected = decisions.monitoring_details(current['payload']['result'])
        if affected:
            raise Conflict('replace the internal price checks with their investment implications before reuse: '
                           + ', '.join(affected))
        if 'findings' not in current['payload']['result']:
            raise Conflict('adopt structured market findings and their investment consequences before reusing this decision')
        if not current['payload']['result'].get('cross_market'):
            raise Conflict('assess the public scenarios and opportunity costs across markets in result.cross_market before reuse')
        valuations = current['payload']['result'].get('valuations', {})
        if valuations and not any(v.get('holding_case') for v in valuations.values()):
            raise Conflict('form the investment-horizon cases from observed economics before reusing this market')
    if independent and result is None and current:
        from .trading_work import live_premises
        _, renew = live_premises(db, run, snapshot, current)
        if renew:
            raise Conflict('replace unavailable valuation inputs before reuse: ' + ', '.join(sorted(renew)))
        from .trading_valuation import DRIVERS
        if any(set(v.get('assets', ())) & DRIVERS.keys() and not v.get('value_drivers')
               for v in current['payload']['result'].get('valuations', {}).values()):
            raise Conflict('reassess the product drivers in trading.public.driver_requests before reusing the market')
    if independent and result is None and current and decisions.legacy_valuation_names(current):
        raise Conflict('compare the legacy spot valuations against observed economic inputs before freezing this new run; '
                       'use reference=null for a comparison that remains unestablished')
    if not independent and (checks or result is not None):
        raise Conflict('only the independent public market assessment may adopt or review a cycle thesis')
    if forecast_comparisons is not None and not independent:
        raise Conflict('event comparisons belong to the independent public decision')
    if independent:
        proposed = result if result is not None else (current['payload']['result'] if current else None)
        if isinstance(proposed, dict):
            from .trading_valuation import check_prices
            check_prices(snapshot, proposed.get('valuations', {}), books=_live_books(db, run, snapshot))
            refs = check_spot_claims(db, snapshot, refs, proposed, run['known_at'], run=run, thesis_reviews=checks)
            session = decisions.us_session_review(proposed, snapshot.get('fund_histories', {}))
            if session:
                raise Conflict('Reassess ' + ', '.join(session['fields']) + ' before freezing. VOO and QQQ have '
                               'completed closes for ' + session['last_session'] + ' in fund_histories. Submit '
                               'the updated public result, distinguishing the close from unpublished flows or credit.')
            pair = decisions.btc_cost_review(proposed, snapshot.get('holding_inputs', {}))
            if pair:
                raise Conflict('Recheck assessments.BTC_REALIZED_COST against holding_inputs.BTC.realized_cost. '
                               'Use the current implied USD cost or omit this duplicate note. Keep dated comparisons '
                               'in the valuation. Latest complete pair: ' + str(pair))
            days = _btc_days(db, snapshot)
            stale = decisions.btc_low_review(proposed, days)
            if stale:
                raise Conflict('Recheck the BTC USD spot low in ' + ', '.join(stale)
                               + '. Use the latest complete UTC day from trading.public.btc_usd_day_lows '
                               + 'or identify the older support by date. Latest: ' + str(days['latest']))
        added = _distinct_valuation_tests(current, result, run['known_at']) if current and result is not None else {}
        # A result can arrive after the author's first trading.public read. Check before writing even one review.
        research = research_records(db, 'PUBLIC', at=run['known_at'])
        completed = valuation_research(research, current, run['known_at'], result, db=db)
        if result is not None:
            # New market decisions retain the exact finding in each applicable valuation.
            require_valuation_research(db, completed, result, refs)
        if current and isinstance(proposed, dict):
            previous = decisions.analysis_view(current, run['known_at'])
            check_unresearched_gaps(previous['payload']['result'].get('valuations', {}),
                                    proposed.get('valuations', {}), research, snapshot.get('holding_inputs', {}))
    reviewed = []
    # An empty collection supplies no reviews and settles nothing. Due
    # conditions follow the same path as when the optional field is omitted.
    if condition_reviews is not None and condition_reviews != []:
        if not independent:
            raise Conflict('submit condition_reviews only during the independent assessment, before freezing')
        if result is None and (not current or market != reference(current)
                               or any(not isinstance(row, dict) or row.get('impact', 'KEEP') != 'KEEP'
                                      or row.get('judgement_change') is not None for row in condition_reviews)):
            raise Conflict('a changed judgement needs a new result. Reuse only the exact current market with KEEP reviews')
        reviewed = _review_before_market(db, run, current, condition_reviews)
        # Persist the original review references with the freeze in this same transaction.
        prior = snapshot.get('independent_condition_reviews', [])
        snapshot = {**snapshot, 'independent_condition_reviews': prior + [ref for ref in reviewed if ref not in prior]}
    comparisons, extra_refs = ({}, [])
    if independent:
        comparisons, extra_refs = trading_forecasts.adjudicate(db, run, snapshot, forecast_comparisons or {}, refs)
        refs = [*refs, *(ref for ref in extra_refs if ref not in refs)]
    if result is not None:
        updated = trading_theses.revisions(db, current, result.get('theses', {}), checks, refs, run)
        record = decisions.adopt_market(db, subject=MARKET, expected_version=expected_version,
                                       result=result, evidence=refs, run=run, theses=updated,
                                       event_comparisons=comparisons, previous=current,
                                       fund_histories=snapshot.get('fund_histories'), snapshot=snapshot)
        if reviewed and decisions.decision_state(db, record, at=run['known_at'])['status'] != 'CURRENT':
            raise Conflict('the proposed public result still needs revision after the submitted condition reviews')
    else:
        plain(reason, 'why current market judgment still applies')
        record = current
        if not record or reference(record) != market:
            raise Conflict('reuse requires the exact current market judgment')
        state = decisions.decision_state(db, record, at=run['known_at'])
        if state['status'] != 'CURRENT':
            raise Conflict('market judgment has expired; review the original conditions')
        if independent:
            # Check again after any KEEP reviews in this transaction. The original deadlines can change.
            completed, _ = _research_to_compare(db, current, run['known_at'], completed, state)
            require_valuation_research(db, completed, None, refs)
    bound = reference(record)
    if independent:
        review = {'reason': reason, 'evidence': refs}
        if added:
            review['distinct_tests'] = added
        if comparisons:
            trading_forecasts.save_decisions(db, run, bound, comparisons)
            review['event_comparisons'] = comparisons
        review.update(public_market=bound, assessed_at=run['known_at'], mode='ADOPT' if result is not None else 'REUSE')
        if result is None and completed:
            review['research_comparisons'] = [_research_basis(record, state, item, run['known_at']) for item in completed]
            for item in completed:
                db.metadata(_research_key(bound, item['evidence']), {'run': run['ref']}, write=True)
        trading_theses.hourly(db, original, trading_theses.bindings(record), checks, refs, run,
                              opened_at=snapshot['public_known_at'])
        from . import trading_brief
        trading_brief.save(db, snapshot)
        db.metadata(material_key(run['ref']), {**snapshot, 'market_binding': bound, 'market_review': review}, write=True)
    copy_id = None
    if public_copy is not None:
        copy_id = trading_public_report.freeze(db, run, destination(db), record, public_copy, independent=independent)
    notice = {}
    if notification is not None:
        if result is None and not notification.get('change'):
            raise ValueError('a new decision obligation must reference the adopted change')
        notice['notification_status'] = register_notification(db, record, notification)
    return {'market': record, 'market_binding': bound, **notice, **({'public_copy_id': copy_id} if copy_id else {}),
            **({'condition_reviews': reviewed} if reviewed else {})}


def frozen_market(db, run, *, with_inputs=False):
    from . import trading_decisions as decisions
    bound = _assessment_binding(material(db, run))
    current = decisions.current_market(db, MARKET)
    if bound and current and reference(current) != bound:
        raise Conflict('a later run has replaced this frozen market. Do not rebind this account. Finish original '
                       'receipts and due historical reviews only. Use EVIDENCE_LIMITED for outstanding work')
    if not current or reference(current) != bound:
        raise Conflict('establish the independent current market result before personal work')
    state = decisions.decision_state(db, current, at=run['known_at'])
    if state['status'] != 'CURRENT':
        from .business_versions import display
        edition = display(db, current['kind'], current['object_id'], current['version'])
        raise Conflict(f"frozen market {edition} is {state['status']}. Preserve the public risk and reassess "
                       'it in the next independent market phase before personal work')
    if with_inputs:
        return current, decisions.market_inputs(db, current, at=run['known_at'], state=state)
    return current


def confirmed_files(db):
    return {name: {'digest': fingerprint(raw), 'text': raw.decode('utf-8')}
            for name, raw in fact_views.sources(db).items()}


def reserved_funds(db, scope, baskets, payload, at):
    """Apply each confirmed dated budget once, including later amendments and retirements."""
    horizons = {p['inputs']['reserve_periods'] for p in scope.values()
                if p.get('kind') == 'TOPUP' and 'reserve_periods' in p['inputs']}
    if len(horizons) > 1:
        raise Conflict('the shared contribution reserve has competing horizons')
    # Earlier immutable agreements used two dates.
    periods = next(iter(horizons), 2)
    schedule, editions = {}, {}
    complete = bool(at and baskets)
    if at:
        for subject in baskets:
            policy = scope[subject]
            if not policy.get('day_of_month'):
                complete = False
                continue
            previous = trading_decisions.current_decision(db, subject, as_of=at)
            target = trading_decisions.planned_date(policy, at, previous)
            day = date.fromisoformat(target)
            for index in range(periods):
                terms = policy
                if index and policy.get('dated_changes'):
                    key = day.isoformat()
                    if key not in editions:
                        editions[key] = trading_policy.inputs(db, None, at=at, plan_date=key)
                    edition, status = editions[key]
                    terms = edition.get(subject)
                    if not terms:
                        # Only an effective retirement can shorten this subject's calendar.
                        if subject not in status['ended']:
                            complete = False
                        break
                    day = day.replace(day=min(terms['day_of_month'], monthrange(day.year, day.month)[1]))
                by_day = schedule.setdefault(terms['currency'], {})
                key = day.isoformat()
                by_day[key] = trading_accounts.number(Decimal(by_day.get(key, '0')) + Decimal(terms['budget']))
                following = trading_decisions._next_month(day)
                day = following.replace(day=min(terms['day_of_month'], monthrange(following.year, following.month)[1]))
    funds = trading_accounts.planning_funds(payload, baskets, schedule)
    if baskets and (mark := trading_accounts.wallet_valuation(payload, funds, at)):
        funds['wallet_mark'] = mark
    if horizons:
        # Dates can coincide across groups, move or end. A count of distinct days
        # is not the number of periods authorized in the investment agreement.
        funds['pool']['reserve_periods'] = periods
        funds['pool']['reserve_calendar'] = ({unit: len(days) for unit, days in schedule.items()}
                                             if complete else None)
    return funds


def run_policies(db, run, release, *, account_ref=None, snapshots=None, include_guide=False):
    research_cutoff = material(db, run)['public_known_at']
    scope, status = policies(db, release, at=run['known_at'], account_ref=account_ref,
                             opened_at=research_cutoff, snapshots=snapshots, include_guide=include_guide)
    # The mandate is applied after independent research; capture can occur in that personal phase.
    status['policy_version'].update(research_cutoff=research_cutoff, policy_cutoff=run['known_at'])
    return scope, status


def policies(db, release, *, account_ref=None, at=None, plan_date=None, policy_cutoff=None, effective_date=None,
             opened_at=None, snapshots=None, include_guide=False):
    cutoff = policy_cutoff or at
    scope, status = trading_policy.inputs(db, release, at=cutoff, plan_date=plan_date,
                                          effective_date=effective_date, include_guide=include_guide)
    status['policy_version'] = trading_policy.version(scope, status)
    status['policy_version']['research_cutoff'] = cutoff
    for subject, policy in scope.items():
        if policy['kind'] != 'POSITION':
            continue
        stored = policy['inputs']
        position = {k: v for k, v in (stored.get('position') or {}).items()
                    if k in ('instrument', 'product', 'direction', 'currency')}
        inputs = {k: stored[k] for k in ('purpose', 'constraints', 'effective_from') if k in stored}
        inputs['position'] = position
        scope[subject] = {'kind': 'POSITION', 'inputs': inputs, 'entry_reference': None,
                          **({'source': policy['source']} if 'source' in policy else {}),
                          'basis': policy['basis'] if 'agreement' in status else
                          fingerprint(encode({'kind': 'POSITION', 'inputs': inputs}))}
        status['policy_version']['report_bases'][subject] = scope[subject]['basis']
        if subject == trading_policy.POSITION_SUBJECT:
            scope[subject]['review_focus'] = trading_decisions.SHORT_REVIEW
    requests = status.get('capture_policy_terms', {})
    for subject, version in list(requests.items()):
        policy = scope.pop(subject, {})
        requests[subject] = {'expected_version': version, **{k: policy[k] for k in ('kind', 'inputs') if k in policy},
                             **status.get('declarations', {}).get(subject, {})}
        status['unavailable'][subject] = 'capture the currently effective purpose and constraints from the confirmed policy document'
    if requests:
        status['state'] = 'PARTIAL' if scope else 'CONFIRMED_POLICY_REQUIRES_RECHECK'
        status['policy_document'] = trading_policy.NAMES[0]
    baskets = {s: {k: p['inputs'][k] for k in ('weights', 'budget', 'currency')}
               for s, p in scope.items() if p['kind'] == 'MONTHLY'}
    for p in scope.values():
        if p['kind'] == 'TOPUP':
            p['baskets'] = baskets
    if account_ref:
        payload = trading_accounts.snapshot(db, account_ref, snapshots=snapshots)
        funds = reserved_funds(db, scope, baskets, payload, at)
        for subject, policy in scope.items():
            if policy['kind'] in ('TOPUP', 'MONTHLY'):
                policy['planning_funds'] = ({**funds, 'hard_limits': policy['inputs']['hard_limits']}
                                            if policy['inputs'].get('hard_limits') else funds)
            view = trading_accounts.member_view(payload, account_ref, subject, policy, opened_at=opened_at, at=at)
            if view:
                policy['account_view'] = view
                observation = view.get('position_observation')
                if observation:
                    policy['position_confirmation'] = observation
                    if observation.get('entry_price'):
                        entry = {'instrument': 'BTCUSDT', 'product': policy['inputs']['position'].get('product'),
                                 'direction': 'SHORT', 'currency': 'USDT', 'price': observation['entry_price'],
                                 'observed_at': observation['as_of'], 'source_ref': observation['source'] + '_POSITION'}
                        policy['entry_reference'] = {**entry, 'revision': fingerprint(encode(entry))}
    return scope, status


def allocation_scope(scope, status):
    """The trading portfolio owns capital allocations. Hedge advice has its own adoption."""
    position = trading_policy.POSITION_SUBJECT
    scope = {s: p for s, p in scope.items() if s != position}
    status = {**status, 'unavailable': {s: gap for s, gap in status['unavailable'].items() if s != position},
              'ended': [s for s in status['ended'] if s != position]}
    if 'capture_policy_terms' in status:
        status['capture_policy_terms'] = {s: p for s, p in status['capture_policy_terms'].items() if s != position}
    if 'declarations' in status:
        status['declarations'] = {s: d for s, d in status['declarations'].items() if s != position}
    if scope:
        status['state'] = 'PARTIAL' if status['unavailable'] else 'CURRENT'
    return scope, status


def hedge_context(db, run, scope, status, market, inputs=None, *, account=None, portfolio=None):
    subject = trading_policy.POSITION_SUBJECT
    policy = scope.get(subject)
    if not policy:
        return {'policy': None, 'gap': status['unavailable'].get(subject),
                'capture': status.get('capture_policy_terms', {}).get(subject)}
    record = trading_decisions.current_decision(db, subject)
    review = personal_state(db, record, policy, run, market_inputs=inputs)
    pending = trading_portfolio.public_review_inputs(db, {subject: record} if record else {}, run['known_at'])
    if subject in pending:
        review = {**review, 'status': 'NEEDS_REVIEW', 'public_changes': pending[subject]}
    context = {'policy': policy, 'market': reference(market), 'review': review,
               'current': reference(record) if record else None}
    if account and record and review['status'] == 'CURRENT':
        from .trading_hedge import portfolio_risk
        risk = portfolio_risk(Entities(db), record, portfolio, run, context['market'], account, policy['basis'])
        if risk:
            context['portfolio_risk'] = risk
    return context


def report_hedge(db, run, release, market):
    scope, status = run_policies(db, run, release, account_ref=trading_accounts.run_reference(db, run))
    context = hedge_context(db, run, scope, status, market)
    if context.get('review', {}).get('status') not in {'CURRENT', 'UNRESOLVED'}:
        return None
    ref = context.get('current')
    return Entities(db).get(ref['kind'], ref['object_id'], version=ref['version']) if ref else None


def save_hedge_advice(db, run, release, *, public_review_basis=None, **proposal):
    subject = trading_policy.POSITION_SUBJECT
    if proposal['subject'] != subject:
        raise ValueError('hedge advice addresses only the main-account BTCUSDT hedge')
    market = frozen_market(db, run)
    scope, _ = run_policies(db, run, release, account_ref=trading_accounts.run_reference(db, run))
    if subject not in scope:
        raise Conflict('capture the confirmed hedge mandate before assessing it')
    from .trading_delivery import DEFAULT_DIRECTION_REASON
    proposal.setdefault('notification', {'reason': DEFAULT_DIRECTION_REASON})
    advice = adopt_personal(db, run, market, {subject: scope[subject]}, **proposal)
    reviews = {subject: {'public_review_basis': public_review_basis, 'reason': advice['payload']['result']['reason']}}
    trading_portfolio.resolve_public_changes(db, advice, {subject: advice}, reviews, run)
    # Once adopted, a subsequent assessment must obtain its own book.
    snapshot = material(db, run)
    if 'protection_basis' in snapshot:
        db.metadata(material_key(run['ref']), {k: v for k, v in snapshot.items() if k != 'protection_basis'}, write=True)
    return advice


def _unit_quotes(db, run, snapshot, view):
    """Recover the frozen public comparison for an unquantified listed security.

    A same-session bid is evidence for a sensitivity test, not a private
    exit or permission to value an old wallet balance.
    """
    from .trading_entry import ask
    books = snapshot.get('latest_books') or {}
    wanted = {a: books['research/equity/' + a] for a, row in view.get('holdings', {}).items()
              if row.get('gap') == 'WALLET_BALANCE_MISSING' and row.get('quantity') is None
              and a not in view.get('regular_closes', {}) and a not in view.get('matched_account_prints', {})
              and 'research/equity/' + a in books}
    if not wanted:
        return {}
    frozen = db.value(snapshot['market_binding']['digest'])
    result = {}
    for value in frozen['payload']['result']['valuations'].values():
        asset = (value.get('holding_estimate') or {}).get('asset')
        source = wanted.get(asset)
        ref = value.get('reference') or {}
        if (not source or value.get('assets') != [asset] or source.get('type') != 'BLOB'
                or ref.get('source') != source or source not in value.get('evidence', ())):
            continue
        try:
            digest = source['digest'].removeprefix('sha256:')
            meta = db.metadata('trading.public.' + digest) or {}
            if (meta.get('digest') != digest or meta.get('run') != identity(run['ref'])
                    or meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('execution_basis')):
                continue
            original = db.value(digest)
            quote = original['content']
            data = json.loads(quote)['data']
            at = run['known_at']
            raw = {'asset': asset, 'source': source, 'currency': 'USD', 'quote': quote, 'price': data['ap']}
            proof = ask(db, raw, value, asset, at, 0)
            receipt = meta['direct_book_receipt']
            session = receipt['regular_session']
            bid, offer = Decimal(str(data['bp'])), Decimal(str(data['ap']))
            if (not proof.get('session_verified') or receipt.get('received_at') != original['known_at']
                    or not 0 < bid <= offer or Decimal(str(data['bs'])) <= 0
                    or not proof['observed_ms'] <= millis(receipt['received_at']) <= millis(at)):
                continue
            end = min(millis(meta['valid_until']), millis(session['close']), proof['observed_ms'] + 900_000)
            if millis(at) >= end:
                continue
            result[asset] = {'source': source, 'bid_usd': str(bid), 'ask_usd': str(offer),
                             'open': session['open'], 'as_of': stamp(datetime.fromtimestamp(
                                 proof['observed_ms'] / 1000, timezone.utc)), 'received_at': receipt['received_at'],
                             'valid_until': stamp(datetime.fromtimestamp(end / 1000, timezone.utc))}
        except (ArithmeticError, ValueError, KeyError, TypeError, Conflict):
            continue
    return result


def portfolio_holdings(db, account_ref, *, run, snapshots=None):
    from . import binance_prices
    if not account_ref:
        return {}
    account = trading_accounts.snapshot(db, account_ref, snapshots=snapshots)
    view = trading_accounts.member_view(account, account_ref, 'portfolio', {'kind': 'PORTFOLIO', 'inputs': {}})
    risk = trading_accounts.planning_funds(account, {})
    view['account_window_start'] = account.get('account_window_start')
    snapshot = material(db, run)
    if snapshot.get('account_snapshot') != account_ref or not snapshot.get('market_binding'):
        raise Conflict('compare holdings only with the account and market frozen in this run')
    closes = binance_prices.regular_closes(snapshot, run['known_at'])
    view['regular_closes'] = closes
    view['sale_capacity'] = trading_portfolio.sale_capacity(view, account, risk, run['known_at'])
    view['valuation_marks'] = {k: v for k, v in account.get('valuation_marks', {}).items()
                               if k in closes or k in view.get('holdings', {}) or k == 'USDT'}
    historical = {}
    if marks := binance_prices.matched_account_prints(db, snapshot, view['valuation_marks'], run['known_at'],
                                                     historical_sources=historical,
                                                     account_start=view['account_window_start']):
        view['matched_account_prints'] = marks
    if historical:
        view['historical_unit_sources'] = historical
    if units := _unit_quotes(db, run, snapshot, view):
        view['unit_quotes'] = units
    view['risk_account'] = {k: risk[k] for k in ('total_usd', 'valuation_as_of', 'valuation_fx', 'exposures', 'cost_account', 'pool')}
    from .trading_quality import economic_exits
    view['economic_exits'] = economic_exits(view, snapshot, run['known_at'], account=account)
    return view


def holding_risk_basis(view, inputs, at):
    from .trading_entry import expired_value
    held = {a for a, h in view.get('holdings', {}).items()
            if h.get('status') == 'NONZERO' or trading_portfolio.held_exposure(h)}
    for members in trading_accounts.COMMON_EXPOSURES.values():
        if held.intersection(members):
            held.update(members)
    risks = {}
    for name, value in inputs.items():
        if name.startswith('valuation/') and held.intersection(value.get('assets', ())):
            risks[name] = {k: value.get(k) for k in ('holding_case', 'holding_estimate', 'assessment')}
            if expired_value(value.get('holding_estimate') or {}, at):
                risks[name]['expired'] = True
            bounds = value.get('holding_bounds')
            if bounds:
                risks[name]['holding_bounds'] = bounds
                if expired_value(bounds, at):
                    risks[name]['bounds_expired'] = True
            if value.get('thesis_refs'):
                risks[name]['thesis_refs'] = value['thesis_refs']
    coverage = trading_portfolio.holding_scope(view, inputs, at=at)
    for marks in coverage.get('by_account_mark', {}).values():
        for asset, mark in marks.items():
            marks[asset] = {k: mark[k] for k in ('quantity', 'price_usd', 'base_change_usd', 'adverse_change_usd',
                                                      'index_proxy') if k in mark}
            for key in ('regular_close', 'proxy_close'):
                if key in mark:
                    marks[asset][key] = {k: mark[key][k] for k in ('session', 'price_usd', 'valid_until')}
    if view.get('economic_exits'):
        risks['economic_exits'] = {}
        for asset, terms in view['economic_exits'].items():
            bound = dict(terms)
            if 'comparison_only' in bound:
                bound['comparison_only'] = {k: v for k, v in bound['comparison_only'].items()
                                            if k not in ('wallet_at', 'product_at')}
            if 'release_at_mark' in bound:
                bound['release_at_mark'] = {k: {name: val for name, val in row.items() if name != 'as_of'}
                                            for k, row in bound['release_at_mark'].items()}
            risks['economic_exits'][asset] = bound
    # Recompute the aggregate on every read. Only membership below the
    # threshold is decision-relevant. The account separately binds quantities.
    coverage.pop('combined_usd', None)
    risks['spot_scope'] = {**coverage, 'observed_size': sorted(coverage.get('observed_size', ()))}
    risks['spot_exit'] = {asset: {**{k: row.get(k) for k in ('free', 'locked', 'wallets', 'gaps', 'order_count')},
                                 'non_spot': {k: {name: v for name, v in route.items() if name not in ('as_of', 'wallet_at')}
                                              for k, route in row.get('non_spot', {}).items()},
                                 'fees': {unit: fee['taker_pct'] for unit, fee in row['fees'].items()}}
                          for asset, row in view.get('sale_capacity', {}).items()}
    return fingerprint(encode(risks))


def assistant_receipt(db, run, report_id=None):
    """Return only a confirmed reply at the bound destination, never an inferred assistant run."""
    from . import trading_delivery as delivery
    try:
        target = destination(db)
        if report_id is None:
            latest = delivery.report_base(db, target, identity_only=True)
            if not latest:
                return
            report_id = latest['report_id']
        record = delivery._by_id(db, report_id, delivery.REPORT)
        if record['recorded_ms'] > millis(run['known_at']):
            return
        link = delivery.receipt_link(record['payload'], run['ref'], target)
        if link and link.get('channel') != 'PRIVATE_PAGE' and link['report_id'] == report_id and utc(link['checked_at']) <= utc(run['known_at']):
            return {k: link[k] for k in ('report_id', 'record_ref', 'run_ref', 'checked_at')}
    except (Conflict, ValueError):
        return


def _funding_target(scope, basket):
    policy = scope.get('basket-topup') or {}
    if policy.get('inputs', {}).get('opportunity_basis') == 'DISCOUNT_RECOVERY':
        return policy.get('baskets', {}).get(basket, {}).get('currency')


def _conversion_pair(db, previous, scope, at):
    """Use the prior bound route only for the next fee read, never as a live price or a history grant."""
    if not previous or not previous.get('source_ref'):
        return None
    prior = db.metadata(material_key(previous['source_ref'])) or {}
    route = prior.get('conversion_fee_route')
    if (not route or prior.get('account_snapshot') != reference(previous)
            or _funding_target(scope, route['basket']) != route['to']
            or millis(route['known_at']) > millis(at)):
        return None
    meta = db.metadata('trading.public.' + route['source']['digest'].removeprefix('sha256:')) or {}
    if meta.get('execution_basis') != {'run': previous['source_ref'], 'market': prior.get('market_binding')}:
        return None
    return _stable_instrument(meta.get('direct_book_receipt') or {})


def _stable_instrument(receipt):
    try:
        rows = json.loads(receipt['exchange_info']['content'])['symbols']
        row, = rows
        base, unit = row['baseAsset'], row['quoteAsset']
        if ({base, unit} == set(trading_accounts.STABLECOINS) and row['symbol'] == base + unit
                and row['status'] == 'TRADING' and 'LIMIT' in row['orderTypes']):
            return base, unit
    except (ValueError, KeyError, TypeError):
        pass
    return None


def fund_quote_groups(scope, values, holdings, at):
    """Select eligible USD fund symbols, never infer session availability or FX."""
    from .binance_prices import PUBLIC_FUNDS
    from .trading_entry import equity_hours
    if not equity_hours(at):
        return {}
    covered = {asset for name, row in values.items() if name.startswith('valuation/')
               for asset in row.get('assets', ()) if asset in PUBLIC_FUNDS}
    eligible = covered.difference(holdings.get('regular_closes') or {})
    requests = {}
    for key, policy in scope.items():
        if policy['kind'] == 'MONTHLY' and (symbols := eligible.intersection(policy['inputs']['weights'])):
            requests[key] = sorted(symbols)
    return requests


def account_readiness(db, run, release):
    market = frozen_market(db, run)
    binding = reference(market)
    floor = None
    from .binance_costs import products
    initial = material(db, run)
    ref = initial.get('account_snapshot')
    if ref:
        account = trading_accounts.snapshot(db, ref)
        bots = {**account.get('trading_bots_refresh', {}), 'next': 'PINNED'}
        fees = {'next': 'PINNED', 'pairs': []}
        main = {'next': 'PINNED', 'coverage': (account.get('web', {}).get('main_api') or {}).get('scopes')}
        if account.get('web', {}).get('spot_open'):
            from .binance_spot import scope_status
            main['spot_open'] = scope_status(account['web']['spot_open'])
        positions = account.get('cost_account', {}).get('positions', {})
        totals = {'next': 'PINNED', 'gaps': {
            a: {'reason': p['gap'], 'total_as_of': p['quantity_as_of']}
            for a, p in positions.items() if p.get('gap') == 'WALLET_CHANGE_REQUIRES_RECONCILIATION'}}
        if account.get('overview_check'):
            totals['browser_gap'] = account['overview_check']
        valuation_products = {}
    else:
        web = Entities(db).get('FACT_PROJECTION', binance_ledger.OWNER, as_of=run['known_at'])
        account = {'web': binance_ledger.personal_view(web['payload'])} if web else {}
        previous = Entities(db).get('FACT_PROJECTION', trading_accounts.OWNER, as_of=run['known_at'])
        bots = trading_accounts.trading_bots_refresh(web['payload'] if web else {}, initial, run['known_at'],
                                                     previous=previous)
        totals = trading_accounts.spot_totals_refresh(db, run, initial, account.get('web', {}), bots)
        valuation_products = products(web['payload']) if web else {}
        scope, policy_status = run_policies(db, run, release) if valuation_products else ({}, {})
        if (scope and not policy_status.get('unavailable')
                and (any(s.get('check_earn_wallet') or s.get('gap') == 'VERIFY_REDEMPTION_AND_CREDIT_TIME'
                         for s in totals.get('cash_sources', {}).values())
                     or any(g.get('earn_increment') for g in totals.get('gaps', {}).values()))):
            floor = trading_accounts._cash_floor(db, run, initial, scope, market, account.get('web', {}))
        main = trading_accounts.account_refresh(web, run, initial, scope, valuation_products)
        conversion = _conversion_pair(db, previous, scope, run['known_at'])
        fees = trading_accounts.spot_fees_refresh(account.get('web', {}), scope, valuation_products,
                                                  run['known_at'], conversion_pair=conversion,
                                                  sales=trading_accounts.sale_fee_pairs(
                                                      previous, valuation_products, run['known_at']))
    refresh = trading_accounts.futures_refresh(account.get('web', {}), initial['public_known_at'],
                                               run['known_at'], pinned=bool(ref), gap=account.get('futures_check'),
                                               local_check=account.get('local_check'))
    checks = trading_accounts.evidence_checks(main, totals, refresh, bots, fees, pinned=bool(ref), floor=floor)
    if floor:
        totals['verified_floor'] = floor
        if totals.get('gaps') and all(checks.get('total.' + unit, checks.get('earn.' + unit, {})).get('next')
                                      == 'USE_LOWER_BOUND' for unit in totals['gaps']):
            totals['next'] = 'USE_LOWER_BOUND'
        if not any(k.startswith(('redemption.', 'earn.', 'funding.', 'total.')) and
                   v['next'] != 'USE_LOWER_BOUND' for k, v in checks.items()):
            totals['funding_next'] = 'USE_LOWER_BOUND'
    if ref and account.get('evidence_checks'):
        totals['bound_checks'] = account['evidence_checks']
    return {'market': binding, 'account_snapshot': ref, 'futures_refresh': refresh, 'spot_totals_refresh': totals,
            'evidence_checks': checks,
            'main_account_refresh': main, 'trading_bots_refresh': bots,
            'spot_fees_refresh': fees, 'valuation_products': valuation_products}


def _monthly_pair(policy, snapshot, market, account, at):
    if (policy.get('kind') == 'MONTHLY' and policy.get('currency') in ('USDC','USDT')
            and set(policy.get('inputs',{}).get('weights',{})) == {'BNB','BTC'}):
        from .trading_quality import monthly_history
        return monthly_history(snapshot, market, account, at)


def personal_context(db, run, release, *, params=None):
    from . import trading_decisions as decisions, trading_outcomes, trading_proportional
    market, inputs = frozen_market(db, run, with_inputs=True)
    account_ref = trading_accounts.run_reference(db, run)
    snapshots = {}
    scope, status = run_policies(db, run, release, account_ref=account_ref, snapshots=snapshots, include_guide=True)
    principles = status.pop('principles', {})
    portfolio = trading_portfolio.current(db)
    hedge = hedge_context(db, run, scope, status, market, inputs, account=account_ref, portfolio=portfolio)
    scope, status = allocation_scope(scope, status)
    records = {subject: decisions.current_decision(db, subject) for subject in scope}
    from .trading_quality import residual_test
    public_snapshot = material(db, run)
    _bind_fund_asks(db, run, public_snapshot, reference(market), account_ref, scope, inputs)
    current_baskets = {}
    displayed_topup = None
    base = None
    if account_ref and ('basket-topup' in scope or hedge.get('policy')):
        from . import trading_delivery
        try:
            target = destination(db)
        except Conflict:
            target = None
        if target:
            base = trading_delivery.report_base(db, target)
            if 'basket-topup' in scope:
                displayed_topup = trading_delivery.displayed_basket_terms(base, 'basket-topup')
            if base and base.get('seeded') and hedge.get('policy'):
                subject = trading_policy.POSITION_SUBJECT
                shown = trading_report.displayed_modules(base)['allocation'].get(subject)
                if shown:
                    hedge['displayed'] = {'base_report_id': base['report_id'], 'path': 'allocation.' + subject,
                                          'text': shown}
    for subject, policy in scope.items():
        if policy['kind'] == 'TOPUP' and records[subject]:
            assessed, prior = trading_proportional.previous_assessment(records[subject], policy, run['known_at'])
            policy['prior_topup'] = {k: prior[k] for k in ('issued', 'groups') if k in prior}
            current_baskets[subject] = assessed if prior.get('decision_version') == 3 else None
        if policy['kind'] == 'MONTHLY':
            schedule = decisions.contribution_schedule(policy, run['known_at'], records[subject], run_ref=run['ref'])
            policy.update(schedule)
            policy['in_month_window'] = decisions.in_month_window(policy, schedule, run['known_at'])
            policy['funding_check'] = decisions.contribution_funding(
                policy.get('planning_funds') or {}, policy['currency'], schedule['planned_date'], run['known_at'])
            policy['risk_sources'] = decisions.monthly_risk_sources(inputs, policy)
            from .trading_comparison import planning_screen
            pair = _monthly_pair(policy, public_snapshot, reference(market), account_ref, run['known_at'])
            terms = {**policy, 'price_windows': pair} if pair else policy
            screen = policy['planning_screen'] = planning_screen(terms, inputs, run['known_at'])
            if pair:
                screen['price_windows'] = {k:pair[k] for k in ('days','samples')}
            stress = residual_test(screen, policy['inputs']['weights'], public_snapshot, run['known_at'])
            if stress:
                screen['residual_test'] = stress
            if schedule.get('deferred_until'):
                policy['deferral_source'] = reference(records[subject])
    review = {subject: personal_state(db, record, scope[subject], run, market_inputs=inputs, portfolio=portfolio)
              for subject, record in records.items()}
    active = portfolio if trading_portfolio.effective(portfolio, run['known_at']) else None
    for subject, changed in trading_portfolio.changed_inputs(db, active, records).items():
        state = review[subject]
        if state['status'] in {'CURRENT', 'UNRESOLVED'}:
            state['status'] = 'NEEDS_REVIEW'
        state['changed_portfolio_inputs'] = changed
    pending = trading_portfolio.public_review_inputs(db, records, run['known_at'])
    for subject, changes in pending.items():
        review[subject]['public_changes'] = changes
    visible = {}
    hidden = False
    as_of = millis(run['known_at'])
    for subject, record in records.items():
        state = review[subject]
        if record and (state.get('holdings_hedge_reassessment_required') or state.get('account_scope_changed')
                       or (subject in current_baskets and not current_baskets[subject])
                       or decisions.assessment_gap(record['payload'])
                       or record['payload']['policy']['basis'] != scope[subject]['basis']
                       or millis(record['payload']['result']['valid_until']) <= as_of):
            # Keep the transaction identity for replacement and any open
            # reviews. Never expose an obsolete recommendation as a choice.
            visible[subject] = reference(record)
            # New account facts withdraw the prior recommendation. Keep the
            # independently adopted contingency amounts available for reappraisal.
            if state.get('account_scope_changed') or millis(record['payload']['result']['valid_until']) <= as_of:
                # compare_members still checks a change of alternatives for
                # the same monthly plan after price expiry. Supply only the
                # exact comparison, never the expired recommendation for reuse.
                prior = trading_portfolio.ranking_reference(
                    record, scope[subject], portfolio, run['known_at'], comparison_only=True)
                if prior:
                    state['prior_ranking'] = prior
            hidden = True
        elif subject in current_baskets:
            visible[subject] = current_baskets[subject]
        else:
            visible[subject] = decisions.analysis_view(record, run['known_at'])
    scenario_review = trading_portfolio.scenario_review(db, active, market)
    usable_plan = active if active and set(active['payload']['decisions']) == set(scope) else None
    holding_view = portfolio_holdings(db, account_ref, run=run, snapshots=snapshots)
    from .acceptance import open_findings
    holding_view['repair_due'] = open_findings(db)
    # Offer the current private sell-side quote for reuse, never a public
    # closing price, a basket bid or a quote from another account snapshot.
    for asset, exit_view in holding_view.get('economic_exits', {}).items():
        if not exit_view.get('wallet_fact'):
            continue
        for currency in holding_view['sale_capacity'][asset]['fees']:
            ref = (material(db, run).get('latest_books') or {}).get('execution/spot/' + asset + currency)
            if not ref:
                continue
            meta = db.metadata('trading.public.' + ref['digest']) or {}
            if (meta.get('execution_basis') == {'market': reference(market), 'run': run['ref']}
                    and (meta.get('direct_book_receipt') or {}).get('sell_rules') is not None
                    and meta.get('known_at') and millis(meta['known_at']) <= millis(run['known_at'])
                    and meta.get('valid_until') and millis(meta['valid_until']) > max(millis(), millis(run['known_at']))):
                exit_view.setdefault('sale_books', {})[currency] = {'book': ref, 'valid_until': meta['valid_until']}
    if account_ref and public_snapshot.get('latest_books'):
        from .trading_comparison import release_depth
        if studies := release_depth(db, run, public_snapshot, holding_view, selected=inputs):
            holding_view['release_tests'] = studies
    holding_view['assessment_scope'] = trading_portfolio.holding_scope(holding_view, inputs, at=run['known_at'],
                                                                      explain=True)
    holding_view['forward_scenarios'] = trading_portfolio.holding_scenarios(holding_view, inputs, run['known_at'])
    discipline = active['payload'].get('spot_discipline', {}) if active else {}
    from .trading_quality import conflict_evidence, holding_review_scope, next_reviews, review_input
    comparison = holding_review_scope((portfolio or {}).get('payload', {}).get('spot_discipline', {}),
                                      holding_view['assessment_scope']['required'])
    holding_view['comparison_review'] = comparison
    observations = conflict_evidence(inputs, holding_view, run['known_at'])
    holding_view['conflict_evidence'] = {key: {k: v for k, v in fact.items() if k != 'proof'}
                                         for key, fact in observations.items()}
    screens = trading_proportional.entry_screens(scope.get('basket-topup'), inputs, run['known_at'])
    if portfolio:
        checks_due = next_reviews(review_input(db, portfolio), inputs, holding_view, run['known_at'],
                                  entry_screens=screens)
        holding_view['decision_reviews'] = checks_due
        affected = [key.split('/', 1)[1] for key, row in checks_due.items()
                    if row.get('fee_change') or row.get('fee_scope_correction') or row.get('joint_review')]
        pressure = [key.split('/', 1)[1] for key, row in checks_due.items() if row.get('pressure_review')]
        if affected or pressure:
            usable_plan = None
            state = review['basket-topup']
            if affected:
                state['fee_review'] = affected
            if pressure:
                state['pressure_review'] = pressure
            if state.get('status') in {'CURRENT', 'UNRESOLVED'}:
                state['status'] = 'NEEDS_REVIEW'
        original = portfolio['payload'].get('spot_discipline', {})
        assessed_at = datetime.fromtimestamp(portfolio['known_ms'] / 1000, timezone.utc)
        holding_view['open_questions'] = trading_portfolio.holding_questions(
            original, holding_view, inputs, market['payload']['result']['valid_until'],
            at=assessed_at, scope=scope, members={})
        for question in holding_view['open_questions'].values():
            question['review_due'] = millis(question['by']) <= as_of
    if (active and (not trading_portfolio.sale_current(db, active, run)
                    or discipline.get('basis') != holding_view.get('basis') or
                    discipline.get('risk_basis') != holding_risk_basis(holding_view, inputs, run['known_at'])) or
            hidden or comparison['reassess'] or (scenario_review or {}).get('missing_portfolio_effects') or
            active and decisions.joint_reason_gap(active['payload']['conclusion'], {s: r for s, r in records.items() if r},
                                                 scenarios=trading_portfolio.scenario_effects(active['payload']))):
        usable_plan = None
    # Keep every pending check in the member state. A public observation is
    # not itself a private review. A new dated allocation can apply it once.
    independent = public_snapshot.get('independent_condition_reviews', [])
    targets, monthly = [], []
    for subject, state in review.items():
        record, policy = records[subject], scope[subject]
        checks = state['conditions']
        matched = {}
        if (record and policy['kind'] == 'MONTHLY' and record['payload']['policy']['basis'] == policy['basis']
                and policy.get('planned_date') == record['payload']['result'].get('planned_date')):
            matched = {c['id']: reference(observation) for c, observation in
                       decisions.monthly_public_checks(db, record, checks, inputs, run, independent)}
        for c in checks:
            if c['id'] in matched and not c.get('from_prior_version'):
                monthly.append({'subject': subject, **c, 'public_review': matched[c['id']]})
            elif _pending_check(c):
                targets.append({'subject': subject, **c})
    reviews = portfolio['payload'].get('cloud_reviews', []) if portfolio else []
    receipt = assistant_receipt(db, run) if account_ref else None
    comparison_basis = trading_portfolio.comparison_basis(portfolio, base, scope, run)
    if comparison_basis['displayed'].get('spot'):
        changes = trading_portfolio.unit_scenario_changes(
            db, base, inputs, holding_view['assessment_scope'].get('by_unit'))
        if changes:
            comparison_basis['unit_scenarios'] = changes
    # An unchanged order book does not close an independent report review.
    context = {'market': reference(market), 'market_inputs': inputs, 'displayed_topup': displayed_topup,
            'market_valid_until': market['payload']['result']['valid_until'],
            'fund_quote_groups': fund_quote_groups(scope, inputs, holding_view, run['known_at']),
            'entry_screens': screens,
            'product_observations': trading_proportional.product_history(scope.get('basket-topup'), run['known_at']),
            'spot_comparisons': trading_proportional.spot_comparisons(scope.get('basket-topup'), inputs, run['known_at']),
            'equity_references': trading_proportional.equity_references(
                db, scope.get('basket-topup'), inputs, run['known_at'], run['ref']),
            'cycle_evidence': decisions.cycle_evidence(db, inputs, run['known_at']),
            'principles': principles, 'policy_status': status, 'policies': scope, 'current': visible,
            'hedge_advice': hedge, 'spot_holdings': holding_view,
            'account_snapshot': (dict(reference=account_ref, **trading_accounts.snapshot(db, account_ref, snapshots=snapshots))
                                 if account_ref else None),
            'portfolio': (decisions.analysis_view(usable_plan, run['known_at']) if usable_plan else
                          reference(portfolio) if portfolio else None),
            'prior_topup_sources': trading_portfolio.prior_topup_sources(portfolio, scope),
            'comparison_basis': comparison_basis,
            'cloud_reviews': reviews,
            **({'closed_review_sources': portfolio['payload']['closed_review_sources']}
               if portfolio and portfolio['payload'].get('closed_review_sources') else {}),
            **({'assistant_review_receipt': receipt} if receipt else {}),
            'scenario_review': scenario_review,
            'protection_due': trading_outcomes.due_protection(db, run) if account_ref else None,
            'review': review, 'review_targets': targets, 'monthly_rechecks': monthly}
    if not params:
        return context

    from . import trading_brief
    params = dict(params)
    baskets = params.pop('basket_books', None)
    view = trading_brief.read(db, run, public_snapshot, context, params, personal=True)
    if baskets:
        # Only after validating this key. Reuse the frozen market,
        # account and active basket set, never a previous worksheet.
        if (not view['account_snapshot'].get('reference')
                or not set(baskets) <= context['spot_comparisons'].keys()):
            raise Conflict('select active spot baskets from the bound personal account')
        view['basket_books'] = _current_basket_books(db, run, view['market'], baskets)
    elif params.get('key') and params['view'] == 'work':
        # The current prices are supplemental evidence, not a new binding.
        # Validate the key first and reuse the original records from this read.
        exposure = _exposure_changes(db, run, context, portfolio, records.get('basket-topup'))
        if exposure:
            view['work']['exposure_changes'] = exposure
    return view


def _monthly_btc_low_review(db, run, policy, result):
    if policy['kind'] != 'MONTHLY' or 'BTC' not in policy['inputs']['weights']:
        return None
    # An existing monthly reason can already include the previously adopted risk sentence.
    claims = [result.get(k) for k in ('risk', 'reason')]
    if not any(isinstance(s, str) and ('完整' in s or '已闭合' in s) for s in claims):
        return None
    days = _btc_days(db, material(db, run))
    if any(trading_decisions.stale_btc_low(text, days) for text in claims):
        return days
    return None


def personal_state(db, record, policy, run, *, market_inputs=None, portfolio=None, frozen_display=False):
    state = _personal_state(db, record, policy, run, market_inputs=market_inputs, portfolio=portfolio,
                            frozen_display=frozen_display)
    if record and record['payload']['subject'] == trading_policy.POSITION_SUBJECT:
        from .trading_delivery import previous_display
        previous = previous_display(db, destination=destination(db), decision_id=record['object_id'], at=run['known_at'])
        check = (previous or {}).get('hedge_readback')
        if check and check['decision'] == reference(record):
            if check['status'] != 'IN_RANGE':
                return {**state, 'status': 'NEEDS_REVIEW', 'hedge_readback': check}
            # A still-current decision may have been checked before signed-fee comparisons were available.
            if not frozen_display and check.get('quote'):
                from .trading_hedge import taker_reversal
                payload = record['payload']
                unit = payload['result'].get('unit_assessment') or {}
                if taker_reversal(unit, payload['policy'], dispatch_quote=check['quote']):
                    return {**state, 'status': 'NEEDS_REVIEW', 'hedge_readback': check,
                            'taker_reassessment_required': True}
    return state


def _same_evidence(db, before, after):
    """Only collapse reorderings or re-retrieval of the very same registered observation."""
    if before == after:
        return True
    if not isinstance(before, list) or not isinstance(after, list) or len(before) != len(after):
        return False
    unmatched = list(after)
    prior = []
    for ref in before:
        if ref in unmatched:
            unmatched.remove(ref)
        else:
            prior.append(ref)
    if not prior:
        return True
    if any(ref.get('type') != 'BLOB' or ref.get('relation', 'EVIDENCE') != 'EVIDENCE'
           for ref in prior + unmatched):
        return False
    digests = {ref['digest'].removeprefix('sha256:') for ref in prior + unmatched}
    originals = {}
    for url, meta, doc in _registered_sources(db, digests, 2**63 - 1, set()):
        # The same bytes at a different economic instant may be a different price.
        originals[meta['digest']] = identity(doc['source'], url, doc['observed_at'], doc['content'])
    if originals.keys() != digests:
        return False
    def observed(refs):
        return sorted(encode({**r, 'digest': originals[r['digest'].removeprefix('sha256:')]}) for r in refs)
    return observed(prior) == observed(unmatched)


def _same_market_input(db, key, before, after):
    if before == after:
        return True
    if not key.startswith('valuation/'):
        return False
    old, new = dict(before), dict(after)
    old_checks, new_checks = old.pop('conditions', {}), new.pop('conditions', {})
    prior, latest = old.pop('evidence', []), new.pop('evidence', [])
    if old != new or old_checks.keys() != new_checks.keys() or not _same_evidence(db, prior, latest):
        return False
    for cid, previous in old_checks.items():
        left, right = dict(previous), dict(new_checks[cid])
        a, b = left.pop('review_ref', None), right.pop('review_ref', None)
        if left != right:
            return False
        if a == b:
            continue
        if (not a or not b or a.get('kind') != 'REVIEW' or b.get('kind') != 'REVIEW'
                or a['object_id'] != b['object_id'] or a['version'] >= b['version']):
            return False
        first, last = (_read_source(db, ref['digest'], set()) for ref in (a, b))
        if not first or not last:
            return False
        first, last = dict(first), dict(last)
        earlier, later = first.pop('dependencies', None), last.pop('dependencies', None)
        detail = first.get('payload', {})
        if (first != last or detail.get('subject') != left.get('origin') or detail.get('condition_id') != cid
                or detail.get('impact') != 'KEEP' or detail.get('revision_required') or not earlier or not later
                or not _same_evidence(db, earlier, later)):
            return False
    return True


def _personal_state(db, record, policy, run, *, market_inputs, portfolio, frozen_display):
    from . import trading_decisions as decisions
    if (record and not frozen_display and record['payload']['subject'] == trading_policy.POSITION_SUBJECT
            and record['payload']['policy'].get('review_focus') != decisions.SHORT_REVIEW):
        return {'status': 'NEEDS_REVIEW', 'holdings_hedge_reassessment_required': True, 'conditions': []}
    gap = decisions.assessment_gap(record['payload']) if record else None
    if gap:
        checks = []
        if gap == 'reassess_policy_reason' and record['payload']['policy']['basis'] == policy['basis']:
            checks = [{k: c[k] for k in ('id', 'criterion', 'review_of', 'market_condition', 'review_at', 'observation_end', 'close_at',
                                          'target', 'origin', 'next_review_at', 'pending', 'due', 'review_ref',
                                           'review_known_ms', 'prior_check') if k in c}
                      for c in decisions.decision_state(db, record, at=run['known_at'])['conditions']]
        return {'status': 'NEEDS_REVIEW', 'conditions': checks, gap: True}
    if record and not frozen_display and record['payload']['policy']['basis'] != policy['basis']:
        return {'status': 'NEEDS_REVIEW', 'conditions': [], 'policy_changed': True}
    view = policy.get('account_view')
    if record and policy['kind'] == 'MONTHLY' and not frozen_display:
        target = decisions.planned_date(policy, run['known_at'], record)
        result = record['payload']['result']
        stale = _monthly_btc_low_review(db, run, policy, result)
        if stale:
            return {'status': 'NEEDS_REVIEW', 'conditions': decisions.decision_state(db, record, at=run['known_at'])['conditions'],
                    'btc_usd_lows_to_reassess': stale}
        just_settled = result.get('settled_deferral') and record['source_ref'] == run['ref']
        if result.get('planned_date') != target and not just_settled:
            return {'status': 'NEEDS_REVIEW', 'conditions': [], 'planned_date': target}
        zone = ZoneInfo(policy['calendar'])
        if (utc(run['known_at']).astimezone(zone).date().isoformat() == target
                and datetime.fromtimestamp(record['known_ms'] / 1000, zone).date().isoformat() < target):
            return {'status': 'NEEDS_REVIEW', 'conditions': decisions.decision_state(db, record, at=run['known_at'])['conditions'],
                    'planned_date': target}
    state = decisions.decision_state(db, record, at=run['known_at'], policy=policy)
    if record and view and not frozen_display:
        payload = record['payload']
        if not trading_accounts.same_member_facts(payload, policy):
            return {**state, 'status': 'NEEDS_REVIEW', 'account_scope_changed': True}
        claims = trading_accounts.member_claims(payload['result'], payload.get('account_basis', {}).get('assessment'))
        asset = trading_accounts.unbacked_spot(view, claims)
        if asset:
            return {**state, 'status': 'NEEDS_REVIEW', 'correct_native_spot_premise': asset}
    if not record or state['status'] not in {'CURRENT', 'UNRESOLVED'}:
        return state
    payload = record['payload']
    result = payload['result']
    if not frozen_display and payload['subject'] == trading_policy.POSITION_SUBJECT:
        conditional = (view or {}).get('status') not in ('PRESENT', 'ABSENT')
        if (result['decision'] == 'NO_POSITION' or result['decision'] != 'UNRESOLVED'
                and bool(result.get('conditional_actions')) != conditional):
            return {**state, 'status': 'NEEDS_REVIEW', 'review_current_price_direction': True}
        unit = result.get('unit_assessment') or {}
        if (result['decision'] != 'UNRESOLVED' and ('research_price' not in unit
                or record['source_ref'] != run['ref'] or not unit.get('protection', {}).get('until')
                or millis(unit['protection']['until']) <= millis(run['known_at']))):
            return {**state, 'status': 'NEEDS_REVIEW', 'unit_contract_assessment_required': True}
        if result['decision'] in decisions.SHORT_DIRECTIONS | {'EXIT'} and 'protection' not in result['unit_assessment']:
            return {**state, 'status': 'NEEDS_REVIEW', 'compare_remaining_protection': True}
    # Reconcile the original edition against its own material. On a later
    # run an incomplete comparison cannot stand in for a new assessment.
    if (not frozen_display and record['source_ref'] != run['ref'] and policy['kind'] == 'MONTHLY'
            and (not result.get('comparisons') or (result['decision'] == 'UNRESOLVED'
                                                   and not result.get('unranked_comparison')))):
        return {**state, 'status': 'NEEDS_REVIEW', 'review_monthly_alternatives': True}
    if not frozen_display and record['source_ref'] != run['ref'] and policy['kind'] == 'MONTHLY':
        study = result.get('comparison_at_price') or result.get('unranked_comparison') or {}
        if not (study.get('timing') or {}).get('reason'):
            return {**state, 'status': 'NEEDS_REVIEW', 'review_remaining_month_opportunity': True}
    if (not frozen_display and (result.get('material_risk') or result.get('risk_acceptance'))
            and result['decision'] != 'UNRESOLVED'):
        required = {'runner_up_amount', 'comparison_at_price'}
        if not result.get('account_constraint') and not (result.get('comparison_at_price') or {}).get('gap'):
            required.add('price_basis')
        if not required <= result.keys():
            return {**state, 'status': 'NEEDS_REVIEW', 'review_monthly_alternatives': True}
        if not {'holding_period', 'paths'} <= (result['comparison_at_price'] or {}).keys():
            return {**state, 'status': 'NEEDS_REVIEW', 'review_investment_holding_period': True}
        if 'ranking_basis' not in result['comparison_at_price'] and not result['comparison_at_price'].get('gap'):
            return {**state, 'status': 'NEEDS_REVIEW', 'review_basis_for_selected_amount': True}
        if result['decision'] == 'SKIP' and not result.get('month_close_reason'):
            return {**state, 'status': 'NEEDS_REVIEW', 'review_remaining_month_opportunity': True}
    topup_plan = result.get('topup') or {}
    if not frozen_display and payload['policy'].get('opportunity_basis') == 'DISCOUNT_RECOVERY':
        from .trading_recovery import adopted_criteria
        from .trading_access import missed_exit_evidence
        if topup_plan.get('decision_version') != 3:
            return {**state, 'status': 'NEEDS_REVIEW', 'review_dated_cash_and_entire_basket': True}
        if any(row.get('reserve_until') and millis(row['reserve_until']) <= millis(run['known_at'])
               for row in topup_plan.get('issued', {}).values()):
            return {**state, 'status': 'NEEDS_REVIEW', 'review_expired_tranche': True}
        for group in topup_plan.get('groups', {}).values():
            recovery = group.get('recovery', {})
            factors = group.get('economics')
            if not factors or missed_exit_evidence(group) or any(
                    c.get('valid_until') and millis(c['valid_until']) <= millis(run['known_at'])
                    for c in factors['access'].values()):
                return {**state, 'status': 'NEEDS_REVIEW', 'review_access_and_exit': True}
            if 'assessment' not in recovery:
                return {**state, 'status': 'NEEDS_REVIEW', 'distinguish_missing_value_from_waiting': True}
            criteria = adopted_criteria(group, result['conditions'])
            if not criteria or group.get('reconsider_when') != ' '.join(criteria):
                return {**state, 'status': 'NEEDS_REVIEW', 'review_basket_conditions': True}
            if (group.get('decision') in ('BUY', 'WAIT') and recovery['assessment'] != 'IMPAIRED'
                    and 'comparison' not in recovery
                    and (group.get('cases') or (recovery.get('stance') in ('WAIT_PRICE', 'WAIT_EVIDENCE')
                         and Decimal(topup_plan.get('cash', {}).get('base') or '0') > 0))):
                return {**state, 'status': 'NEEDS_REVIEW', 'compare_entry_choices': True}
    if not frozen_display and topup_plan.get('groups') and any(
            'net_returns_pct' not in case
            for group in topup_plan['groups'].values() for case in group.get('cases', ())):
        return {**state, 'status': 'NEEDS_REVIEW', 'compare_holding_scenarios_and_cash': True}
    watches = [topup_plan.get('watch'), *(g.get('watch') for g in topup_plan.get('groups', {}).values())]
    if not frozen_display and any(w and millis(w['valid_through']) <= millis(run['known_at']) for w in watches):
        return {**state, 'status': 'NEEDS_REVIEW', 'expired_basket_entry': True}
    before = payload['market_inputs']
    if not frozen_display and policy['kind'] in ('TOPUP', 'MONTHLY', 'OPPORTUNITY'):
        expired = sorted(name for name, v in before.items() if name.startswith('valuation/') and any(
            record['known_ms'] < millis(t) <= millis(run['known_at'])
            for k in ('holding_estimate', 'holding_bounds') for field in ('valid_until', 'checkpoint')
            if (t := (v.get(k) or {}).get(field))))
        if expired:
            return {**state, 'status': 'NEEDS_REVIEW', 'expired_holding_values': expired}
    live_conditions = any(key.startswith('valuation/') and value.get('conditions') for key, value in before.items())
    spot = policy['kind'] in {'MONTHLY', 'OPPORTUNITY'}
    choice = payload['result']['decision']
    selected = before
    if state.get('market_changed') or live_conditions:
        if market_inputs is None:
            # Use the same knowledge cutoff as decision_state, including after a newer market is adopted.
            market = decisions.current_market(db, MARKET, as_of=run['known_at'])
            if market is None:
                return {**state, 'status': 'NEEDS_REVIEW', 'missing_market_inputs': sorted(before)}
            market_inputs = decisions.market_inputs(db, market, at=run['known_at'])
        selected = {key: market_inputs[key] for key in before if key in market_inputs}
    subject = payload['subject']
    missing = before.keys() - selected.keys()
    if missing:
        return {**state, 'status': 'NEEDS_REVIEW', 'missing_market_inputs': sorted(missing)}
    if not frozen_display and market_inputs is not None:
        changed = {key for key, value in selected.items() if key.startswith('valuation/')
                   and value.get('thesis_refs') != before[key].get('thesis_refs')}
        if policy['kind'] in ('OPPORTUNITY', 'POSITION'):
            changed.update(decisions.overlay_thesis_valuations(market_inputs, subject, policy).keys() - before.keys())
        if changed:
            # A different economic case needs a fresh choice, even at the same quote.
            return {**state, 'status': 'NEEDS_REVIEW', 'changed_valuation_theses': sorted(changed),
                    **({'reprice_hedge': True} if subject == trading_policy.POSITION_SUBJECT else {})}
    # Keep original bindings for provenance and every execution quote check below.
    changed_inputs = [key for key in before if not _same_market_input(db, key, before[key], selected[key])]
    if not frozen_display and subject == trading_policy.POSITION_SUBJECT and choice in decisions.SHORT_DIRECTIONS | {'EXIT'}:
        unit = result['unit_assessment']
        anchors = {unit[field]['source'] for field in ('basis', 'cycle_basis')}
        if anchors.intersection(changed_inputs):
            return {**state, 'status': 'NEEDS_REVIEW', 'reprice_hedge': True}
    if not frozen_display and market_inputs is not None:
        if policy['kind'] == 'TOPUP' and 'groups' in topup_plan:
            for basket in policy['baskets'].values():
                if decisions.basket_valuations(market_inputs, {'inputs': basket},
                                               risk_funds=policy.get('planning_funds')).keys() - before.keys():
                    return {**state, 'status': 'NEEDS_REVIEW', 'review_basket_entry': True}
        if policy['kind'] == 'MONTHLY':
            new_values = decisions.basket_valuations(market_inputs, policy).keys() - before.keys()
            if new_values:
                return {**state, 'status': 'NEEDS_REVIEW', 'new_product_valuations': sorted(new_values)}
            risks = decisions.monthly_holding_risks(market_inputs, policy)
            new_risks = risks.keys() - decisions.monthly_holding_risks(before, policy).keys()
            eligible = [c for c in state['conditions'] if decisions.applies_to_monthly_risk(c, risks)]
            if len(eligible) != len(state['conditions']):
                return {**state, 'status': 'NEEDS_REVIEW', 'conditions': eligible, 'reassess_holding_conditions': True}
            if new_risks:
                return {**state, 'status': 'NEEDS_REVIEW', 'new_holding_risks': sorted(new_risks)}
        anchor = result.get('case_basis')
        if anchor:
            valuation = market_inputs.get(anchor['source'], {})
            if (valuation.get('assessment') != anchor['quote']
                    or valuation.get('holding_case', {}).get('state') != anchor['state']):
                return {**state, 'status': 'NEEDS_REVIEW', 'reassess_holding_case': anchor['source']}
    standing = policy['kind'] == 'MONTHLY' and choice == 'CONTINUE' and result.get('amount') == policy['budget']
    if (spot and not standing and not result.get('account_constraint') and not frozen_display
            and not decisions.covers_spot_policy(subject, policy, selected, choice=choice, at=run['known_at'])):
        return {**state, 'status': 'NEEDS_REVIEW', 'missing_valuation_binding': True}
    if not frozen_display and policy['kind'] == 'MONTHLY' and choice == 'UNRESOLVED' and state.get('market_changed'):
        weights = set(policy.get('inputs', {}).get('weights', {}))
        available = [key for key, value in market_inputs.items() if key not in before and key.startswith('valuation/')
                     and not weights.isdisjoint(value.get('assets', ())) and value.get('price_implication')]
        if available:
            return {**state, 'status': 'NEEDS_REVIEW', 'available_valuations': available}
    rate = (market_inputs or {}).get('rate_expectation')
    if (not frozen_display and policy['kind'] == 'MONTHLY' and rate and 'rate_expectation' not in before
            and set(policy.get('inputs', {}).get('weights', ())).intersection(rate['assets'])):
        return {**state, 'status': 'NEEDS_REVIEW', 'new_market_input': 'rate_expectation'}
    if (not frozen_display and (result.get('material_risk') or result.get('risk_acceptance'))
            and not result.get('account_constraint') and result['decision'] != 'UNRESOLVED'
            and (result.get('price_basis') or not (result.get('comparison_at_price') or {}).get('gap'))):
        try:
            decisions.monthly_price_bases(selected, payload['result'])
        except ValueError as error:
            return {**state, 'status': 'NEEDS_REVIEW', 'changed_price_basis': str(error)}
    if changed_inputs:
        if policy['kind'] == 'TOPUP':
            return {**state, 'status': 'NEEDS_REVIEW', 'review_basket_entry': True}
        basis = fingerprint(encode(selected))
        if subject == trading_policy.POSITION_SUBJECT:
            return {**state, 'status': 'NEEDS_REVIEW', 'reprice_hedge': True}
        if portfolio is None:
            portfolio = trading_portfolio.current(db)
        plan = portfolio['payload'] if trading_portfolio.effective(portfolio, run['known_at']) else {}
        prior = plan.get('member_reviews', {}).get(subject, {}).get('input_review', {})
        if plan.get('decisions', {}).get(subject) != reference(record) or prior.get('basis') != basis:
            state.update(status='NEEDS_REVIEW', review_basis=basis,
                         changed_market_inputs=changed_inputs)
        else:
            state['input_review'] = prior
    return state


def adopt_personal(db, run, market, scope, inputs=None, /, *, subject, expected_version, policy_basis,
                   market_refs, result, evidence, notification=None, entry_reference=None):
    from . import trading_decisions as decisions
    policy = scope.get(subject)
    if not policy or policy['basis'] != policy_basis:
        raise Conflict('the applicable policy for this decision changed or is unconfirmed')
    opening_price = policy.get('entry_reference')
    if entry_reference != (opening_price['revision'] if opening_price else None):
        raise Conflict('bind the confirmed contract reference independently of account activity')
    stale = _monthly_btc_low_review(db, run, policy, result)
    if stale:
        raise Conflict('Recheck the BTC USD spot low in the monthly risk. Date the older support separately '
                       'from the latest complete UTC day: ' + str(stale['latest']))
    refs = public_evidence(db, evidence, run=run, required=policy['kind'] == 'MONTHLY' or result.get('decision') != 'UNRESOLVED')
    record = decisions.adopt_personal(db, market, inputs, subject=subject, expected_version=expected_version,
                                      policy=policy, result=result,
                                      evidence=refs, run=run, market_refs=market_refs)
    if notification is not None:
        record = {**record, 'notification_status': register_notification(db, record, notification)}
    return record


def portfolio_decision(db, run, release, *, expected_version, market, conclusion, choice, primary, alternatives, interactions,
                       decisions, reuse, compensation, member_reviews=None, spot_discipline=None, cloud_reviews=None,
                       revision=None):
    from . import trading_decisions
    from .trading_delivery import DEFAULT_TOPUP_REASON, reconcile_reverted_updates, reconcile_direction_updates, report_base

    frozen, market_inputs = frozen_market(db, run, with_inputs=True)
    if reference(frozen) != market:
        raise Conflict('the portfolio must use the exact frozen market that was assessed')
    trading_policy.persist_agreement(db, run)
    account_ref = trading_accounts.run_reference(db, run)
    snapshots = {}
    scope, policy_status = run_policies(db, run, release, account_ref=account_ref, snapshots=snapshots)
    protection = hedge_context(db, run, scope, policy_status, frozen, market_inputs)
    if protection.get('policy') and protection['review']['status'] not in {'CURRENT', 'UNRESOLVED'}:
        raise Conflict('先按同一冻结市场和签名账户完成独立保护复核，再按当前工作表采用组合')
    scope, policy_status = allocation_scope(scope, policy_status)
    previous = trading_portfolio.current(db)
    if isinstance(expected_version, str):
        from .business_versions import resolve
        expected_version = resolve(db, 'PLAN', trading_portfolio.OBJECT_ID, expected_version)
    if expected_version != (previous['version'] if previous else 0):
        raise Conflict('the portfolio decision changed before submission')
    if issue := trading_portfolio.revision_issue(previous and previous.get('source_ref') == run['ref'], revision):
        raise Conflict(issue)
    try:
        target = destination(db)
    except Conflict:
        target = None
    if not account_ref and isinstance(spot_discipline, dict) and spot_discipline.get('withdrawn_impacts'):
        raise Conflict('缺本轮账户绑定时不能撤销原持有条件')
    if account_ref and spot_discipline:
        shown = report_base(db, target) if target else None
        basis = trading_portfolio.comparison_basis(previous, shown, scope, run)
        if issue := trading_portfolio.release_impact_issue(basis, spot_discipline):
            raise Conflict(issue)
    assessed = trading_portfolio.assessment(frozen, scope, conclusion, primary, alternatives, interactions, compensation)
    if revision is not None:
        assessed['revision'] = {**revision, 'previous': reference(previous)}
    if protection.get('current'):
        assessed['protection_review'] = {'decision': protection['current'], 'status': protection['review']['status']}
    trading_portfolio.check_proposal(assessed, choice, scope, spot=spot_discipline)
    # Monthly and top-up decisions use the same group name. Keep every
    # authored reason distinct, regardless of submission order.
    passages = {}
    for index, entry in enumerate(decisions or ()):
        result = entry.get('result') if isinstance(entry, dict) else None
        if not isinstance(result, dict):
            continue
        path = f'decisions[{index}].result'
        passages[path + '.reason'] = result.get('reason')
        topup = result.get('topup')
        if not isinstance(topup, dict) or not isinstance(topup.get('groups'), dict):
            continue
        for key, row in topup['groups'].items():
            if isinstance(row, dict):
                for field in ('gap', 'reason'):
                    passages[f'{path}.topup.groups.{key}.{field}'] = row.get(field)
    if issue := trading_decisions.interim_issue(passages):
        raise ValueError(issue)
    differences = trading_portfolio.cloud_reviews(previous, cloud_reviews, run, db=db)
    if differences:
        assessed['cloud_reviews'] = differences
    if closed := trading_portfolio.closed_review_sources(previous, differences):
        assessed['closed_review_sources'] = closed
    submitted = {proposal['subject']: proposal for proposal in decisions}
    if (len(submitted) != len(decisions) or submitted.keys() & reuse.keys()
            or submitted.keys() | reuse.keys() != scope.keys()):
        raise ValueError('supply each applicable portfolio decision once, as a new choice or an exact reuse')

    previous_payload = previous['payload'] if trading_portfolio.effective(previous, run['known_at']) else {}
    # A new method retires conclusions, not the fact of a prior arrangement.
    last_plan = (previous or {}).get('payload', {})
    former = previous_payload.get('decisions', {})
    prior_refs = {**last_plan.get('unavailable_members', {}), **last_plan.get('decisions', {})}
    ended = set(policy_status['ended'])
    if not scope:
        # Missing sources do not establish that the last adopted scope ended.
        known = ended | policy_status['unavailable'].keys()
        previously_empty = bool(previous and not prior_refs and policy_status['state'] == 'CURRENT')
        if not ended or not prior_refs.keys() <= known or not (prior_refs.keys() & ended or previously_empty):
            raise Conflict('an empty portfolio needs a confirmed end to its previously adopted scope')
    records = {}
    reviews = {} if member_reviews is None else member_reviews
    trading_decisions.require_economic_reason([conclusion, choice, primary, alternatives, interactions, compensation, reviews],
                                              measured=any(p.get('account_view') for p in scope.values()))
    input_reviews = {}
    holdings = portfolio_holdings(db, account_ref, run=run, snapshots=snapshots)
    if holdings.get('risk_account'):
        assessed['account_statement'] = trading_accounts.account_statement(holdings['risk_account']['cost_account'])
    holdings['market_end'] = frozen['payload']['result']['valid_until']
    trading_portfolio.check_member_inputs(db, scope, submitted, market_inputs, prior_refs, member_reviews,
                                          spot=spot_discipline, view=holdings, at=run['known_at'])
    from .trading_comparison import release_depth
    snapshot = material(db, run) if account_ref else {}
    _bind_fund_asks(db, run, snapshot, market, account_ref, scope, market_inputs)
    for name, candidate in scope.items():
        pair = _monthly_pair(candidate, snapshot, market, account_ref, run['known_at'])
        if pair:
            scope[name] = {**candidate, 'price_windows':pair}
    studies = release_depth(db, run, snapshot, holdings, selected=market_inputs) if account_ref else {}
    discipline = trading_portfolio.holding_discipline(spot_discipline, holdings, market_inputs, scope,
                                                     at=run['known_at'], db=db, run=run, release_tests=studies)
    assessed['spot_discipline'] = {**discipline, 'snapshot': account_ref, 'basis': holdings.get('basis'),
                                  'risk_basis': holding_risk_basis(holdings, market_inputs, run['known_at'])}
    # Do not merge a conditional illustration into sale capacity, a user
    # action or the live holding basis used to trigger fresh decisions.
    if studies:
        assessed['spot_discipline']['release_tests'] = studies
    from . import trading_quality
    prior_review = trading_quality.review_input(db, previous)
    if 'basket-topup' in reuse and prior_review.get('decision_review'):
        from . import trading_proportional
        screens = trading_proportional.entry_screens(scope['basket-topup'], market_inputs, run['known_at'])
        changes = trading_quality.changed_fee_orders(prior_review, screens)
        for key, check in prior_review['decision_review'].items():
            if key.startswith('topup/') and (check.get('fee_scope_correction') or check.get('pressure_review') or
                    (not (check.get('event_at') and millis(check['event_at']) > millis(run['known_at'])) and
                     trading_quality.joint_review(check, screens.get(key.split('/', 1)[1])))):
                changes[key] = True
        if changes:
            raise Conflict('需复核首批打平条件、费用、联动承压或现金排序。重比受影响的额外投入与等待，勿直接沿用：'
                           + '、'.join(key.split('/', 1)[1] for key in changes))
    for subject, ref in reuse.items():
        record = trading_decisions.current_decision(db, subject)
        if not record or reference(record) != ref or former.get(subject) != ref:
            raise Conflict('reuse must refer to a current decision previously assessed in the portfolio')
        state = personal_state(db, record, scope[subject], run, market_inputs=market_inputs, portfolio=previous)
        review = reviews.get(subject, {})
        if review.get('review_basis') != state.get('review_basis'):
            raise Conflict('read and review the current scoped inputs before reusing ' + subject)
        if state.get('review_basis') and review.get('relation') in {'CONTINUE', 'READY'}:
            reason = plain(review.get('reason'), 'why the revised evidence supports this same arrangement')
            input_reviews[subject] = {'basis': state['review_basis'], 'market': market, 'reason': reason,
                                      'reviewed_at': run['known_at']}
        elif state['status'] not in {'CURRENT', 'UNRESOLVED'}:
            raise Conflict('reassess the affected decision before reusing it: ' + subject)
        elif state.get('input_review'):
            input_reviews[subject] = state['input_review']
        records[subject] = record
    for subject, proposal in submitted.items():
        if scope[subject]['kind'] == 'TOPUP':
            proposal = {'notification': {'reason': DEFAULT_TOPUP_REASON}, **proposal}
        if previous and subject not in prior_refs and scope[subject]['kind'] == 'MONTHLY':
            proposal = {'notification': {'reason': '本期新增一组已确认的月度配置。'}, **proposal}
        records[subject] = adopt_personal(db, run, frozen, scope, market_inputs, **proposal)
    for subject, record in records.items():
        if record['payload']['policy']['kind'] == 'TOPUP':
            plan = record['payload']['result']['topup']
            linked = {edge['depends_on'] for edge in interactions if edge['subject'] == subject}
            buying = {key for key, group in plan.get('groups', {}).items() if group['decision'] == 'BUY'}
            if plan.get('watch'):
                buying.add(plan['watch']['basket'])
            if buying - linked:
                raise ValueError('link each recommended basket to its scheduled allocation')
    # All stablecoin baskets draw on the same dated cash; settlement labels stay on the orders.
    totals = {}
    stable_funds = None
    extra_plan = Decimal(0)
    for subject, record in records.items():
        if scope[subject]['kind'] == 'TOPUP':
            plan = record['payload']['result']['topup']
            selected_topups = [v for v in plan['groups'].values() if v['decision'] == 'BUY']
            if any(row.get('reserve_until') and millis(row['reserve_until']) <= millis(run['known_at'])
                   for row in selected_topups):
                raise Conflict('reassess an expired recommendation before reusing the portfolio')
            total = sum((Decimal(v['amount']) for v in selected_topups), Decimal(0))
            if total != Decimal(plan['planned'][trading_accounts.STABLE_POOL]):
                raise Conflict('the supplemental budget must equal the selected baskets')
            extra_plan += total
        if scope[subject]['kind'] != 'MONTHLY':
            continue
        policy, monthly = scope[subject], record['payload']['result']
        unit = policy['currency']
        if unit in trading_accounts.STABLECOINS:
            unit = trading_accounts.STABLE_POOL
            stable_funds = (policy.get('account_view') or {}).get('planning_funds')
        key = (monthly.get('planned_date', monthly.get('month')), unit)
        totals.setdefault(key, []).append((subject, policy, monthly))
    timeline = {}
    if account_ref and any(scope[s]['kind'] == 'TOPUP' and records[s]['payload']['result']['decision'] == 'BUY'
                           for s in submitted):
        # Only a new purchase needs the latest ledger in addition to this run's bound account.
        account = trading_accounts.snapshot(db, account_ref, snapshots=snapshots)
        pinned = account.get('web_snapshot')
        if pinned:
            current_web = Entities(db).get('FACT_PROJECTION', binance_ledger.OWNER)
            if not current_web or reference(current_web) != pinned:
                raise Conflict('a new funding observation requires a fresh review before reserving cash')
    if stable_funds:
        from .trading_topup import cash_forecast
        pool = stable_funds['pool']
        # Compare the simultaneous plan to dated principal. Payment capability
        # today remains visible without vetoing an otherwise supported plan.
        held = Decimal(pool['outstanding']) + extra_plan
        forecasts = cash_forecast(stable_funds, held, Decimal(0), run['known_at'], planning=True)
        timeline = {row['date']: row for row in forecasts or ()}
        assessed['cash_pool'] = {**pool, 'planned_topups': trading_accounts.number(extra_plan),
                                 'snapshot': account_ref, 'ledger': stable_funds.get('ledger'),
                                 'sources': stable_funds['cash_sources']}
    saved = Decimal(0)
    for (day, unit), group in sorted(totals.items()):
        if unit == trading_accounts.STABLE_POOL:
            row = timeline.get(day)
            selected = [(s, p, c) for s, p, c in group if c.get('amount') is not None]
            recommended = sum((Decimal(c['amount']) for _, _, c in selected), Decimal(0))
            capacity = (max(Decimal(0), Decimal(row['contribution']) + Decimal(row['balance']) + saved)
                        if row else None)
            if recommended and (capacity is None or recommended > capacity):
                if capacity is not None and stable_funds['pool']['planning_complete'] and not stable_funds['pool'].get('hold_gaps'):
                    raise Conflict('the combined scheduled amounts exceed the observed shared cash at ' + day)
                raise Conflict('the combined amounts exceed supported planning principal at ' + day +
                               '. Compare a smaller plan or identify the missing capital source')
            if row:
                saved += sum(Decimal(p['budget']) - Decimal(c['amount']) for _, p, c in selected)
            continue
        recommended = sum((Decimal(c['amount']) for _, _, c in group if c.get('amount') is not None), Decimal(0))
        funds = (group[0][1].get('account_view') or {}).get('planning_funds') or {}
        eligible = (funds.get('eligible') or {}).get(unit)
        if recommended and (eligible is None or Decimal(eligible) < recommended):
            raise Conflict('scheduled contributions require verified funds in ' + unit)
    trading_decisions.check_joint_reason(conclusion, records, scenarios=trading_portfolio.scenario_effects(assessed))
    from .trading_topup import check_joint_sizing
    assessed['choice'] = trading_portfolio.joint_choice(conclusion, choice, records, assessed)
    assessed['spot_discipline']['open_questions'] = trading_portfolio.holding_questions(
        discipline, holdings, market_inputs, frozen['payload']['result']['valid_until'],
        at=run['known_at'], scope=scope, members=assessed['choice']['members'])
    check_joint_sizing(' '.join([conclusion, *(choice[k] for k in trading_portfolio.CHOICE_FIELDS)]), records)
    changed = trading_portfolio.changed_inputs(db, previous if previous_payload else None, records, interactions=interactions)
    affected = reuse.keys() & changed.keys()
    if affected:
        detail = ', '.join(f'{subject} ({", ".join(changed[subject])})' for subject in sorted(affected))
        raise Conflict('reassess decisions whose linked portfolio inputs changed: ' + detail)
    compared = trading_portfolio.compare_members(db, prior_refs, records, reuse, reviews)
    independent = material(db, run).get('independent_condition_reviews', [])
    for subject, row in compared.items():
        if not independent or subject not in submitted or scope[subject]['kind'] != 'MONTHLY' or not row.get('previous'):
            continue
        if (row.get('relation') not in ('CONTINUE', 'REPRICE') and
                not (row.get('alternative_changes') and row['current_choice'] == row['previous_choice'])):
            continue
        prior = trading_decisions._bound_record(Entities(db), row['previous'])
        applied = trading_decisions.apply_monthly_checks(db, prior, records[subject], run, independent)
        if applied:
            row['applied_public_reviews'] = applied
    for subject, input_review in input_reviews.items():
        compared[subject]['input_review'] = input_review
    for edge in interactions:
        subject, source = edge['subject'], edge['depends_on']
        if (subject in reuse and compared[source].get('relation') in ('NEW', 'REVISE', 'REPRICE', 'ADDITIONAL')
                and compared[subject].get('relation') not in ('CONTINUE', 'READY')):
            raise Conflict('explain the continued choice or reassess it after its linked arrangement changed: ' + subject)
    unavailable = {subject: ref for subject, ref in prior_refs.items() if subject not in scope and subject not in ended
                   and subject != trading_policy.POSITION_SUBJECT}
    previous_reviews = previous_payload.get('member_reviews', {})
    compared.update({subject: previous_reviews[subject] for subject in unavailable if subject in previous_reviews})
    members = {subject: record['payload'] for subject, record in records.items()}
    observations = trading_quality.conflict_evidence(market_inputs, holdings, run['known_at'])
    findings = trading_quality.issues(assessed, members, at=run['known_at'], observations=observations)
    findings.extend(trading_quality.pressure_issues(members))
    if findings:
        raise Conflict('。'.join(findings))
    assessed['decision_review'] = trading_quality.follow_up(
        assessed, members, prior_review, market_inputs, holdings,
        run['known_at'], observations=observations)
    assessed.update(member_reviews=compared, policy_status=policy_status, unavailable_members=unavailable)
    trading_portfolio.check_revision_change(previous, frozen, records, assessed)
    portfolio = trading_portfolio.save(db, market=frozen, records=records, assessed=assessed,
                                      run=run, expected_version=expected_version)
    trading_portfolio.resolve_public_changes(db, portfolio, records, reviews, run)
    if target:
        # Recover any prior, confirmed same-run repricing before the author
        # sees stale obligations in the next personal feedback worksheet.
        reconcile_direction_updates(db, target, run['known_at'])
        reconcile_reverted_updates(db, target, portfolio=portfolio)
    from . import trading_brief
    baseline = {s: {**policy, **trading_decisions.contribution_schedule(
                    policy, run['known_at'], records[s], run_ref=run['ref'])}
                if policy['kind'] == 'MONTHLY' else policy for s, policy in scope.items()}
    account = trading_accounts.snapshot(db, account_ref, snapshots=snapshots)
    trading_brief.save(db, material(db, run), personal=True, policies=baseline, market=market_inputs,
                       account={**account, 'reference': account_ref} if account_ref else None)
    notices = {s: r['notification_status'] for s, r in records.items() if 'notification_status' in r}
    return {**portfolio, 'notification_status': notices} if notices else portfolio


def research_records(db, scope, *, at=None):
    owners = Entities(db)
    records, cursor = [], None
    while True:
        page = owners.list(scope=scope, kind='RESEARCH', active=True, after=cursor)
        for row in page['objects']:
            if not row['object_id'].startswith('trading/'):
                continue
            record = owners.get('RESEARCH', row['object_id'], as_of=at)
            if record and at and record['recorded_ms'] > millis(at):
                # A result may have been registered after the sealed judgement even with earlier data.
                from .entities import key
                revision = db.one('SELECT version FROM entity_versions WHERE entity_key=%s AND known_ms<=%s '
                                  'AND recorded_ms<=%s ORDER BY known_ms DESC,version DESC LIMIT 1',
                                  (key('RESEARCH', row['object_id']), millis(at), millis(at)))
                record = owners.get('RESEARCH', row['object_id'], version=revision['version']) if revision else None
            if record and owners.available(record):
                records.append(record)
        cursor = page['next']
        if not cursor:
            return records


def _research_assets(payload):
    # Historical questions identified one product by subject. Never infer a token from its issuer's name.
    return set(payload.get('assets') or [payload['subject']])


def _unresearched(name, value, records, inputs):
    """An unresolved holding driver can itself be the reason to investigate."""
    if (not value.get('holding_value_gap') or value.get('holding_estimate') or value.get('holding_bounds')
            or (value.get('holding_case') or {}).get('state') == 'IMPAIRED'):
        return []
    uncovered = set(value.get('assets', [name]))
    for row in records:
        if row['scope'] == 'PUBLIC' and row['object_id'].startswith('trading/research/'):
            uncovered.difference_update(_research_assets(row['payload']))
    return sorted(uncovered)


def check_unresearched_gaps(previous, proposed, records, inputs):
    """Do not silently copy an unresolved valuation while leaving its evidence unused and its question unowned."""
    missing = set()
    for name, value in previous.items():
        assets = _unresearched(name, value, records, inputs)
        if not assets:
            continue
        for key, candidate in proposed.items():
            if not isinstance(candidate, dict) or not candidate.get('holding_value_gap') or candidate.get('holding_bounds'):
                continue
            overlap = set(assets).intersection(candidate.get('assets', [key]))
            case = candidate.get('holding_case') or {}
            if not overlap or case.get('state') == 'IMPAIRED':
                continue
            # A primary assessment can address the question directly. A new market quote in the
            # general evidence list or an edit to the wording of the gap alone does not do so.
            before = value.get('holding_case') or {}
            if (candidate.get('value_drivers') or {}).get('test') and (
                    candidate['value_drivers'].get('gaps') or candidate['value_drivers'].get('cases')):
                continue  # Validated at adoption against the actual operating evidence.
            if (case.get('observation') and case['observation'] != before.get('observation')
                    and case.get('transmission') != before.get('transmission')):
                continue
            missing.update(overlap)
    if missing:
        raise Conflict('Unassessed holding evidence for ' + ', '.join(sorted(missing))
                       + '. Read trading.public.review.valuation_questions and holding_inputs. Compare the actual '
                       'observation and economic transmission in holding_case. Supply only supported values or bounds. '
                       'If the material gap remains, open its exact PUBLIC question with trading.research and the '
                       'original public evidence before freezing. Pending work permits independent decisions.')


def valuation_questions(valuations, review, records, inputs):
    """Connect each open economic question to its evidence and existing work before opening another request."""
    missing = review.get('holding_values_to_assess', {})
    risk = review.get('holding_risk_values_to_assess', {})
    questions = {}
    for name in sorted(missing.keys() | risk.keys()):
        value = valuations[name]
        assets = [risk[name]['asset']] if name in risk else value.get('assets', [name])
        work = []
        for row in records:
            payload = row['payload']
            if (row['scope'] != 'PUBLIC' or not row['object_id'].startswith('trading/research/')
                    or not _research_assets(payload).intersection(assets)):
                continue
            ref = reference(row)
            cited = {'type': 'ENTITY', **ref} in value.get('evidence', ())
            compared = next((item['assessed_at'] for item in review.get('valuation_research_already_compared', ())
                             if item['evidence'] == {'type': 'ENTITY', **ref} and name in item['valuations']), None)
            work.append({'request': ref, 'subject': payload['subject'], 'question': payload['question'],
                         **({'compared_on_reuse': compared} if compared else {}),
                         'assets': sorted(_research_assets(payload).intersection(assets)),
                         'completed': bool(payload.get('result')), 'known_ms': row['known_ms'],
                         'recorded_ms': row['recorded_ms'], 'cited_in_valuation': cited})
        kind = ('OPEN_RISK_UNPRICED' if name in risk else
                'EXPIRED' if value.get('holding_estimate') else 'MISSING_VALUE')
        questions[name] = {'assets': assets, 'condition_ids': value.get('condition_ids', []),
                           'gap': missing.get(name) if name in missing else 'OPEN_RISK', 'gap_kind': kind,
                           'by_asset': {a: ('CONTINUE_REQUEST' if any(not w['completed'] and a in w['assets'] for w in work)
                                            else 'COMPARE_RESULT' if any(not (w['cited_in_valuation'] or w.get('compared_on_reuse'))
                                                                         and a in w['assets'] for w in work)
                                            else 'RECHECK_ASSUMPTIONS' if any(a in w['assets'] for w in work)
                                            else 'CHECK_EVIDENCE') for a in assets},
                           'countercase': value['holding_case'].get('countercase'),
                           'available_inputs': {a: sorted(inputs.get(a, {})) for a in assets},
                           'research': work}
        if progress := (value.get('value_drivers') or {}).get('progress'):
            questions[name]['operating_review'] = progress
        unassessed = _unresearched(name, value, records, inputs)
        if unassessed:
            questions[name]['unresearched_assets'] = unassessed
    return questions


def valuation_research(records, current, at, result=None, *, db=None):
    """Match newly received public findings to the product actually valued, including its original conditions."""
    previous = current['payload']['result'].get('valuations', {}) if current else {}
    proposed = previous if result is None else result.get('valuations') or {}
    if not isinstance(proposed, dict):
        raise ValueError('supply product valuations by name')
    # A result committed after the preceding knowledge cutoff but before its transaction
    # committed could not have been compared then. Include it on the next independent read.
    since = min(current.get('known_ms', current['recorded_ms']), current['recorded_ms']) if current else -1
    cutoff = millis(at)
    comparisons = []
    for row in records:
        payload = row['payload']
        if (row['scope'] != 'PUBLIC' or not row['object_id'].startswith('trading/research/')
                or not payload.get('result') or not since < row['recorded_ms'] <= cutoff or row['known_ms'] > cutoff):
            continue
        subject = payload['subject']
        products = _research_assets(payload)
        prior = [v for name, v in previous.items() if products.intersection(v.get('assets', [name]))]
        affected = [name for name, v in proposed.items()
                    if isinstance(v, dict) and isinstance(v.get('assets', [name]), list)
                    and products.intersection(v.get('assets', [name]))]
        if prior or affected:
            comparisons.append({'subject': subject, 'assets': sorted(products), 'question': payload['question'],
                                'evidence': {'type': 'ENTITY', **reference(row)},
                                'condition_ids': sorted({k for v in prior for k in v.get('condition_ids', [])}),
                                'valuations': affected, 'conclusion': payload['result']['conclusion']})
    return comparisons


def _research_key(bound, evidence):
    return 'trading.research.comparison.' + identity(bound, evidence)


def _research_basis(current, state, item, at):
    from .trading_entry import expired_value
    values = current['payload']['result']['valuations']
    deadlines = {name: {field: expired_value(values[name][field], at)
                        for field in ('holding_estimate', 'holding_bounds') if values[name].get(field)}
                 for name in item['valuations']}
    checks = [{k: c.get(k) for k in ('id', 'origin', 'review_ref', 'pending', 'next_review_at', 'due',
                                      'observation_end', 'close_at', 'observation_closed')}
              for c in state['conditions'] if not c.get('from_prior_version') and c['id'] in item['condition_ids']]
    return {'evidence': item['evidence'], 'assets': item['assets'], 'valuations': item['valuations'],
            'condition_ids': item['condition_ids'], 'conditions': checks, 'expired': deadlines}


def _research_to_compare(db, current, at, received, state):
    """The lookup points at the original public assessment, never at a private account or a mutable 'done' flag."""
    pending, compared = [], []
    for item in received:
        bound = reference(current)
        pointer = db.metadata(_research_key(bound, item['evidence'])) or {}
        original = (db.metadata(material_key(pointer['run'])) or {}) if pointer.get('run') else {}
        review = original.get('market_review', {})
        if (state['status'] == 'CURRENT' and original.get('market_binding') == bound and review.get('mode') == 'REUSE'
                and review.get('public_market') == bound and review.get('reason') and review.get('assessed_at')
                and millis(review['assessed_at']) <= millis(at) and item['evidence'] in review.get('evidence', ())
                and _research_basis(current, state, item, at) in review.get('research_comparisons', ())):
            compared.append({**item, 'assessed_at': review['assessed_at'], 'reason': review['reason']})
        else:
            pending.append(item)
    return pending, compared


def require_valuation_research(db, completed, result, refs):
    from .business_versions import display
    missing = []
    for item in completed:
        ref = item['evidence']
        if ref not in refs or (result is not None and any(
                ref not in (result['valuations'][name].get('evidence') or []) for name in item['valuations'])):
            missing.append(item['subject'] + ' ' + display(db, ref['kind'], ref['object_id'], ref['version']))
    if missing:
        raise Conflict('before freezing, compare completed public research for ' + ', '.join(missing)
                       + ' with the original conditions. Read trading.public and trading.research_result, '
                       'cite the exact RESEARCH entity in evidence and each affected valuation, and review '
                       'changed judgements with condition_reviews. For reuse explain why the result still holds.')


def research(db, run, *, scope, subject, question, evidence, expected_version, window, outcome=None, assets=None):
    material(db, run)
    if scope == 'PERSONAL':
        frozen_market(db, run)
    if scope not in ('PUBLIC', 'PERSONAL'):
        raise ValueError('research scope must match the actual question')
    topic = [scope, plain(subject, 'research subject'), plain(question, 'question')]
    if assets is not None:
        if (scope != 'PUBLIC' or not isinstance(assets, list) or not assets
                or any(not isinstance(a, str) or not a.strip() or a != a.strip() for a in assets)
                or len(set(assets)) != len(assets)):
            raise ValueError('bind public research to distinct exact public product identifiers')
        assets = sorted(assets)
        if assets != [subject]:
            topic.append(assets)
        else:
            assets = None
    if not isinstance(window, dict) or set(window) != {'review_at','observation_end','close_at','valid_until','impact'}:
        raise ValueError('bind the investment decision affected and the four research clocks')
    beginning, end, close, valid = (millis(window[key]) for key in
                                    ('review_at','observation_end','close_at','valid_until'))
    known = millis(run['known_at'])
    plain(window['impact'], 'which live investment choice would change')
    if beginning >= close or end > close or min(valid, close) <= known:
        raise Conflict('a research question requires a real remaining opportunity to change a current decision')
    topic.append(window)
    issue = 'trading/research/' + identity(*topic)
    refs = sorted(public_evidence(db, evidence, run=run), key=encode)
    entities = Entities(db)
    previous = entities.get('RESEARCH', issue)
    input_digest = 'sha256:' + identity(*topic, refs)
    if previous and outcome is None and scope == 'PUBLIC' and previous['payload']['input_digest'] != input_digest:
        originals = [r for r in previous['dependencies'] if r.get('relation') != 'COMPLETED_RESEARCH']
        if _same_evidence(db, originals, refs):
            return previous
    if previous and previous['payload']['input_digest'] == input_digest:
        # Preserve an existing spelling and order when replaying an unchanged question.
        assets = previous['payload'].get('assets')
        if sorted(previous['dependencies'], key=encode) == refs:
            refs = previous['dependencies']
    claim_scope = ('btc/market/' if scope == 'PUBLIC' else 'btc/portfolio/') + issue.rsplit('/', 1)[-1]
    phase = 'PUBLIC' if scope == 'PUBLIC' else 'PORTFOLIO'
    if outcome is not None and (not isinstance(outcome, dict) or not outcome.get('conclusion')
                                or not outcome.get('claim_id') or not outcome.get('result_ref')
                                or not outcome.get('body')):
        raise ValueError('research completion requires the actual original native result')
    if outcome is not None:
        claims = deep_gate.status(db)['claims']
        claim = claims.get(outcome['claim_id'])
        retained = (previous['payload'].get('result') or {}) if previous else {}
        if (not claim or claim.get('issue_id') != issue or claim.get('state') != 'COMPLETE'
                or claim.get('input_digest') != input_digest or claim.get('phase') != phase
                or claim.get('scope') != claim_scope or not previous
                or previous['payload']['input_digest'] != input_digest
                or claim.get('result_ref') != outcome['result_ref']
                or outcome['origin_run'] != retained.get('origin_run', previous['source_ref'])):
            raise Conflict('original research call has no completed bound result')
        if outcome.get('author_run') and not retained:
            author = _registered_run(db, run['ref'])
            if (outcome['author_run'] != run['ref'] or author.get('run_id') != run['ref']
                    or author.get('status') != 'ACTIVE' or author.get('commit') != run['method_version']
                    or outcome.get('native_parent') not in {v['thread_id'] for v in author.get('native_contexts', [])}
                    or millis(outcome['started_at']) < max(millis(author['started_at']), previous['recorded_ms'])):
                raise Conflict('confirm the active author and the original pending research before accepting a handoff')
        raw = outcome['body'].encode()
        if ('sha256:' + fingerprint(raw) != outcome['result_ref']
                or not claim['claimed_at_ms'] <= millis(outcome['started_at']) <= millis(outcome['completed_at'])
                <= millis(run['known_at'])):
            raise Conflict('the research evidence differs from the original actual completed turn')
        outcome = {k: v for k, v in outcome.items() if k != 'body'}
        outcome['artifact_digest'] = db.put_blob(raw)
        refs = [*refs, {'type': 'BLOB', 'digest': outcome['artifact_digest'], 'relation': 'COMPLETED_RESEARCH'}]
    elif previous and previous['payload']['input_digest'] != input_digest:
        held = deep_gate.status(db)['claims'].values()
        if any(item.get('issue_id') == issue and item['state'] in {'CLAIMED', 'UNKNOWN'} for item in held):
            raise Conflict('resolve the original research attempt before changing its actual inputs')
    if previous and previous['payload']['input_digest'] == input_digest:
        if outcome is None or outcome == previous['payload'].get('result'):
            return previous
        if previous['payload'].get('result') is not None:
            raise Conflict('retained independent result must preserve its original evidence')
    entities.put({'kind': 'RESEARCH', 'object_id': issue, 'scope': scope,
                  'active': True, 'review_at': None if outcome else window['review_at'],
                  'valid_until': window['valid_until'] if outcome or valid < close else window['close_at'],
                  'payload': {'question': question, 'subject': subject, 'window': window,
                  **({'assets': assets} if assets is not None else {}),
                  'input_digest': input_digest, 'claim_scope': claim_scope, 'phase': phase,
                  'result': outcome}, 'dependencies': refs, 'observed_at': run['known_at'],
                  'known_at': run['known_at'], 'source_ref': run['ref'], 'method_version': run['method_version'],
                  'change_reason': 'research result received' if outcome else 'open decision question'},
                 expected_version=expected_version)
    return entities.get('RESEARCH', issue)


def _finishing_review(db, run, snapshot, record, condition_id, outcome, notification, updates):
    """An overlapping run may settle its original window without taking over the successor's decisions."""
    bound = _assessment_binding(snapshot)
    plan = record['payload']
    account = snapshot.get('account_snapshot')
    if (not bound or not account or record['source_ref'] != run['ref'] or plan.get('market') != bound
            or (plan.get('account_basis') or {}).get('snapshot') != account or notification is not None
            or updates.get('impact', 'KEEP') != 'KEEP' or updates.get('also_due') is not None
            or updates.get('next_review_at') is not None or outcome in ('UNKNOWN', 'PARTIAL')):
        return False
    current = trading_decisions.current_market(db, MARKET)
    if not current or current['version'] <= bound['version']:
        return False
    if outcome == 'MEASURED':
        # record_review verifies the original benchmark, receipt, evidence and measurement clock.
        return True
    end = plan['result'].get('valid_until')
    if not end or millis(end) > millis(run['known_at']):
        return False
    latest = Entities(db).get(record['kind'], record['object_id'])
    if not latest or reference(latest) != reference(record):
        return False
    detail = trading_decisions.condition_detail(db, target=reference(record), condition_id=condition_id,
                                                scope='PERSONAL', at=run['known_at'], run_ref=run['ref'])
    return detail['condition']['due']


def review(db, run, *, target, condition_id, outcome, explanation, evidence, notification=None, **updates):
    from . import trading_decisions as decisions
    if notification is not None and (outcome == 'MEASURED' or updates.get('also_due') is not None):
        raise ValueError('keep economic notifications separate from return measurements and repeated reminders')
    snapshot = material(db, run)
    record = decisions.review_target(Entities(db), target, outcome, updates.get('benchmark_comparison'))
    if record['scope'] == 'PERSONAL':
        if not _finishing_review(db, run, snapshot, record, condition_id, outcome, notification, updates):
            frozen_market(db, run)
        if outcome != 'MEASURED' and not decisions.assessment_gap(record['payload']):
            decisions.require_economic_reason(explanation, measured=bool(record['payload'].get('account_basis')))
    if notification is not None:
        change = notification.get('change') if isinstance(notification, dict) else None
        if (record['scope'] != 'PERSONAL' or decisions.assessment_gap(record['payload'])
                or outcome == 'UNKNOWN' or not isinstance(change, dict)
                or change.get('impact') not in {'PLAN', 'RISK', 'VALUE'}):
            raise ValueError('notify a verified economic change on a current policy recommendation')
    checked = decisions.record_review(db, target=target, condition_id=condition_id, outcome=outcome,
                                     explanation=explanation, evidence=public_evidence(db, evidence, run=run, required=outcome != 'UNKNOWN'),
                                     run=run, **updates)
    if outcome != 'MEASURED' and record['kind'] == 'PLAN' and record['payload'].get('subject') == trading_policy.POSITION_SUBJECT:
        from .trading_hedge import reconcile_trade_reviews
        amended = reconcile_trade_reviews(db, run, record)
        if amended:
            checked = {**checked, 'corrected_reviews': amended}
    if record['scope'] == 'PUBLIC' and not snapshot.get('market_binding'):
        checks = snapshot.get('independent_condition_reviews', [])
        ref = reference(checked)
        if ref not in checks:
            db.metadata(material_key(run['ref']), {**snapshot, 'independent_condition_reviews': [*checks, ref]}, write=True)
    if notification is not None:
        active = trading_portfolio.current(db)
        if (not trading_portfolio.effective(active, run['known_at'])
                or active['payload']['decisions'].get(record['payload']['subject']) != target):
            return {**checked, 'notification_status': 'REVIEW_ONLY'}
        transition = checked
        while transition['version'] > 1:
            previous = Entities(db).adjacent('REVIEW', checked['object_id'], transition['version'])
            if not previous or previous['payload']['outcome'] != outcome:
                break
            transition = previous
        notice = register_notification(db, record, notification, condition_review=checked,
                                       trigger_ref=transition['digest'])
        return {**checked, 'notification_status': notice}
    return checked


def _collector_release(db):
    root = Path(db.settings['release_root']).resolve()
    release = (root.parent / 'current').resolve()
    if release.parent != root or not re.fullmatch('[a-f0-9]{40}', release.name):
        raise Conflict('unknown release of the local Binance collector')
    return release


def _active_pairs(db, release, ledger):
    from .binance_costs import products
    at = stamp()
    scope = policies(db, release, at=at)[0]
    return trading_accounts.spot_fees_refresh({}, scope, products(ledger), at)['pairs']


def import_local_futures(db, params):
    if 'mode' in params and (params['mode'] != 'ON_DEMAND' or 'run_ref' in params):
        raise Conflict('an on-demand account query cannot be bound to a trading run')
    if 'run_ref' in params:
        run, release = run_record(db, params['run_ref'])
        frozen_market(db, run)
        initial = material(db, run)
        if initial.get('account_snapshot'):
            raise Conflict('this account snapshot is already pinned')
        binding = fingerprint(run['ref'].encode())
        earliest = millis(initial['market_review']['assessed_at'])
    else:
        # Enrollment and explicit standalone reads cannot change a pinned snapshot.
        release = _collector_release(db)
        binding, earliest = params.get('mode', 'SETUP'), 0
    def resolve_local(body, previous, collector):
        from .binance_portfolio import fee_pairs, history_request, reader_release, recent_pair
        pairs = fee_pairs(body)
        history, days = history_request(body)
        recent = recent_pair(body)
        requested = [recent] if recent else history
        if binding == 'ON_DEMAND' and requested:
            if pairs or not previous or not set(requested) <= set(_active_pairs(db, release, previous)):
                raise Conflict('standalone history is limited to currently tracked spot pairs')
        elif pairs or requested:
            if 'run_ref' not in params or not previous:
                raise Conflict('spot commission checks require a trading run')
            from .binance_costs import products
            # Check eligibility, not whether a simultaneous update has since filled the gap.
            scope = run_policies(db, run, release)[0]
            eligible = set(trading_accounts.spot_fees_refresh({}, scope, products(previous), run['known_at'])['pairs'])
            fee_scope = eligible.copy()
            if set(pairs) - eligible:
                snapshot = Entities(db).get('FACT_PROJECTION', trading_accounts.OWNER, as_of=run['known_at'])
                sale_pairs = trading_accounts.sale_fee_pairs(snapshot, products(previous), run['known_at'])
                fee_scope.update('_'.join(pair) for pair in sale_pairs)
                conversion = _conversion_pair(db, snapshot, scope, run['known_at'])
                if conversion:
                    fee_scope.add('_'.join(conversion))
            if not set(pairs) <= fee_scope or not set(requested) <= eligible:
                raise Conflict('unexpected Binance commission pair for this trading run')
        reader = reader_release(release, pairs, collector=collector, history_pairs=history, days=days, recent=recent)
        return {**reader, 'binding': binding, 'earliest_ms': earliest}

    return binance_ledger.import_receipt(db, params['receipt'], resolve_local=resolve_local)


def _book_deadline(observed):
    return stamp(datetime.fromtimestamp(millis(observed) / 1000 + 900, timezone.utc))


def _protection_reuse_end(observed):
    # An automatic selection is narrower than an explicit source citation.
    return millis(observed) + 60_000


def _record_book(db, run, content, receipt, execution_basis, *, instrument, contract=None, policy_basis=None):
    end = receipt['received_at']
    evidence = register_evidence(db, {**run, 'known_at': end}, source='Binance native order book',
                                 url=receipt['url'], observed_at=contract['observed_at'] if contract else receipt['requested_at'],
                                 retrieved_at=end, content=content)
    key = 'trading.public.' + evidence['digest']
    observed = contract['observed_at'] if contract else receipt['requested_at']
    meta = {**db.metadata(key), 'direct_book_receipt': receipt,
            'valid_until': _book_deadline(observed)}
    if execution_basis:
        meta['execution_basis'] = execution_basis
    # Repricing in the execution phase cannot rewrite the evidence of
    # independent valuation. Within a phase one instrument has one live book.
    context = material(db, run)
    slot = ('execution/' if execution_basis else 'research/') + instrument
    current = dict(context.get('latest_books') or {})
    old = (current.get(slot) or {}).get('digest')
    if old and old != evidence['digest']:
        previous_key = 'trading.public.' + old
        prior = db.metadata(previous_key) or {}
        if (prior.get('digest') == old and prior.get('run') == meta['run']
                and prior.get('execution_basis') == execution_basis and prior.get('direct_book_receipt')
                and prior.get('valid_until') and millis(prior['valid_until']) > millis(end)):
            db.metadata(previous_key, {**prior, 'valid_until': end}, write=True)
    db.metadata(key, meta, write=True)
    current[slot] = evidence
    updates = {'latest_books': current}
    if contract:
        # Account and policy bindings stay out of public evidence.
        updates['protection_basis'] = {'account': context.get('account_snapshot'), 'policy': policy_basis}
    db.metadata(material_key(run['ref']), {**context, **updates}, write=True)
    return evidence


def _quote_batch(jobs):
    """Share only the market clock within one request. Each listing still needs its own original."""
    from concurrent.futures import ThreadPoolExecutor
    from . import binance_prices as prices
    quotes, gaps = {}, {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        clock = (pool.submit(prices.equity_clock)
                 if any(kind == 'equity/' for kind, _, _ in jobs.values()) else None)
        fetches = {s: pool.submit(read, *args, session_clock=clock) if kind == 'equity/' else pool.submit(read, *args)
                   for s, (kind, read, args) in jobs.items()}
        for symbol, future in fetches.items():
            try:
                quotes[symbol] = future.result()
            except prices.ERRORS as exc:
                gaps[symbol] = type(exc).__name__ + ': ' + str(exc)[:240]
    return quotes, gaps


def _research_books(db, run, requests):
    """Read independent public offers together. Only the writer registers each original."""
    from . import binance_prices as prices
    snapshot = material(db, run)
    if snapshot.get('market_binding') or snapshot.get('account_snapshot'):
        raise Conflict('research quotes belong to the public stage before market adoption')
    if not isinstance(requests, list) or not 1 <= len(requests) <= 16:
        raise ValueError('select 1 to 16 distinct public quotes')
    aliases = (snapshot.get('bstocks') or {}).get('spot_pairs') or {}
    jobs = {}
    for item in requests:
        symbol = item.get('symbol') if isinstance(item, dict) else None
        if (not isinstance(symbol, str) or symbol in jobs or symbol in aliases or symbol == 'BTCUSDT-PERP'):
            raise ValueError('use each public pair or underlying once and no perpetual or token alias')
        if item.get('currency') == 'USD':
            if set(item) != {'symbol', 'currency'} or not re.fullmatch('[A-Z][A-Z0-9.-]{0,15}', symbol):
                raise ValueError('use the listed symbol and USD only')
            jobs[symbol] = ('equity/', prices.equity_book, (symbol,))
        else:
            levels = item.get('levels', 20)
            if (item.keys() - {'symbol', 'levels'} or not re.fullmatch('[A-Z0-9]{3,32}', symbol)
                    or type(levels) is not int or not 1 <= levels <= 5000):
                raise ValueError('use a native spot pair with optional levels')
            jobs[symbol] = ('spot/', prices.spot_book, (symbol, levels))
    closes = prices.regular_closes(snapshot, run['known_at'])
    gaps = {s: 'regular session closed. The latest close is for valuation only'
            for s, (kind, _, _) in jobs.items() if kind == 'equity/' and s in closes}
    quotes, failed = _quote_batch({s: job for s, job in jobs.items() if s not in gaps})
    books = {s: _record_book(db, run, content, receipt, None, instrument=jobs[s][0] + s)
             for s, (content, receipt) in quotes.items()}
    return {'books': books, 'gaps': {**gaps, **failed}}


def _fund_books(db, run, release, symbols):
    """Refresh the selected funds on the personal clock. Keep signed data out of quote requests."""
    from . import binance_prices as prices
    from .binance_spot import bound_equity_rule
    if (not isinstance(symbols, list) or not 1 <= len(symbols) <= len(prices.PUBLIC_FUNDS)
            or any(s not in prices.PUBLIC_FUNDS for s in symbols) or len(set(symbols)) != len(symbols)):
        raise ValueError('select distinct USD funds from the current personal worksheet')
    market, inputs = frozen_market(db, run, with_inputs=True)
    ref = trading_accounts.run_reference(db, run)
    if not ref:
        raise Conflict('bind the account before pricing funds')
    scope, _ = run_policies(db, run, release, account_ref=ref)
    account = trading_accounts.snapshot(db, ref)
    at = run['known_at']
    closes = prices.regular_closes(material(db, run), at)
    groups = fund_quote_groups(scope, inputs, {'regular_closes': closes}, at)
    allowed = {s for group in groups.values() for s in group}
    quotes, gaps = _quote_batch({s: ('equity/', prices.equity_book, (s,)) for s in symbols if s in allowed})
    basis = {'market': reference(market), 'run': run['ref']}
    books = {}
    for symbol in symbols:
        if symbol not in allowed:
            gaps[symbol] = 'outside the current USD fund comparison window or selected group'
        elif symbol in quotes:
            content, receipt = quotes[symbol]
            try:
                info = bound_equity_rule(account, symbol, receipt['requested_at'])
            except (ValueError, KeyError, TypeError, ArithmeticError):
                gaps[symbol] = 'cannot verify the instrument rule bound to this account snapshot'
                continue
            if info:
                receipt['equity_info'] = info
            source = _record_book(db, run, content, receipt, basis, instrument='equity/' + symbol)
            books[symbol] = _fund_reading(content, source, receipt)
    return {'books': books, 'gaps': gaps}


def _basket_books(db, run, release, basket):
    """Request public depth only. Keep account terms and the basket out of individual source records."""
    from concurrent.futures import ThreadPoolExecutor
    from . import binance_prices, trading_proportional
    market = frozen_market(db, run)
    account = trading_accounts.run_reference(db, run)
    if not account:
        raise Conflict('bind the account before comparing an active spot basket')
    scope, _ = run_policies(db, run, release, account_ref=account)
    inputs = trading_decisions.market_inputs(db, market, at=run['known_at'])
    groups = trading_proportional.spot_comparisons(scope.get('basket-topup'), inputs, run['known_at'])
    if basket not in groups:
        raise Conflict('use an active direct basket from trading.personal.spot_comparisons or quote individual symbols')
    pairs = groups[basket]['pairs']
    basis = {'market': reference(market), 'run': run['ref']}
    books, gaps, requested = {}, {}, []
    # Only independent HTTPS reads may overlap. Register each original receipt on the writer thread.
    with ThreadPoolExecutor(max_workers=5) as pool:
        fetches = {a: pool.submit(binance_prices.spot_book, pair) for a, pair in pairs.items()}
        for asset, fetch in fetches.items():
            try:
                content, receipt = fetch.result()
            except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
                gaps[asset] = {'pair': pairs[asset], 'error': type(exc).__name__, 'reason': str(exc)[:240]}
                continue
            books[asset] = _record_book(db, run, content, receipt, basis, instrument='spot/' + pairs[asset])
            requested.append(receipt['requested_at'])
    result = {'basket': basket, 'books': books, 'gaps': gaps}
    if not gaps:
        result['topup_comparison'] = {'basket': basket, 'books': books}
        if requested:
            result['book_valid_until'] = _book_deadline(min(requested, key=millis))
    return result


def _hour_rows(market, name, start, end):
    from .binance_prices import BTC_VENUES
    dataset = BTC_VENUES[name][1]
    rows = market['datasets'].get(dataset, {}).get('rows', ())
    # Open interest is a point observation at both boundaries. A candle
    # starting at the exclusive end belongs to the following hour.
    return [r for r in rows if start <= millis(r['time']) < end + int(name == 'OI')]


def _closed_hour(market):
    """Project the last completed interval from the frozen raw datasets, without a new quote."""
    from .binance_prices import BTC_VENUES
    start, end = market['observed_hour'], market['cutoff']
    venues, separate = {}, []
    for name, (_, dataset) in BTC_VENUES.items():
        if not dataset:
            separate.append(name)
            continue
        rows = _hour_rows(market, name, millis(start), millis(end))
        times = {millis(r['time']) for r in rows}
        expected = (start, end) if name == 'OI' else (start,)
        venues[name] = {'dataset': 'datasets.' + dataset, 'rows': rows,
                        'missing_times': [t for t in expected if millis(t) not in times]}
    return {'start': start, 'end': end, 'venues': venues, 'separate': separate}


def _btc_window_inputs(db, run, query):
    """Use only the bound public snapshot and the originals already registered to this run."""
    from . import binance_prices
    start, end = binance_prices.btc_window(query)
    snapshot = material(db, run)
    market = db.value(snapshot['market'])
    series = {}
    if query['step_seconds'] == 3600:
        for name in query['venues']:
            _, dataset = binance_prices.BTC_VENUES[name]
            if not dataset:
                continue
            series[name] = _hour_rows(market, name, start * 1000, end * 1000)
    missing = set()
    originals = _run_originals(db, run['ref'], millis(run['known_at']), missing, reader=(run, snapshot))
    selected = 'bitstamp_1h' if query['step_seconds'] == 3600 else 'bitstamp_5m'
    fixed = snapshot.get('holding_inputs', {}).get('BTC', {}).get(selected)
    return {'rows': series, 'market_cutoff': market['cutoff'], 'market_known_at': snapshot['public_known_at'],
            'market_evidence': {'type': 'BLOB', 'digest': snapshot['market']},
            'holding_inputs': {'BTC': {selected: fixed}} if fixed else {},
            'holding_input_gaps': snapshot.get('holding_input_gaps') or {},
            'run_originals': {'sources': originals, 'unreadable_source_digests': sorted(missing)}}


def _compare_increments(requests, results, scope, screens):
    """Join exactly one primary lot to its matching contribution within the same pricing batch."""
    from .trading_quality import compare_increments
    measured = {}
    for query, row in zip(requests, results):
        spec = query.get('topup_comparison') or {}
        name = spec.get('basket')
        if name and row.get('result', {}).get('basket') == name:
            measured.setdefault(name, []).append({**row['result'], 'book_sources': spec.get('books')})
    baskets = (scope.get('basket-topup') or {}).get('baskets') or {}
    for query, row in zip(requests, results):
        name = query.get('monthly_comparison', {}).get('subject')
        monthly = row.get('result') or {}
        if not name or not monthly or name not in baskets:
            continue
        policy, basket = scope[name], baskets[name]
        if policy['inputs']['weights'] != basket['weights'] or policy['currency'] != basket['currency']:
            continue
        candidates = measured.get(name) or [{'entry_test': screens.get(name)}]
        if len(candidates) != 1 or not candidates[0].get('entry_test'):
            continue
        group = {**candidates[0], 'weights': basket['weights']}
        tests = {cash: test for cash in monthly.get('policy_paths', {}) if cash != 'research'
                 and (test := compare_increments(monthly, group, policy['budget'], cash))}
        if tests:
            monthly['increment_tests'] = tests


def _compare_personal(db, run, release, params):
    """Price independent alternatives against one frozen market and policy view."""
    from . import trading_decisions, trading_proportional
    from .trading_comparison import monthly_preview

    if len(params) != 1:
        raise ValueError('request comparisons separately from other personal reads')
    batch = 'comparisons' in params
    requests = params['comparisons'] if batch else [params]
    if not isinstance(requests, list) or not 1 <= len(requests) <= 16 or any(
            not isinstance(r, dict) or len(r) != 1 or not r.keys() <= {'monthly_comparison', 'topup_comparison'}
            for r in requests):
        raise ValueError('select one to sixteen individual monthly or topup comparisons')
    market, inputs = frozen_market(db, run, with_inputs=True)
    account_ref, snapshots = trading_accounts.run_reference(db, run), {}
    scope, _ = run_policies(db, run, release, account_ref=account_ref, snapshots=snapshots)
    snapshot = material(db, run) if account_ref else {}
    _bind_fund_asks(db, run, snapshot, reference(market), account_ref, scope, inputs)
    prior = (trading_decisions.current_decision(db, 'basket-topup')
             if 'basket-topup' in scope and any('topup_comparison' in r for r in requests) else None)

    def compare(item):
        if 'monthly_comparison' in item:
            request = item['monthly_comparison']
            policy = scope.get(request['subject'])
            if not policy or policy['kind'] != 'MONTHLY':
                raise Conflict('use an active monthly contribution policy')
            result = monthly_preview(db, run, reference(market), policy, inputs, request)
            anchors = {name: {'source': name, 'quote': value['assessment']}
                       for name, value in trading_decisions.basket_valuations(inputs, policy).items()
                       if value.get('assessment')}
            return {**result, 'ranking_sources': anchors}
        if 'basket-topup' not in scope:
            raise Conflict('the whole-basket policy must be active for a size comparison')
        return trading_proportional.preview(db, scope['basket-topup'], inputs, reference(market),
                                            prior, run['known_at'], item['topup_comparison'], run_ref=run['ref'])

    if not batch:
        return compare(requests[0])
    results = []
    for item in requests:
        try:
            results.append({'result': compare(item)})
        except ValueError as exc:
            # Domain rejections are local. Transport, account and snapshot
            # failures must not turn into successful comparisons.
            results.append({'gap': str(exc)})
    reply = {'comparisons': results}
    baskets = any('topup_comparison' in r for r in requests)
    funds = {req['monthly_comparison']['subject'] for req, row in zip(requests, results)
             if 'monthly_comparison' in req and row.get('result', {}).get('reference_scenarios', {}).get('fund_repricing')}
    screens = {}
    if account_ref and (baskets or funds):
        from .trading_comparison import planning_screen, release_depth
        holdings = portfolio_holdings(db, account_ref, run=run, snapshots=snapshots)
        if baskets and (studies := release_depth(db, run, snapshot, holdings, selected=inputs)):
            reply['release_tests'] = studies
            reply['release_snapshot'] = holdings['snapshot']['digest']
        if funds:
            # Pricing may have added current USD quotes since the worksheet.
            # Return both uses and any changed ordering in this same read.
            from .trading_quality import next_reviews, review_input
            topup = scope.get('basket-topup') or {}
            focused = {name: b for name, b in topup.get('baskets', {}).items() if name in funds}
            screens = trading_proportional.entry_screens({**topup, 'baskets': focused}, inputs, run['known_at'])
            checks = next_reviews(review_input(db, trading_portfolio.current(db)), inputs, holdings,
                                  run['known_at'], entry_screens=screens) if screens else {}
            reply['fund_screens'] = {name: {'planning': planning_screen(scope[name], inputs, run['known_at']),
                'entry': screens.get(name), 'review': checks.get('topup/' + name)}
                for name in sorted(funds)}
    if account_ref and 'basket-topup' in scope:
        prior_costs = {req['monthly_comparison']['subject'] for req, row in zip(requests, results)
                       if 'monthly_comparison' in req and
                       row.get('result', {}).get('reference_scenarios', {}).get('purchase_costs')}
        if prior_costs - screens.keys():
            topup = scope['basket-topup']
            focused = {n: b for n, b in topup.get('baskets', {}).items() if n in prior_costs and n not in screens}
            screens.update(trading_proportional.entry_screens({**topup, 'baskets': focused}, inputs, run['known_at']))
        _compare_increments(requests, results, scope, screens)
    return reply


def _macro_receipt(run, digest, meta, original, query):
    if (meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('digest') != digest
            or not isinstance(original, dict)
            or any(meta.get(k) != original.get(k) for k in ('observed_at', 'known_at'))
            or not millis(original['observed_at']) <= millis(original['known_at']) <= millis(run['known_at'])):
        raise ValueError('select the public macro original available by this cutoff')
    receipt = {'evidence': {'type': 'BLOB', 'digest': digest}, 'retrieved_at': original['known_at'],
               'requested': query, **trading_macro.project(original, query)}
    if measured := trading_macro.real_yield(receipt, receipt['evidence'], original['known_at']):
        receipt['real_yield'] = measured
    return receipt


def invoke(db, method, params):
    params = dict(params)
    if method == 'trading.web_sync_status':
        if 'match_main' in params:
            main = Entities(db).get('FACT_PROJECTION', binance_ledger.OWNER)
            return {'matched': bool(main and re.fullmatch('[a-f0-9]{64}', params['match_main'])
                                    and main['payload'].get('account') == params['match_main'])}
        if params.get('portfolio_reads'):
            from .binance_spot import follow_pair
            main = Entities(db).get('FACT_PROJECTION', binance_ledger.OWNER)
            pairs = _active_pairs(db, _collector_release(db), main['payload']) if main else []
            return {'history_pairs': pairs[:14], 'omitted': pairs[14:],
                    'recent_pair': follow_pair(main['payload'], pairs) if main else None}
        return binance_ledger.sync_status(db)
    if method == 'trading.import_local_futures':
        return import_local_futures(db, params)
    if method == 'trading.import_web_accounts':
        return binance_ledger.import_receipt(db, params['receipt'])
    if method == 'trading.import_portfolio_accounts':
        return binance_ledger.import_receipt(db, params['receipt'], portfolio=True)
    run, release = run_record(db, params.pop('run_ref'))
    action = method.removeprefix('trading.')
    if action == 'personal' and 'basket_books' in params:
        names = params['basket_books']
        if (set(params) != {'view', 'key', 'basket_books'} or params['view'] != 'work'
                or not isinstance(names, list) or not 1 <= len(names) <= 16
                or not all(isinstance(k, str) and k for k in names) or len(set(names)) != len(names)):
            raise ValueError('select distinct spot baskets on the exact personal worksheet')
    if action == 'open':
        return open_run(db, run, release, **params)
    if action == 'personal' and 'source_history' in params:
        query = params['source_history']
        if (set(params) != {'source_history'} or not isinstance(query, dict)
                or 'subject' not in query or query.keys() - {'subject', 'host', 'match'}):
            raise ValueError('read the sources for one personal decision separately')
        frozen_market(db, run)
        if not trading_accounts.run_reference(db, run):
            raise Conflict('read the bound trading.personal account first')
        return _personal_source_history(db, at=run['known_at'], run=run, **query)
    if action == 'public' and 'source_history' in params:
        query = params['source_history']
        if (set(params) != {'source_history'} or not isinstance(query, dict)
                or 'version' not in query or query.keys() - {'version', 'host', 'match'}):
            raise ValueError('use the current market version and optional exact host or title fragment')
        snapshot = material(db, run)
        at = snapshot.get('market_review', {}).get('assessed_at') or run['known_at']
        return _market_source_history(db, at=at, run=run, **query)
    if action in {'public', 'personal'} and 'condition' in params:
        from .trading_decisions import condition_detail
        if action == 'personal':
            frozen_market(db, run)
        else:
            snapshot = material(db, run)
        detail = condition_detail(db, **params['condition'], scope=action.upper(), at=run['known_at'], run_ref=run['ref'])
        if action == 'public':
            originals = _condition_originals(db, detail['condition'], run['known_at'], reader=(run, snapshot))
            detail['originals'] = originals
            # Give native callers a homogeneous list. Counts and unreadable digests are not source rows.
            detail['sources'] = [*originals['prior_review'], *originals['title_or_url_matches']]
            detail['next'] = 'READ_REGISTERED' if detail['sources'] else 'CHECK_NATIVE_COVERAGE'
        return detail
    if action in {'forecast', 'forecast_quote', 'forecast_settle'}:
        operation = {'forecast': trading_forecasts.register, 'forecast_quote': trading_forecasts.quote,
                     'forecast_settle': trading_forecasts.settle}[action]
        return operation(db, run, material(db, run), **params)
    if action == 'public':
        if set(params) == {'btc_window'} or params in ({'view': 'work'}, {'view': 'brief'}, {}):
            from .trading_brief import refresh_required
            snapshot = material(db, run)
            if refresh_required(snapshot, millis(run['known_at'])):
                return {'refresh_of': {'type': 'BLOB', 'digest': snapshot['market']},
                        'previous_cutoff': snapshot['public_cutoff']}
            if 'btc_window' in params:
                return _btc_window_inputs(db, run, params['btc_window'])
        if 'forecast_history' in params or 'forecast' in params or 'comparison_version' in params:
            snapshot = material(db, run)
            at = snapshot.get('market_review', {}).get('assessed_at') or run['known_at']
            if 'forecast_history' in params:
                return trading_forecasts.history(db, at=at, **params['forecast_history'])
            if 'forecast' not in params:
                raise ValueError('comparison_version requires the original forecast')
            return trading_forecasts.detail(db, snapshot, params['forecast'], at, params.get('comparison_version'))
        if 'thesis_history' in params:
            snapshot = material(db, run)
            cutoff = (snapshot.get('market_review', {}).get('assessed_at') or snapshot.get('thesis_recap_at')
                      or snapshot['public_known_at'])
            query = dict(params['thesis_history'])
            at = query.pop('as_of', cutoff)
            maximum = cutoff if snapshot.get('market_binding') else run['known_at']
            if millis(at) > millis(maximum):
                raise ValueError('public retrospective lookup exceeds the knowledge time of this assessment')
            return trading_theses.history(db, at, **query)
        from . import trading_brief
        snapshot = material(db, run)
        context = public_context(db, run)
        if params:
            # Exact field reads and the full worksheet use the same public subset.
            return trading_brief.read(db, run, snapshot, context, params, public_writing=lambda:
                                      feedback(db, run, release, 'feedback', {'public_writing_inputs': True}))
        return context
    if action == 'thesis_recap':
        snapshot = material(db, run)
        if snapshot.get('market_binding'):
            raise Conflict('record the public retrospective before personal materials become available')
        result = trading_theses.recap(db, run, **params)
        db.metadata(material_key(run['ref']), {**snapshot, 'thesis_recap_at': run['known_at']}, write=True)
        return result
    if action == 'book_quote':
        from .binance_prices import spot_book, equity_book, perpetual_book, regular_closes
        from .trading_hedge import book
        if 'research_quotes' in params:
            if params.keys() != {'research_quotes'}:
                raise ValueError('request public quotes separately from account or execution requests')
            return _research_books(db, run, params['research_quotes'])
        if 'fund_quotes' in params:
            if params.keys() != {'fund_quotes'}:
                raise ValueError('request selected funds separately after binding the account')
            return _fund_books(db, run, release, params['fund_quotes'])
        if 'basket' in params:
            if params.keys() != {'basket'}:
                raise ValueError('request a direct basket separately from individual symbols and historical comparisons')
            return _basket_books(db, run, release, params['basket'])
        if 'symbol' not in params:
            raise ValueError('name a symbol or a direct spot basket')
        snapshot = material(db, run)
        bound = snapshot.get('market_binding')
        pair = params['symbol']
        mapped = (snapshot.get('bstocks') or {}).get('spot_pairs', {}).get(pair)
        if mapped:
            raise ValueError('use the listed spot pair ' + mapped + ' for this bStock. Its underlying has a different book')
        perpetual = pair == 'BTCUSDT-PERP'
        if 'comparison' in params:
            if not perpetual or not bound or params.keys() != {'symbol', 'comparison'}:
                raise Conflict('request the historical BTCUSDT-PERP comparison separately in the personal phase')
            from .execution import load_methods
            from .trading_outcomes import hedge_history
            frozen_market(db, run)
            load_methods(release)
            return hedge_history(db, run, params['comparison'])
        if perpetual and (not bound or params.keys() - {'symbol'}):
            raise Conflict('use BTCUSDT-PERP alone after freezing the BTC market')
        equity = params.get('currency') == 'USD'
        execution_basis = None
        if bound:
            # An execution quote may be refreshed without rewriting the independent value judgement.
            valuations = frozen_market(db, run)['payload']['result']['valuations']
            assets = {asset for name, value in valuations.items() for asset in value.get('assets', [name])}
            if perpetual:
                covered = 'BTC' in assets
            elif equity:
                covered = pair in assets
            else:
                covered = pair in ('USDCUSDT', 'USDTUSDC') or any(pair == asset + unit for asset in assets for unit in ('USDC', 'USDT'))
            # A verified existing balance can be priced for exit even when
            # the public study has no value estimate. Check it before any I/O.
            if not covered and params.get('sell') is not True:
                raise Conflict('refresh only a product assessed in this frozen market')
            execution_basis = {'market': bound, 'run': run['ref']}
        if 'funding_basket' in params:
            if (not bound or pair not in ('USDCUSDT', 'USDTUSDC')
                    or params.keys() - {'symbol', 'funding_basket', 'levels'}):
                raise Conflict('identify a native stablecoin book after freezing the market')
            ref = trading_accounts.run_reference(db, run)
            target = _funding_target(run_policies(db, run, release)[0], params['funding_basket'])
            if not ref or target not in trading_accounts.STABLECOINS:
                raise Conflict('bind the main account and identify the active basket requiring conversion')
        sell = params.get('sell', False)
        if 'sell' in params:
            if (sell is not True or not bound or perpetual or equity or params.keys() - {'symbol', 'levels', 'sell'}):
                raise Conflict('request the sell rules with a frozen spot pair after binding the main account')
            holdings = portfolio_holdings(db, trading_accounts.run_reference(db, run), run=run)
            if not any(not row['gaps'] and pair == asset + unit
                       for asset, row in holdings['sale_capacity'].items() for unit in row['fees']):
                raise Conflict('check work.spot.sale_capacity before requesting the sell-side book')
        if equity and pair in regular_closes(material(db, run), run['known_at']):
            raise Conflict('US regular session is closed. The verified close supports valuation only')
        content, receipt = (perpetual_book() if perpetual else equity_book(pair) if equity
                            else spot_book(pair, params.get('levels', 20), sell=sell))
        if equity and bound:
            # Only the public market rule belongs to the book. Never copy a
            # wallet, account identifier or the key reader's receipt here.
            ref = trading_accounts.run_reference(db, run, require=False)
            if ref:
                from .binance_spot import bound_equity_rule
                info = bound_equity_rule(trading_accounts.snapshot(db, ref), pair, receipt['requested_at'])
                if info:
                    receipt['equity_info'] = info
        contract = book(content, receipt) if perpetual else None
        instrument = pair if perpetual else ('equity/' if equity else 'spot/') + pair
        policy_basis = None
        if perpetual:
            scope, _ = run_policies(db, run, release)
            policy_basis = scope.get(trading_policy.POSITION_SUBJECT, {}).get('basis')
        evidence = _record_book(db, run, content, receipt, execution_basis, instrument=instrument,
                                contract=contract, policy_basis=policy_basis)
        if 'funding_basket' in params:
            instrument = _stable_instrument(receipt)
            if not instrument or ''.join(instrument) != pair:
                raise Conflict('verify the actual base and quote assets of the conversion route')
            original = material(db, run)
            route = {'basket': params['funding_basket'], 'to': target, 'source': evidence,
                     'known_at': receipt['received_at']}
            db.metadata(material_key(run['ref']), {**original, 'conversion_fee_route': route}, write=True)
        result = {'source': evidence, 'quote': content, 'receipt': receipt}
        if contract:
            end = _protection_reuse_end(contract['observed_at'])
            result.update(contract=contract, auto_reuse_until=stamp(datetime.fromtimestamp(end / 1000, timezone.utc)))
        return result
    if action == 'source':
        snapshot = material(db, run)
        if 'digests' in params:
            items = params['digests']
            project_macro = params.get('project_macro', False)
            if (set(params) - {'digests', 'project_macro'} or type(project_macro) is not bool
                    or not isinstance(items, list) or not 1 <= len(items) <= 16
                    or any(not isinstance(d, str) or not re.fullmatch('[a-f0-9]{64}', d) for d in items)):
                raise ValueError('select 1 to 16 registered source digests')
            sources, size = {}, 0
            for digest in dict.fromkeys(items):
                meta = db.metadata('trading.public.' + digest)
                if not meta or not source_available(db, run, digest, meta, snapshot=snapshot):
                    sources[digest] = {'status': 'UNAVAILABLE'}
                    continue
                length = db.one('SELECT byte_length FROM blobs WHERE digest=%s', (digest,))
                if not length or size + length['byte_length'] > 8 * 1024 * 1024:
                    sources[digest] = {'status': 'READ_SEPARATELY' if length else 'UNAVAILABLE'}
                    continue
                original = db.value(digest)
                size += length['byte_length']
                if project_macro:
                    try:
                        query = trading_macro.original_query(original)
                        if query:
                            sources[digest] = _macro_receipt(run, digest, meta, original, query)
                            continue
                    except (TypeError, ValueError, KeyError):
                        sources[digest] = {'status': 'UNUSABLE_RECEIPT', 'next': 'CHECK_ORIGINAL'}
                        continue
                sources[digest] = {'status': 'AVAILABLE', 'original': original}
            return {'sources': sources}
        if not isinstance(params.get('digest'), str) or not re.fullmatch(r'(?:sha256:)?[a-f0-9]{64}', params['digest']):
            raise ValueError('select a registered public source digest')
        digest = params['digest'].removeprefix('sha256:')
        meta = db.metadata('trading.public.' + digest)
        if not meta or not source_available(db, run, digest, meta, snapshot=snapshot):
            raise ValueError('public source unavailable for this assessment')
        original = db.value(digest)
        if 'macro' in params:
            if set(params) != {'digest', 'macro'}:
                raise ValueError('select the digest and exact macro query')
            return _macro_receipt(run, digest, meta, original, params['macro'])
        if 'project_macro' in params:
            raise ValueError('project_macro is for a batch of source digests')
        if 'spot_utc_day' in params:
            from .binance_prices import spot_day_flow
            if (meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL' or meta.get('digest') != digest
                    or any(meta.get(k) != original.get(k) for k in ('observed_at', 'known_at'))
                    or not millis(original['observed_at']) <= millis(original['known_at']) <= millis(run['known_at'])):
                raise ValueError('select a registered public spot original available by this cutoff')
            return {'source': {'type': 'BLOB', 'digest': digest},
                    **spot_day_flow(original, params['spot_utc_day'])}
        return original
    if action == 'research_result':
        material(db, run)
        row = Entities(db).get('RESEARCH', params['object_id'], version=params['version'])
        if (not row or row['digest'] != params['digest'] or not row['object_id'].startswith('trading/research/')
                or not Entities(db).available(row)):
            raise Conflict('read the exact confirmed original research')
        if row['scope'] == 'PERSONAL':
            frozen_market(db, run)
        outcome = row['payload']['result']
        if not outcome:
            raise ValueError('the independent research has no confirmed result yet')
        return {**outcome, 'body': db.blobs.get(outcome['artifact_digest']).decode()}
    if action == 'personal':
        if 'review_reports' in params:
            from .trading_delivery import report_reviews
            frozen_market(db, run)
            if len(params) != 1 or not trading_accounts.run_reference(db, run):
                raise Conflict('review private reports separately after binding the current account')
            history = report_reviews(db, destination(db), run)
            if movements := trading_portfolio.review_movements(db, run['known_at']):
                history['review_movements'] = movements
            return history
        if 'performance' in params:
            if len(params) != 1:
                raise ValueError('read the outcome summary on its own')
            from . import trading_outcomes
            frozen_market(db, run)
            return trading_outcomes.performance(db, run['known_at'], **params['performance'])
        if 'spot_sale' in params:
            if len(params) != 1:
                raise ValueError('request one existing spot sale comparison on its own')
            from .trading_comparison import spot_sale, retention_alternative
            _, inputs = frozen_market(db, run, with_inputs=True)
            view = portfolio_holdings(db, trading_accounts.run_reference(db, run), run=run)
            sale = spot_sale(db, run, view, preview=True, **params['spot_sale'])
            if sale.get('execution_gap'):
                return {**sale, 'holding_comparison': {'gap': 'UNVERIFIED_SELL_LIMIT'}}
            return {**sale, 'holding_comparison': retention_alternative(sale, inputs, run['known_at'])}
        if params.keys() & {'monthly_comparison', 'topup_comparison', 'comparisons'}:
            return _compare_personal(db, run, release, params)
        if params.get('operation_records'):
            if 'followup' in params:
                raise ValueError('read the operation records or one specific arrangement')
            frozen_market(db, run)
            return {'facts': confirmed_files(db),
                    'arrangement_followups': trading_portfolio.followup_context(db, trading_portfolio.current(db))}
        if 'followup' in params:
            frozen_market(db, run)
            return trading_portfolio.followup(db, params['followup'], as_of=run['known_at'])
        if params.get('hedge_only'):
            market = frozen_market(db, run)
            scope, status = run_policies(db, run, release, account_ref=trading_accounts.run_reference(db, run))
            inputs = trading_decisions.market_inputs(db, market, at=run['known_at'])
            return {**hedge_context(db, run, scope, status, market, inputs), 'market_inputs': inputs,
                    'cycle_evidence': trading_decisions.cycle_evidence(db, inputs, run['known_at'])}
        return personal_context(db, run, release, params=params)
    if action == 'personal_ready':
        ready = account_readiness(db, run, release)
        if (params.get('baskets') or params.get('fund_groups')) and ready['account_snapshot']:
            scope, _ = run_policies(db, run, release, account_ref=ready['account_snapshot'])
            _, values = frozen_market(db, run, with_inputs=True)
            if params.get('baskets'):
                from . import trading_proportional
                ready['spot_groups'] = sorted(trading_proportional.spot_comparisons(
                    scope.get('basket-topup'), values, run['known_at']))
                ready['basket_books'] = _current_basket_books(db, run, ready['market'], params['baskets'])
            if params.get('fund_groups'):
                from .binance_prices import regular_closes
                snapshot = material(db, run)
                holdings = {'regular_closes': regular_closes(snapshot, run['known_at'])}
                groups = fund_quote_groups(scope, values, holdings, run['known_at'])
                wanted = {asset for key in params['fund_groups'] for asset in groups.get(key, ())}
                ready['fund_books'] = _current_fund_books(db, run, snapshot, ready, wanted)
        if params.get('protection_book') and ready['account_snapshot']:
            scope, _ = run_policies(db, run, release)
            policy = scope.get(trading_policy.POSITION_SUBJECT)
            if policy:
                ready['protection_book'] = _current_protection_book(db, run, ready['market'], policy['basis'])
        return ready
    if action == 'import_accounts':
        ready = account_readiness(db, run, release)
        return trading_accounts.import_snapshot(db, run, material(db, run), checks=ready['evidence_checks'])
    if action == 'bind_policy':
        frozen_market(db, run)
        source = trading_policy.persist_agreement(db, run)
        policies, state = trading_policy.inputs(db, release, at=run['known_at'])
        return {'policy_version': trading_policy.version(policies, state), 'status': state,
                'agreement_hash': source}
    if action == 'hedge_advice':
        return save_hedge_advice(db, run, release, **params)
    if action == 'portfolio_decision':
        return portfolio_decision(db, run, release, **params)
    if action == 'market':
        # A resumed service may not be the process that opened this run.
        from .execution import load_methods
        load_methods(release)
        if 'work' in params:
            from . import trading_work
            params = trading_work.market(db, run, params)
        return market_ready(db, run, **params)
    if action == 'evidence':
        return register_evidence(db, run, **params)
    if action == 'review':
        return review(db, run, **params)
    if action == 'research':
        return research(db, run, **params)
    if action == 'assess_feedback':
        return assess_feedback(db, run, release, **params)
    return feedback(db, run, release, action, params)


_PUBLIC_IMPACTS = ('CYCLE', 'RISK', 'VALUE')
_SPOT_IMPACTS = ('PLAN', 'RISK')
_MEMBER_IMPACTS = ('PLAN', 'RISK', 'VALUE')


def _change_options(inputs):
    """Offer source identities only. The author chooses the actual change and quotes."""
    allocation = inputs['allocation']
    options = [{'paths': sorted(trading_public_report.PATHS), 'impacts': list(_PUBLIC_IMPACTS),
                'event_ref': inputs['public']['decision']['digest']}]
    if allocation.get('spot_discipline') and allocation.get('portfolio'):
        options.append({'paths': ['allocation.spot'], 'impacts': list(_SPOT_IMPACTS),
                        'event_ref': allocation['portfolio']['digest']})
    members = dict(allocation['members'])
    if inputs.get('hedge_advice'):
        members[trading_policy.POSITION_SUBJECT] = inputs['hedge_advice']
    for subject, member in members.items():
        options.append({'paths': ['allocation.' + subject], 'impacts': list(_MEMBER_IMPACTS),
                        'event_ref': member['source']['digest']})
    return options


def checked_change(db, target, base, record, change, condition_review=None):
    if not isinstance(change, dict) or set(change) != {'base_report_id', 'path', 'before', 'after', 'impact'}:
        raise ValueError('identify the prior display, affected item, original and revised judgement and investment impact')
    if not base or change['base_report_id'] != base['report_id']:
        raise Conflict('compare the investment change against the last actual display at this destination')
    path = plain(change['path'], 'affected report item')
    before, after = (plain(change[k], k + ' investment judgement').strip() for k in ('before', 'after'))
    if record['scope'] == 'PUBLIC':
        if change['impact'] not in _PUBLIC_IMPACTS:
            raise ValueError('identify a material change in cycle, investment risk or participation value')
        trading_public_report.changed_judgement(db, target, base, record, path, before, after)
    elif record['object_id'] == trading_portfolio.OBJECT_ID:
        if not trading_portfolio.effective(record, stamp()):
            raise Conflict('review the current holding scope before reporting a change')
        spot = record['payload'].get('spot_discipline')
        shown = trading_report.displayed_modules(base)['allocation'].get('spot', '')
        visible = (shown, *trading_report.spot_lead_passages(base))
        sources = ([trading_portfolio.spot_action(spot), spot['reason'],
                    *(r['report_impact'] for r in spot.get('assessments', {}).values() if r.get('report_impact'))]
                   if spot else [])
        if (path != 'allocation.spot' or change['impact'] not in _SPOT_IMPACTS or not spot or
                not any(before in text for text in visible) or any(after in text for text in visible)
                or not any(after in source for source in sources)):
            raise Conflict('compare the adopted spot action or risk with its actual previous display')
    else:
        subject = record['payload']['subject']
        if path != 'allocation.' + subject or change['impact'] not in _MEMBER_IMPACTS:
            raise ValueError('use the affected portfolio member and its actual investment impact')
        shown = trading_report.displayed_modules(base)['allocation'].get(subject, '')
        quotes = [shown, *(lead['quote'] for lead in trading_report.lead_excerpts(base.get('presentation', {}))
                           if lead['path'] == path)]
        if not any(before in text for text in quotes) or any(after in text for text in quotes):
            raise Conflict('compare against the actual prior arrangement displayed for this member')
        continuation = None
        if condition_review is None:
            from .trading_delivery import get, previous_display
            prior = previous_display(db, destination=target, decision_id=record['object_id'], at=stamp())
            if prior and prior['decision'] == reference(record):
                joint = trading_portfolio.current(db)
                plan = joint['payload'] if trading_portfolio.effective(joint, stamp()) else {}
                review = plan.get('member_reviews', {}).get(subject, {}).get('input_review', {})
                if (change['impact'] not in {'RISK', 'VALUE'} or plan.get('decisions', {}).get(subject) != prior['decision']
                        or after not in review.get('reason', '')):
                    raise Conflict('a continued choice needs a newly adopted change in risk or value for feedback')
                shown = get(db, report_id=prior['report_id'])
                previous = next((ref for ref in shown['decisions'] if ref['object_id'] == trading_portfolio.OBJECT_ID), None)
                if previous:
                    owner = Entities(db).get('PLAN', previous['object_id'], version=previous['version'])
                    if not owner or reference(owner) != previous:
                        raise Conflict('the portfolio behind the previous display cannot be verified')
                    seen = owner['payload'].get('member_reviews', {}).get(subject, {}).get('input_review', {})
                    if seen.get('basis') == review['basis']:
                        raise Conflict('this valuation review was already covered by the displayed portfolio')
                continuation = review['reason']
        result = record['payload']['result']
        active = trading_decisions.position_choice(result)
        sources = [active.get(k, '') for k in ('reason', 'risk', 'opportunity_cost', 'amount_basis')]
        sources.append(result.get('reason', ''))
        sources.extend(branch['reason'] for branch in result.get('conditional_actions', {}).values() if 'reason' in branch)
        sources.extend(result.get('direction_comparison', {}).values())
        if (result.get('topup') or {}).get('groups'):
            sources.append(trading_decisions.allocation_decision_text(record['payload'], base=base))
        if continuation:
            sources = [continuation]
        if condition_review is not None:
            sources = [condition_review['payload']['explanation']]
        if not any(isinstance(text, str) and after in text for text in sources):
            raise Conflict('cite the adopted member judgement or its reviewed economic condition')
    return {**change, 'before': before, 'after': after}


def register_notification(db, record, notification, *, condition_review=None, trigger_ref=None, assessed_change=False):
    from . import trading_delivery as delivery
    if (not isinstance(notification, dict) or 'reason' not in notification
            or set(notification) - {'reason', 'kind', 'due_at', 'scope', 'change'}):
        raise ValueError('provide the actual reason for a material feedback obligation')
    notification = dict(notification)
    subject = 'spot' if record['object_id'] == trading_portfolio.OBJECT_ID else record['payload']['subject']
    change = notification.pop('change', None)
    target = None
    if notification.get('kind', 'UPDATE') == 'UPDATE':
        try:
            target = destination(db)
        except Conflict:
            if change is not None:
                raise
        base = delivery.report_base(db, target) if target else None
        if (subject == trading_policy.POSITION_SUBJECT and base and base.get('seeded') and change is None
                and notification == {'reason': delivery.DEFAULT_DIRECTION_REASON}
                and trigger_ref is None and condition_review is None):
            change = delivery.renewed_direction_change(db, target, base, record)
            if change:
                notification['reason'] = change['after']
        if record['payload'].get('policy', {}).get('kind') == 'TOPUP' and change is None:
            # Adoption and feedback review must identify the same changed groups
            # against the same confirmed edition, even if no draft is frozen yet.
            if (notification == {'reason': delivery.DEFAULT_TOPUP_REASON}
                    and trigger_ref is None and condition_review is None and base and base.get('seeded')):
                change = delivery.basket_change(base, record)
                if change:
                    notification['reason'] = change['after']
            if not change:
                trigger_ref = trigger_ref or delivery.topup_trigger((base or {}).get('report_id'), subject, record)
        if change is not None:
            if condition_review is not None:
                key = delivery._obligation_id({'subject': subject, 'kind': 'UPDATE', 'trigger_ref': trigger_ref,
                                               'change': change, 'destination': target})
                previous = Entities(db).get('DELIVERY', key)
                if previous:
                    return previous['payload']['status']
            change = checked_change(db, target, base, record, change, condition_review)
            if condition_review is not None:
                change['condition_id'] = condition_review['payload']['condition_id']
                change['review'] = reference(condition_review)
        elif base and base.get('seeded'):
            # A valuation or time-horizon refresh can legitimately acquire a new decision version.
            if record['scope'] == 'PUBLIC':
                return 'ASSESSMENT_ONLY'
            previous = delivery.previous_display(db, destination=target, decision_id=record['object_id'], at=stamp())
            if previous:
                ref = previous['decision']
                prior = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
                if prior and reference(prior) == ref:
                    if subject == trading_policy.POSITION_SUBJECT:
                        effect = delivery.direction_change(prior, record)
                        automatic = (notification == {'reason': delivery.DEFAULT_DIRECTION_REASON}
                                     and trigger_ref is None and condition_review is None)
                        if automatic and effect in ('SAME', 'FUNDING_BASIS_ONLY', 'TAKER_BASIS_ONLY'):
                            if effect == 'SAME':
                                delivery.reconcile_direction_basis(db, target, previous, prior, record)
                            return 'ASSESSMENT_ONLY'
                    else:
                        before, after = trading_portfolio._choice(prior), trading_portfolio._choice(record)
                        compared = ('decision', 'amount', 'currency', 'conditional_actions')
                        if record['payload']['policy']['kind'] == 'TOPUP':
                            from .trading_proportional import changed_groups
                            compared = tuple(k for k in delivery.TOPUP_TERMS if k != 'groups')
                            if changed_groups(before.get('groups'), after.get('groups')):
                                compared += ('groups',)
                        if all(before.get(k) == after.get(k) for k in compared):
                            return 'ASSESSMENT_ONLY'
    elif change is not None:
        raise ValueError('a decision comparison is for an ordinary intraday update')
    if (subject == trading_policy.POSITION_SUBJECT and record['kind'] == 'PLAN'
            and notification.get('kind', 'UPDATE') == 'UPDATE' and 'scope' not in notification):
        notification = {**notification, 'scope': 'DIRECTION'}
    if 'scope' in notification:
        if (notification['scope'] != 'DIRECTION' or record['kind'] != 'PLAN'
                or subject != trading_policy.POSITION_SUBJECT or notification.get('kind', 'UPDATE') != 'UPDATE'):
            raise ValueError('DIRECTION is the ordinary direction update of the original short')
        plain(notification['reason'], 'why the direction requires feedback')
        if notification.get('due_at') is None:
            if not change and target and delivery.position_already_displayed(db, target, record, stamp()):
                return 'ALREADY_DISPLAYED'
    notice = delivery.require_report(db, subject=subject, trigger_ref=trigger_ref or record['digest'], decision=reference(record),
                                     legacy_destination=target, change=change, assessed_change=assessed_change, **notification)
    return notice['status']


def validate_report_decisions(db, run, release, refs, *, complete=False, whole_layout=False, frozen_display=False,
                              reviewed_states=None):
    market = frozen_market(db, run)
    applicable, status = run_policies(db, run, release, account_ref=trading_accounts.run_reference(db, run, require=not frozen_display))
    required, allocation_status = allocation_scope(applicable, status)
    if complete and allocation_status['state'] != 'CURRENT':
        raise Conflict('recheck the confirmed policies before issuing a complete personal report')
    subjects = {}
    records = {}
    portfolio = None
    objects = Entities(db)
    inputs = None
    for ref in refs:
        record = objects.get(ref['kind'], ref['object_id'])
        if not record or reference(record) != ref:
            raise Conflict('a decision this report actually cites changed')
        if ref == reference(market):
            continue
        if ref['object_id'] == trading_portfolio.OBJECT_ID and ref['kind'] == 'PLAN':
            if portfolio is not None:
                raise ValueError('a report uses one joint portfolio decision')
            if not trading_portfolio.effective(record, run['known_at']) or not trading_portfolio.sale_current(db, record, run):
                raise Conflict('renew the holding comparison before drafting or sending after a session or sell quote change')
            portfolio = record
            continue
        subject = (record.get('payload') or {}).get('subject')
        policy = applicable.get(subject)
        if (not policy or subject in subjects or record.get('scope') != 'PERSONAL'
                or not ref['object_id'].startswith('trading/personal/')):
            raise ValueError('report references must address the active market or a distinct applicable personal decision')
        if inputs is None and reviewed_states is not None:
            inputs = trading_decisions.market_inputs(db, market, at=run['known_at'])
        state = personal_state(db, record, policy, run, frozen_display=frozen_display, market_inputs=inputs)
        if reviewed_states is not None:
            reviewed_states[subject] = state
        if (not frozen_display and subject == trading_policy.POSITION_SUBJECT and
                record['payload']['policy'].get('review_focus') != trading_decisions.SHORT_REVIEW):
            raise Conflict('use the independent holdings-based hedge assessment')
        if state['status'] not in {'CURRENT', 'UNRESOLVED'}:
            if reviewed_states is not None and state.get('reassess_policy_reason'):
                reviewed_states[subject] = {**state, 'policy_issue': trading_decisions.stored_policy_issue(record['payload'])}
            from .business_versions import display
            edition = display(db, record['kind'], record['object_id'], record['version'])
            raise Conflict(f'reassess {subject} {edition} ({state["status"]}) against its actual evidence before reporting it')
        subjects[subject] = ref
        records[subject] = record
    if reference(market) not in refs:
        raise ValueError('report needs the independent market judgement it presents')
    position_key = trading_policy.POSITION_SUBJECT
    allocation_subjects = {s: r for s, r in subjects.items() if s != position_key}
    if (complete or whole_layout) and required.keys() != allocation_subjects.keys():
        raise Conflict('complete personal feedback needs each currently applicable decision')
    if whole_layout and portfolio is None and (subjects or trading_portfolio.current(db)):
        raise Conflict('personal feedback requires its adopted joint portfolio decision')
    if portfolio is None:
        return market, records, status, None
    plan = portfolio['payload']
    if not frozen_display:
        if plan.get('allocation_method') != trading_decisions.ALLOCATION_METHOD or not plan.get('choice'):
            raise Conflict('adopt the complete current portfolio choice before preparing the report')
        if plan['market'] == reference(market):
            trading_portfolio.check_personal_paths(market['payload']['result'], plan)
        trading_decisions.check_joint_reason(plan['conclusion'], {s: records[s] for s in allocation_subjects})
    if (not frozen_display and position_key in plan['decisions']
            or (not allocation_subjects and required) or plan['market'] != reference(market) or any(
                plan['decisions'].get(subject) != ref for subject, ref in allocation_subjects.items())):
        raise Conflict('report choices must match their joint portfolio and frozen market')
    for source in trading_portfolio.linked_sources(plan['interactions'], allocation_subjects.keys()):
        ref = plan['decisions'][source]
        record = objects.get(ref['kind'], ref['object_id'])
        if (source not in applicable or not record or reference(record) != ref
                or personal_state(db, record, applicable[source], run, frozen_display=frozen_display)['status'] not in {'CURRENT', 'UNRESOLVED'}):
            raise Conflict('reassess the linked portfolio input before reporting: ' + source)
    if position_key in applicable and position_key not in records:
        status = {**status, 'unavailable': {**status['unavailable'], position_key: 'current independent hedge advice unavailable'}}
    return market, records, status, portfolio


def report_allocation(records, status, base, edits):
    """Describe each choice and the combined stablecoin budget retained per month."""
    terms, cash = {}, {}
    for subject, record in records.items():
        payload = record['payload']
        policy, choice = payload['policy'], payload['result']
        terms[subject] = {key: choice[key] for key in
                          ('decision', 'amount', 'month', 'planned_date', 'defer_until', 'runner_up_amount', 'price_basis', 'supporting_price_bases') if key in choice}
        terms[subject].update({key: policy[key] for key in ('kind', 'budget', 'currency') if key in policy})
        if choice.get('report_selected_amount'):
            terms[subject]['report_selected_amount'] = True
        if policy['kind'] == 'TOPUP':
            plan = choice['topup']
            from . import trading_proportional
            terms[subject].update(groups=trading_proportional.actions(plan), retained=plan['retained'],
                                  payment=trading_proportional.payment_terms(plan),
                                  required_clauses=trading_proportional.required_clauses(plan),
                                  required_details=trading_proportional.required_details(plan))
        if policy['kind'] == 'MONTHLY':
            unit = policy['currency']
            if unit in trading_accounts.STABLECOINS:
                unit = trading_accounts.STABLE_POOL
            period = cash.setdefault(choice['month'], {})
            balance = period.get(unit, Decimal(0))
            amount = choice['amount']
            period[unit] = (balance + Decimal(policy['budget']) - Decimal(amount)
                          if balance is not None and amount is not None else None)
    prior_terms = (base or {}).get('allocation_terms', {})
    for subject in status['unavailable']:
        kind = prior_terms.get(subject, {}).get('kind')
        if subject == trading_policy.POSITION_SUBJECT:
            kind = 'POSITION'
        terms[subject] = {'kind': kind, 'unavailable': True}
    if 'cash' in terms:
        raise Conflict('a portfolio subject conflicts with the cash report entry')
    # Carry each category's displayed order through updates and temporary source gaps.
    prior_order = (base or {}).get('member_order', [])
    order = list(dict.fromkeys([*prior_order, *edits, *terms]))
    ranks = {'MONTHLY': 0, 'OPPORTUNITY': 2, 'POSITION': 3}
    members = [s for s in order if s in terms]
    members.append('cash')
    members.sort(key=lambda s: 1 if s == 'cash' else ranks.get(terms[s]['kind'], 2))
    periods = {month: {unit: format(v, 'f') if v is not None else None for unit, v in balances.items()}
               for month, balances in sorted(cash.items())}
    terms['cash'] = periods
    return members, terms


def report_basis(db, run, market, records, selected, portfolio=None, *, public_sources=None):
    """Track adopted inputs with a direct counterpart in the displayed edition."""
    public = market['payload']['result']
    if public_sources is None:
        public_sources = trading_public_report.public_sources(db, market)
    basis = trading_public_report.judgement_basis(public, selected, public_sources)
    for subject, record in records.items():
        if subject != trading_policy.POSITION_SUBJECT:
            result = record['payload']['result']
            basis['allocation.' + subject] = {key: result[key] for key in
                ('decision', 'reason', 'risk', 'opportunity_cost', 'amount_basis', 'conditions', 'gap', 'value_zone',
                 'price_basis', 'supporting_price_bases', 'comparison_at_price', 'month_close_reason', 'planned_date',
                 'amount', 'defer_until', 'material_risk')
                if key in result}
            if 'runner_up_amount' in result:
                basis['allocation.' + subject]['runner_up'] = next(
                    item for item in result['comparisons'] if item['amount'] == result['runner_up_amount'])
            review = (portfolio or {}).get('member_reviews', {}).get(subject, {}).get('input_review')
            if review:
                basis['allocation.' + subject]['input_review'] = review
        if record['payload']['policy']['kind'] == 'TOPUP':
            basis['allocation.' + subject] = trading_portfolio._choice(record)
    if (portfolio or {}).get('spot_discipline'):
        discipline = portfolio['spot_discipline']
        basis['allocation.spot'] = {k: discipline.get(k) for k in ('decision', 'reductions', 'reason')}
    for subject, comparison in (portfolio or {}).get('compensation', {}).items():
        path = 'allocation.' + subject
        basis[path] = [basis.get(path), comparison]
    return {entry: fingerprint(encode(value)) for entry, value in basis.items()}


def report_judgement_times(market, records, portfolio):
    """Resolve the adoption times of the exact decisions supporting each report entry."""
    def adopted(record, reviewed_at=None):
        at = max(record['known_ms'], record['recorded_ms'], millis(reviewed_at) if reviewed_at else 0)
        return stamp(datetime.fromtimestamp(at / 1000, timezone.utc))

    market_at = adopted(market)
    times = {section + '.' + item: market_at for section, (_, items) in trading_report.SECTIONS.items()
             for item in items}
    for subject, record in records.items():
        review = (portfolio or {}).get('payload', {}).get('member_reviews', {}).get(subject, {}).get('input_review', {})
        times['allocation.' + subject] = adopted(record, review.get('reviewed_at'))
    if portfolio:
        times['allocation.cash'] = adopted(portfolio)
        if portfolio['payload'].get('spot_discipline'):
            times['allocation.spot'] = times['allocation.cash']
    return times


def compose_report(db, run, release, target, refs, support, complete, params, *, purpose, position_quotes=(),
                   risk_review=None):
    from . import trading_delivery as delivery, trading_risk_seed
    base = delivery.report_base(db, target)
    if params.pop('base_report_id') != (base['report_id'] if base else None):
        raise Conflict('the delivered baseline changed; read trading.feedback and reapply the affected changes')
    assessed_at = params.pop('assessed_at')
    if not millis(material(db, run)['public_known_at']) <= millis(assessed_at) <= millis(run['known_at']):
        raise ValueError('assessed_at must be the assessment time in this run')
    changes = params.pop('changes')
    public_seed = params.pop('public_seed', None)
    if not isinstance(changes, dict) or (not support and changes.keys() - {'allocation'}):
        raise ValueError('portfolio report changes are confined to allocation; freeze public wording with trading.market')
    if not support and (params.get('market_sources') or
                        any(p in trading_public_report.PATHS for p in params.get('reviewed_unchanged', []))):
        raise ValueError('market_sources and public text reviews belong to the independently frozen public copy')
    seed_sources = None
    risk_public_copy = None
    legacy_public_review = None
    original_risk = None
    if support:
        if (not isinstance(changes, dict) or set(changes) != {'risks'} or not isinstance(changes['risks'], dict)
                or set(changes['risks']) != {'conditions'}):
            raise ValueError('limited feedback accepts only the verified public risk note')
        original_risk = delivery.risk_note(db, target, support['event_ref'])
        if original_risk and (support['valid_until'] != original_risk['valid_until']
                              or changes['risks']['conditions'] != original_risk['text']):
            raise Conflict('recover the original unreported public risk with its wording and expiry')
    if support and not delivery.economic_edition(base):
        base = trading_risk_seed.build(db, run, release, assessed_at, public_seed, base)
        seed_sources = base['seed_sources']
        risk_public_copy = base.get('risk_public_copy')
    elif support and not base.get('public_market'):
        base = trading_risk_seed.migrate_public(db, run, target, base, public_seed)
        legacy_public_review = base.get('legacy_public_review')
        risk_public_copy = base.get('risk_public_copy')
    elif public_seed is not None:
        raise ValueError('a public seed applies only when the risk edition still needs independent public wording')
    members, terms, line = None, (base or {}).get('allocation_terms', {}), None
    explanation = (base or {}).get('position_explanation') if support else None
    position_reviewed = False
    source_times = {}
    pending_review = params.pop('pending_review', [])
    if original_risk:
        applicable = {name + '.' + item for name, section in base['modules'].items() for item in section}
        pending_review = list(dict.fromkeys([*pending_review, *(path for path in original_risk['pending_review']
                                                               if path in applicable)]))
        risk_review = risk_review or original_risk.get('review_ref')
    reviewed = set(params.pop('reviewed_unchanged', []))
    chosen = dict((base or {}).get('market_sources', {}))
    updated_sources = params.pop('market_sources', {})
    if support and updated_sources:
        raise ValueError('independent public risk feedback only updates the risk event')
    chosen.update(updated_sources)
    expiries = dict((base or {}).get('valid_until', {}))
    basis = (base or {}).get('basis', {})
    if support is None:
        market, records, status, portfolio = validate_report_decisions(
            db, run, release, refs, complete=complete, whole_layout=True)
        public_copy = trading_public_report.for_report(db, run, target, market, base)
        chosen = public_copy['sources']
        reviewed.update(public_copy['reviewed'])
        changes = dict(changes)
        for path in public_copy['edited']:
            name, item = path.split('.', 1)
            changes.setdefault(name, {})[item] = public_copy['sections'][name][item]
        source_times = report_judgement_times(market, records, portfolio)
        # A fresh hedge or portfolio revision may postdate the initial assessment.
        # Keep preview and freeze on the same inputs, without rolling any expiry.
        assessed_at = max(assessed_at, *source_times.values(), key=utc)
        if utc(assessed_at) > utc(run['known_at']):
            raise Conflict('refresh the report after the adopted decisions are available')
        allocation_edits = changes.get('allocation', {})
        if not isinstance(allocation_edits, dict):
            raise ValueError('allocation changes must be keyed by subject')
        allocation_edits = dict(allocation_edits)
        position_key = trading_policy.POSITION_SUBJECT
        position = records.get(position_key)
        if position_key in allocation_edits and (not position or not isinstance(allocation_edits[position_key], dict)):
            raise ValueError('a position explanation needs the adopted member and its bound reasoning')
        position_edit = allocation_edits.pop(position_key, None)
        members, terms = report_allocation(records, status, base, allocation_edits)
        basis = report_basis(db, run, market, records, chosen,
                             (portfolio or {}).get('payload'))
        from .trading_report_inputs import add_spot_decision, allocation_changes
        changes['allocation'] = allocation_changes(base, allocation_edits, terms, basis, records, portfolio,
                                                  correction=purpose == 'CORRECTION', assessed_at=assessed_at)
        add_spot_decision(portfolio, public_copy['sections'], members, terms, changes['allocation'])
        reviewed.difference_update('allocation.' + subject for subject, record in records.items()
                                   if subject in changes['allocation'] and record['payload']['result'].get('comparison_at_price'))
        market_end = market['payload']['result']['valid_until']
        expiries = {section + '.' + entry: market_end for section, (_, entries) in trading_report.SECTIONS.items()
                    for entry in entries}
        for subject, record in records.items():
            expiries['allocation.' + subject] = record['payload']['result']['valid_until']
        budgets = [expiries['allocation.' + subject] for subject, record in records.items()
                   if record['payload']['policy']['kind'] == 'MONTHLY']
        expiries['allocation.cash'] = min(budgets, key=millis, default=market_end)
        if 'spot' in terms:
            expiries['allocation.spot'] = trading_portfolio.spot_expiry(portfolio, market_end)
        if position:
            if position_edit is not None or delivery.position_action(position) != 'NO_POSITION':
                from .trading_report_inputs import position_explanation, prior_position
                previous = prior_position(db, target, position, run['known_at'])
                explanation = position_explanation(position, previous, position_edit, material_quotes=position_quotes)
            line = delivery.explained_position(position, explanation)
            marked = (base or {}).get('pending_review', {}).get('allocation.' + trading_policy.POSITION_SUBJECT)
            position_reviewed = bool(marked and position['known_ms'] > millis(marked))
        elif trading_policy.POSITION_SUBJECT in status['unavailable']:
            source_times['allocation.' + position_key] = assessed_at
            expiries['allocation.' + position_key] = market_end
            line = 'BTC 对冲参考待核，当前缺少基于本轮实际持仓的有效建议。'
    elif base:
        expired = [path for path, end in expiries.items()
                   if millis(end) <= millis(assessed_at) and path not in base['pending_review']]
        revised = delivery.revised_allocations(db, target, base, risk_review, assessed_at) if risk_review else []
        pending_review = list(dict.fromkeys([*pending_review, *expired, *revised]))
    body, document = trading_report.compose(base, changes, assessed_at, line, limited=support is not None,
                                            members=members, pending_review=pending_review,
                                            event_ref=params.get('event_ref'), position_reviewed=position_reviewed,
                                            risk_valid_until=support['valid_until'] if support else None,
                                            source_times=source_times, reviewed_unchanged=reviewed,
                                            risk_event_at=original_risk['assessed_at'] if original_risk else None)
    if support and risk_review:
        document['risk_updates'] = [{**row, 'review_ref': risk_review}
                                    if row['event_ref'] == support['event_ref'] else row
                                    for row in document['risk_updates']]
    if support is None and base and base['seeded']:
        affected = {path for path, digest in basis.items() if base.get('basis', {}).get(path) != digest}
        edited = {section + '.' + key for section, items in changes.items() for key in items}
        position_path = 'allocation.' + trading_policy.POSITION_SUBJECT
        if position_path in affected and document['modules']['allocation'].get(trading_policy.POSITION_SUBJECT) != (
                base['modules']['allocation'].get(trading_policy.POSITION_SUBJECT)):
            edited.add(position_path)
        if reviewed - (affected - edited):
            raise ValueError('reviewed_unchanged must name an unchanged item with revised adopted inputs')
        missing = sorted(affected - edited - reviewed)
        if missing:
            raise Conflict('update or explicitly review the unchanged text against revised inputs: ' + ', '.join(missing))
        before = base['modules']['allocation']
        for subject, prior in base.get('allocation_terms', {}).items():
            if subject == trading_policy.POSITION_SUBJECT or subject not in terms or prior == terms[subject]:
                continue
            if subject not in changes.get('allocation', {}):
                raise Conflict('review the allocation entry for the changed adopted terms: ' + subject)
            # A new month can legitimately keep the exact same wording and amounts.
            fields = ('decision', 'amount', 'budget', 'currency')
            different_terms = subject == 'cash' or any(prior.get(k) != terms[subject].get(k) for k in fields)
            if different_terms and document['modules']['allocation'][subject] == before.get(subject):
                raise Conflict('the changed action or monetary terms need an updated allocation entry: ' + subject)
    elif reviewed:
        raise ValueError('reviewed_unchanged applies only when reviewing an existing regular edition')
    if support is None:
        document['public_copy_id'] = public_copy['copy_id']
        if public_copy.get('review_sources'):
            document['public_review_sources'] = public_copy['review_sources']
    elif risk_public_copy:
        document['risk_public_copy'] = risk_public_copy
    if legacy_public_review:
        document['legacy_public_review'] = legacy_public_review
    document['public_market'] = base['public_market'] if support else public_copy['market']
    if explanation:
        document['position_explanation'] = explanation
    if support is None:
        document['decision_display'] = True
        document['omit_budget_balance'] = trading_report.fully_allocated_budget(terms)
    elif base and base.get('decision_display'):
        document['decision_display'] = True
        document['omit_budget_balance'] = base.get('omit_budget_balance', False)
    if support is None and portfolio and portfolio['payload'].get('conclusion'):
        plan = portfolio['payload']
        choice = plan['choice']
        if choice['preferred'] != plan['conclusion'] or set(choice['members']) != set(plan['decisions']):
            raise Conflict('the portfolio headline must come from the complete adopted choice')
        headline = {'source': reference(portfolio), 'placement': 'lead', 'choice': choice,
                    'text': trading_report.choice_text(choice, document=document)}
        document['portfolio_conclusion'] = headline
        body = trading_report.render(document)
    measured = (set(base.get('account_assessed_members', ())) if support else
                {s for s, r in records.items() if r['payload'].get('account_basis')})
    if measured:
        document['account_assessed_members'] = sorted(measured)
    for subject, text in document['modules']['allocation'].items():
        trading_decisions.require_economic_reason(text, measured=subject in measured)
        if support is None and subject in measured:
            member = records[subject]['payload']
            if member['policy']['kind'] == 'TOPUP':
                from .trading_topup import check_conditional_funding
                check_conditional_funding(member['result']['topup'].get('cash', {}), text)
            spot = trading_accounts.adopted_spot_view(db, member)
            asset = trading_accounts.unbacked_spot(spot, [text])
            if asset:
                raise Conflict('attribute ' + asset + ' exposure in the allocation text to its verified spot balance or scheduled policy')
    document['allocation_terms'] = terms
    document['allocation_method'] = trading_decisions.ALLOCATION_METHOD
    if (base or {}).get('_excerpted_items'):
        document['used_displayed_base'] = True
    if support is None:
        for subject, member_terms in terms.items():
            trading_report.check_allocation_amounts(subject, document['modules']['allocation'][subject], member_terms,
                                                    allocation=terms)
    document['valid_until'] = expiries
    document['basis'] = basis
    document['market_sources'] = chosen
    if support is None:
        document['policy_version'] = trading_report.policy_binding(status, records)
    elif (base or {}).get('policy_version'):
        document['policy_version'] = base['policy_version']
    body = trading_report.render(document)
    if seed_sources:
        document['seed_sources'] = seed_sources
    return body, document, line, base, records if support is None else {}


def _assessment_summary(earlier):
    """An adopted intraday reason is already reader-facing until the report is frozen."""
    if (earlier and earlier.get('outcome') == 'REPORT_REQUIRED' and 'report_id' not in earlier
            and not earlier.get('correction_of') and earlier.get('reason_source') != 'ALLOCATION_COMPARISON'):
        return earlier['reason']


def _check_update_reason(adopted, authored, displayed):
    # The review can append a measured position comparison. Only an actual
    # assessment-led paragraph can conflict with the writer's selected text.
    if adopted and displayed and authored not in (adopted, displayed):
        raise Conflict('盘中首段已采用本轮应发评估，当前 reason 与实际首段不同。'
                       '沿用时核 w.feedback_assessment.reason。实质漏项在冻结前按原证据修订评估，再取 h.writing()。'
                       '勿为措辞重复评估、采用组合或替稿。')


def _update_assessment_ref(assessment, base_id, status):
    """Bind a reusable first paragraph to its exact assessment and current notices."""
    ids = status.get('due_obligation_ids')
    if (not base_id or not _assessment_summary(assessment) or not ids or
            any(status.get(k) for k in ('daily_due', 'first_report_due', 'dispatch_blocked',
                                        'readback_required', 'pending', 'reconcile'))):
        return None
    selected = {}
    for row in status['obligations']:
        key = row['obligation_id']
        if key not in ids:
            continue
        change = row.get('change') or {}
        if (row.get('kind') != 'UPDATE' or row.get('status') != 'OPEN'
                or change.get('base_report_id') != base_id
                or change.get('impact') not in ('PLAN', 'RISK', 'VALUE') or key in selected):
            return None
        selected[key] = row
    if len(selected) == len(ids):
        return fingerprint(encode({'assessment': assessment, 'base': base_id, 'notices': selected}))


def _check_update_assessment(expected, assessment, status, chosen, params):
    if (not expected or expected != _update_assessment_ref(assessment, params['base_report_id'], status)
            or chosen != set(status['due_obligation_ids']) or _assessment_summary(assessment) != params['reason']):
        raise Conflict('盘中评估、原实收或应发范围有变化。重读本轮反馈和原义务，核变化后再预览。')


def _scoped_feedback(assessment, base, portfolio, *, require_current=False):
    """A reason for keeping a displayed risk or source is scoped to one exact pair."""
    if not assessment:
        return assessment

    def current(row):
        return bool(base and portfolio and row.get('base_report_id') == base['report_id']
                    and row.get('portfolio') == portfolio)

    chosen = dict(assessment)
    if 'unchanged_spot_risk' in chosen and not current(chosen['unchanged_spot_risk']):
        del chosen['unchanged_spot_risk']
    if 'unchanged_monthly_sources' in chosen:
        rows = chosen.pop('unchanged_monthly_sources')
        kept = [row for row in rows if current(row.get('basis') or {})]
        if kept:
            chosen['unchanged_monthly_sources'] = kept
    if (require_current and portfolio and chosen != assessment
            and assessment.get('outcome') == 'REPORT_REQUIRED' and 'report_id' not in assessment):
        raise Conflict('采用组合或实收底稿已变。用 h.checks() 核新版现货风险和定投依据，'
                       '再用 h.assess 复评应发范围和理由。不要重交组合或沿用旧复核。')
    return chosen


def report_feedback_assessment(db, run, snapshot, *, reason, purpose, support, base, event, obligations, decisions):
    """Bind the author's reason for sending to the reviewed sources available at freeze time."""
    portfolio = next((ref for ref in decisions if ref['object_id'] == trading_portfolio.OBJECT_ID), None)
    earlier = _scoped_feedback(snapshot.get('feedback_assessment'), base, portfolio,
                               require_current=purpose in ('UPDATE', 'DAILY')) or {}
    if earlier.get('outcome') == 'REPORT_REQUIRED' and 'report_id' not in earlier:
        chosen = {**earlier, 'recorded_by': 'ASSESS_FEEDBACK'}
    else:
        # The public judgement already owns its historical observations.
        # A new report cannot turn an expired decision book into a live quote.
        if support:
            evidence = [{'type': 'BLOB', 'digest': support['event_ref']}]
        else:
            market = reference(frozen_market(db, run))
            if market != _assessment_binding(snapshot):
                raise Conflict('freeze this report against the same independently assessed public judgement')
            evidence = [{'type': 'ENTITY', **market}]
        chosen = {'outcome': 'REPORT_REQUIRED', 'reason': plain(reason, 'why this report is due'),
                  'evidence': public_evidence(db, evidence, run=run), 'decided_at': run['known_at'], 'recorded_by': 'REPORT_FREEZE'}
        for key in ('unchanged_spot_risk', 'unchanged_monthly_sources'):
            if earlier.get(key):
                chosen[key] = earlier[key]
    if event:
        chosen['event_ref'] = event
        if purpose == 'CORRECTION' and event.startswith('trading/report/'):
            chosen['correction_of'] = event
        digest = event.removeprefix('sha256:')
        if (db.metadata('trading.public.' + digest) and not any(
                ref['type'] == 'BLOB' and ref['digest'].removeprefix('sha256:') == digest for ref in chosen['evidence'])):
            event_source = public_evidence(db, [{'type': 'BLOB', 'digest': digest}], run=run)
            chosen['evidence'] = [*chosen['evidence'], *event_source]
    return {**chosen, 'purpose': purpose, 'base_report_id': (base or {}).get('report_id'),
            'obligation_ids': sorted(obligations), 'decisions': decisions}


def _unsent_risk(status, item):
    return bool(not status.get('dispatch_blocked') and not status.get('readback_required')
                and item.get('support') and item.get('document', {}).get('limited') and item.get('publication')
                and item.get('receiver', item['destination']) == status.get('receiver')
                and item['status'] == 'PENDING' and item['attempt_count'] == 0 and item['attempt'] is None
                and not any(item.get(k) for k in (
                    'superseded_by', 'unconfirmed', 'receipt', 'transport', 'partial_readback')))


def _prior_risk(status, run):
    # Only a newly adopted full review can replace this unattempted draft.
    if len(status.get('pending', ())) != 1 or status.get('reconcile'):
        return
    old, = status['pending']
    if (old['run_ref'] != run['ref'] and _unsent_risk(status, old)
            and old['obligation_ids'] and set(old['obligation_ids']) <= set(status['due_obligation_ids'])):
        return {k: old[k] for k in ('report_id', 'obligation_ids', 'reason', 'support', 'created_at')}


def _risk_publication(status, run, snapshot):
    """Return only dispatch metadata for a live, reviewed public risk edition.

    Keep inherited personal text out of the unadopted view. An actual
    attempt must still pass the original destination and publication checks.
    """
    assessment = snapshot.get('feedback_assessment') or {}
    if not snapshot.get('market_binding') or assessment.get('outcome') != 'REPORT_REQUIRED':
        return
    pending = [p for p in status.get('pending', ()) if p['report_id'] == assessment.get('report_id')]
    if len(pending) != 1:
        return
    item, = pending
    support = item.get('support') or {}
    if (item['run_ref'] != run['ref'] or item.get('feedback_assessment') != assessment
            or not support.get('valid_until') or millis(support['valid_until']) <= millis(run['known_at'])
            or not _unsent_risk(status, item)):
        return
    return {'receiver': status['receiver'], 'draft': {k: item[k] for k in (
        'report_id', 'run_ref', 'status', 'attempt_count', 'attempt', 'publication', 'body_hash')}}


def _own_display(status, snapshot):
    last = status.get('last_delivered') or {}
    if last.get('receipt_ref') and any(item['report_id'] == last['report_id']
                                        for item in snapshot.get('confirmed_reports', ())):
        return {k: last[k] for k in ('report_id', 'receipt_ref')}


def feedback(db, run, release, action, params):
    from . import trading_delivery as delivery, trading_risk_seed
    target = destination(db)
    if action == 'receiver':
        if params.pop('expected_destination') != target or not material(db, run).get('market_binding'):
            raise Conflict('bind the approved private channel after freezing the current market')
        if params.keys() - {'attempt_id', 'report_id', 'proof', 'creation_marker'}:
            raise ValueError('use the full-chat receipt and native readback only')
        return delivery.rotate_receiver(db, target, run_ref=run['ref'], **params)
    if action == 'record_delivery':
        snapshot = material(db, run)
        if params['action'] == 'CONFIRM_ARCHIVED':
            attempt = params['receipt'].get('attempt_id')
            prior = db.metadata(delivery._archive_confirmation_key(params['report_id'], attempt))
            result = delivery.reconcile_archived(db, destination=target,
                                                 report_id=params['report_id'], receipt=params['receipt'])
        else:
            original = delivery.get(db, report_id=params['report_id'])
            if original['destination']['thread_id'] != target['thread_id']:
                raise Conflict('recover the original report using its original approved destination')
            if params['action'].endswith('_NOTICE'):
                return delivery.publication.record_notice(db, original, params['action'], params['receipt'], run['ref'])
            prior = original['status'] == 'DELIVERED'
            result = delivery.record(db, **params)
        if result['status'] != 'DELIVERED':
            return result
        # Keep only pointers. A later review can replace feedback_assessment in this same run.
        refs = snapshot.get('confirmed_reports', [])
        ref = {'report_id': result['report_id'], 'attempt_id': result['receipt']['attempt_id']}
        if not prior and ref not in refs:
            snapshot = {**snapshot, 'confirmed_reports': [*refs, ref]}
            db.metadata(material_key(run['ref']), snapshot, write=True)
        if not prior and params['action'] == 'CONFIRM':
            if result.get('document', {}).get('purpose') in {'UPDATE', 'DAILY'}:
                if closed := delivery.reconcile_revised_updates(db, target, result['receipt']['checked_at']):
                    db.metadata(material_key(run['ref']), {**snapshot, 'withdrawn_updates': [
                        *snapshot.get('withdrawn_updates', []), *closed]}, write=True)
                delivery.reconcile_covered_updates(db, target, result['receipt']['checked_at'], confirmed=result)
            delivery.reconcile_direction_updates(db, target, result['receipt']['checked_at'], confirmed=result)
        return {**result, 'receipt_link': delivery.receipt_link(result, run['ref'], target),
                **({'notification': delivery.publication.notification(db, result['report_id'])}
                   if result.get('publication') else {})}
    if action == 'review_public_baseline':
        if not material(db, run).get('market_binding'):
            raise Conflict('review the original personal display only after the public market stage')
        return trading_public_report.review_baseline(db, target, **params)
    if action == 'feedback':
        if 'receipt_links' in params:
            if set(params) != {'receipt_links'} or params['receipt_links'] is not True:
                raise ValueError('request confirmed links separately with receipt_links=true')
            refs = material(db, run).get('confirmed_reports', [])
            return delivery.confirmed_links(db, refs, run['ref'], target)
        if 'publication_notices' in params:
            if set(params) != {'publication_notices'} or params['publication_notices'] is not True:
                raise ValueError('read notices separately for pages confirmed by this run')
            snapshot = material(db, run)
            if not snapshot.get('market_binding'):
                raise Conflict('freeze the independent market before checking a personal notice')
            return delivery.publication_notices(db, snapshot.get('confirmed_reports', ()), run['ref'], target, run['known_at'])
        if params.get('public_writing_inputs'):
            if set(params) != {'public_writing_inputs'}:
                raise ValueError('request public author inputs separately')
            snapshot = material(db, run)
            market = (frozen_market(db, run) if snapshot.get('market_binding')
                      else trading_decisions.current_market(db, MARKET))
            base = delivery.report_base(db, target)
            return trading_public_report.context(db, target, market, base, run=run, snapshot=snapshot) if market else {
                'market': None, 'base_report_id': (base or {}).get('report_id'), 'copy_ready': False}
        if params.get('risk_seed_inputs'):
            if set(params) != {'risk_seed_inputs'}:
                raise ValueError('request public risk seed inputs separately')
            material(db, run)
            base = delivery.report_base(db, target)
            needed = not (delivery.economic_edition(base) and base.get('public_market'))
            return {'base_report_id': base['report_id'] if base else None, 'needs_public_seed': bool(needed),
                    'public': trading_risk_seed.public_source(db, base) if needed else None,
                    'pending_public_risks': delivery.pending_public_risks(db, target),
                    **trading_public_report.legacy_inputs(db, target, base)}
        if 'attempt' in params:
            if set(params) != {'attempt'}:
                raise ValueError('request a single original attempt separately')
            if not material(db, run).get('market_binding'):
                raise Conflict('freeze the independent market before reading a personal report attempt')
            return delivery.attempt_review(db, destination=target, run_ref=run['ref'], attempt=params['attempt'])
        if 'before_report_id' in params and 'decision_id' not in params:
            raise ValueError('name the decision whose earlier display is needed')
        if not material(db, run).get('market_binding'):
            if params:
                raise Conflict('freeze the independent market before reading delivered decisions')
            before = delivery.context(db, destination=target, at=run['known_at'])
            return {'day': before['day'], 'daily_due': before['daily_due'],
                    'base_report_id': (delivery.report_base(db, target, identity_only=True) or {}).get('report_id'),
                    'outstanding_feedback': len(before['obligations']),
                    'outstanding_attempts': len(before['reconcile']),
                    **({'dispatch_blocked': {'code': before['dispatch_blocked']['code'], 'ready_to_send': False}}
                       if before.get('dispatch_blocked') else {})}
        market = frozen_market(db, run)
        if not params or set(params) == {'writing_inputs'} or 'decision_id' in params:
            joint = trading_portfolio.current(db)
            ready = (trading_portfolio.effective(joint, run['known_at'])
                     and joint['payload']['market'] == reference(market))
            reviewed_states = {}
            if ready:
                refs = [reference(market), reference(joint), *joint['payload']['decisions'].values()]
                try:
                    validate_report_decisions(db, run, release, refs, whole_layout=True, reviewed_states=reviewed_states)
                except ValueError:
                    ready = False
            if not ready:
                # The prior destination copy is an editorial input after adoption. Recovery still addresses
                # its exact report/attempt via the original endpoints. The public-only view remains available.
                status = delivery.context(db, destination=target, at=run['known_at'])
                base_id = delivery.report_base(db, target, identity_only=True) or {}
                result = {'day': status['day'], 'daily_due': status['daily_due'], 'base_report_id': base_id.get('report_id'),
                          'due_obligation_ids': status['due_obligation_ids'], 'outstanding_feedback': len(status['obligations']),
                          'outstanding_attempts': len(status['reconcile']), 'previous_display': None,
                          'pending_report_ids': [item['report_id'] for item in status.get('pending', ())],
                          'reconcile_report_ids': [item['report_id'] for item in status['reconcile']],
                          'writing_inputs': {'allocation': {'status': 'NEEDS_ADOPTION'}}}
                # Expose only a failed member of this exact decision. Neither a
                # draft nor the earlier destination copy is available here.
                for subject, state in reviewed_states.items():
                    if state['status'] not in {'CURRENT', 'UNRESOLVED'}:
                        result['writing_inputs']['allocation']['review_required'] = {
                            'portfolio': reference(joint), 'subject': subject, 'status': state['status'],
                            **({'policy_issue': state['policy_issue']} if state.get('policy_issue') else {})}
                        break
                result.update({k: status[k] for k in ('dispatch_blocked', 'readback_required') if k in status})
                if not params:
                    # A current public risk report can be reviewed independently.
                    # No text or dispatch grant is included in this projection.
                    snapshot = material(db, run)
                    if ready_risk := _risk_publication(status, run, snapshot):
                        result['risk_publication'] = ready_risk
                    if own_display := _own_display(status, snapshot):
                        result['last_delivered'] = own_display
                    # A pending readback belongs to its original publication.
                    result['notifications'] = [
                        {k: item[k] for k in ('report_id', 'attempt_id', 'receiver', 'page_ref',
                                             'state', 'anchor_ref', 'started_at', 'run_ref')}
                        for item in status['notifications'] if item['state'] in ('SENDING', 'ACCEPTED')]
                if not params and (notice := delivery.spot_display_review(db, status['reconcile'])):
                    result['spot_display_review'] = notice
                if 'decision_id' in params:
                    result['previous_display'] = delivery.previous_display(db, destination=target, at=run['known_at'], **params)
                    if params['decision_id'].startswith(trading_decisions.PERSONAL_PREFIX):
                        subject = params['decision_id'][len(trading_decisions.PERSONAL_PREFIX):]
                        owner = trading_policy.confirmed_scope_end(db, subject)
                        if owner:
                            result['recorded_scope_end'] = {'policy': reference(owner), 'reason': owner['payload']['ended_reason']}
                return result
        base = delivery.report_base(db, target)
        edition = {**delivery.receiver(db, target),
                   'base_report_id': base['report_id'] if base else None, 'report_base': base,
                   'feedback_assessment': material(db, run).get('feedback_assessment'),
                   'legacy_public_digests': trading_public_report.legacy_digests(base)}
        if not params or set(params) == {'writing_inputs'}:
            prior = edition['feedback_assessment']
            if (prior and prior.get('outcome') == 'REPORT_REQUIRED' and 'report_id' not in prior
                    and _scoped_feedback(prior, base, reference(joint)) != prior):
                edition['assessment_recheck'] = '原复核的组合或底稿已变。先核 h.checks() 的最新差异并用 h.assess 复评，再取 h.writing()。'
        if params.pop('writing_inputs', False):
            if params:
                raise ValueError('request the report writing inputs separately from prior decision displays')
            from .trading_report_inputs import previous_display, prior_position, writing_inputs
            # A correction, a position notice and the daily edition can all
            # be due. Bind the authoring view to one current set of obligations.
            status = delivery.context(db, destination=target, at=run['known_at'])
            edition.update({k: status[k] for k in ('daily_due', 'obligations', 'due_obligation_ids', 'dispatch_blocked', 'readback_required')
                            if k in status})
            if following := delivery.separate_report(db, target, status, run['known_at']):
                edition['separate_report'] = following
            edition['pending_report_ids'] = [p['report_id'] for p in status['pending']]
            if prior_risk := _prior_risk(status, run):
                edition['prior_risk'] = prior_risk
            edition['reconcile_report_ids'] = [p['report_id'] for p in status['reconcile']]
            portfolio = joint
            due = delivery.allocation_correction(db, base, portfolio, reference(market))
            if due:
                edition['allocation_correction_due' if due.get('policy_scope') else 'monthly_comparison_due'] = due
            records = {}
            if portfolio and portfolio['payload']['market'] == reference(market):
                objects = Entities(db)
                for subject, ref in portfolio['payload']['decisions'].items():
                    record = objects.get(ref['kind'], ref['object_id'])
                    if record and reference(record) == ref and not trading_decisions.assessment_gap(record['payload']):
                        records[subject] = record
            position = report_hedge(db, run, release, market)
            revisions = delivery.draft_basket_revisions(db, target, run['ref'], status,
                                                         edition.get('base_report_id'), records)
            prior = direction = None
            if position:
                prior = prior_position(db, target, position, run['known_at'])
                direction = delivery.position_line(position, transition=delivery.position_transition(position, prior))
                revisions.update(delivery.draft_revisions(db, target, run['ref'], status,
                                                          edition.get('base_report_id'), position, prior))
            if revisions:
                edition['prior_revisions'] = revisions
            elif not due and not edition.get('separate_report') and not edition.get('assessment_recheck'):
                binding = _update_assessment_ref(edition['feedback_assessment'], edition['base_report_id'], status)
                if binding:
                    edition['update_assessment_ref'] = binding
            inputs = writing_inputs(market, portfolio, records, direction, prior, hedge=position, base=base)
            if base and not edition.get('due_obligation_ids'):
                edition['change_options'] = _change_options(inputs)
            return {**edition, 'previous_display': previous_display(base), 'writing_inputs': inputs}
        # Only the adopted personal view exposes the original text for cross-run recovery.
        before = {**delivery.context(db, destination=target, at=run['known_at'], readback=not params), **edition}
        if not params:
            if notice := delivery.spot_display_review(db, before['reconcile']):
                before['spot_display_review'] = notice
            # Only the complete view reached after validation above has an
            # adopted portfolio. Identify the exact edition used for diffs.
            before['portfolio_binding'] = reference(joint)
            policies, policy_status = run_policies(db, run, release, account_ref=trading_accounts.run_reference(db, run))
            hedge = hedge_context(db, run, policies, policy_status, market)
            if hedge.get('policy'):
                reviewed_states[trading_policy.POSITION_SUBJECT] = hedge['review']
                if hedge['review'].get('status') in ('CURRENT', 'UNRESOLVED'):
                    comparison = delivery.hedge_comparison(db, target, base, hedge.get('current'),
                                                           reference(market), run['known_at'])
                    if comparison:
                        before['hedge_comparison'] = comparison
            history = _history_scope(db, run, market, joint, base, reviewed_states)
            if history:
                before['history_scope'] = history
            spot_review = _current_spot_review(edition['feedback_assessment'], base, joint, reference(market))
            if spot_review:
                before['spot_risk_reviewed'] = True
            if risk := delivery.response_update(db, target, base, joint, reference(market)):
                before['portfolio_risk_update'] = risk
            before['allocation_updates'] = delivery.allocation_updates(
                db, base, joint, reference(market), unchanged_spot_risk=spot_review, compare=True)
            before['allocation_updates'] = delivery.reviewed_monthly_updates(
                before['allocation_updates'], (edition['feedback_assessment'] or {}).get('unchanged_monthly_sources'))
            if any(item['change']['path'] == 'allocation.spot' and item['change']['impact'] == 'RISK'
                   for item in before['allocation_updates']):
                before['spot_risk_comparison'] = delivery.spot_risk_comparison(base, joint)
            missing = delivery.allocation_correction(db, base, joint, reference(market))
            if missing:
                before['allocation_correction_due' if missing.get('policy_scope') else 'monthly_comparison_due'] = missing
        if 'decision_id' in params:
            before['previous_display'] = delivery.previous_display(db, destination=target, at=run['known_at'], **params)
            from .trading_decisions import PERSONAL_PREFIX
            if params['decision_id'].startswith(PERSONAL_PREFIX):
                subject = params['decision_id'][len(PERSONAL_PREFIX):]
                owner = trading_policy.confirmed_scope_end(db, subject)
                if owner:
                    before['recorded_scope_end'] = {'policy': reference(owner), 'reason': owner['payload']['ended_reason']}
        return before
    if action in ('report', 'preview_report'):
        purpose = params.pop('purpose')
        bound = params.pop('update_assessment_ref', None)
        if bound is not None and (purpose != 'UPDATE' or params.keys() & {'change', 'event_ref', 'supersedes'}):
            raise ValueError('只在同一批普通盘中变化沿用应发理由。独立事件、替代和更正需另写理由。')
        change = params.pop('change', None)
        if change is not None and purpose != 'UPDATE':
            raise ValueError('a decision comparison is for an ordinary intraday update')
        if purpose not in ('DAILY', 'UPDATE', 'RISK', 'CORRECTION'):
            raise ValueError('report purpose must describe the actual feedback responsibility')
        refs = params['decisions']
        advice = None
        if refs:
            advice = report_hedge(db, run, release, frozen_market(db, run))
            if advice and reference(advice) not in refs:
                refs = [*refs, reference(advice)]
                params['decisions'] = refs
        complete = params.pop('complete', purpose == 'DAILY')
        validity = params.pop('valid_until', None)
        if purpose == 'DAILY' and not complete:
            raise ValueError('a daily report requires the complete applicable decisions')
        event = params.get('event_ref')
        displayed_correction = purpose == 'CORRECTION' and isinstance(event, str) and event.startswith(delivery.REPORT)
        support = None
        risk_source = None
        presentation = params.pop('presentation', None)
        if purpose == 'RISK' and not refs and not complete:
            if presentation is not None:
                raise ValueError('the limited public event leads with its verified risk; it cannot select portfolio text')
            if validity is None:
                raise ValueError('limited public risk feedback needs its own useful lifetime')
            support = risk_support(db, run, params['event_ref'], validity, assessed_at=params['assessed_at'])
            if any(params.get(key) for key in ('obligation_ids', 'legacy_coverage', 'decision_coverage')):
                raise Conflict('independent public risk feedback has only its own public event obligation')
            if params.get('supersedes'):
                old = delivery.get(db, report_id=params['supersedes']['report_id'])
                if (old['destination'] != target
                        or (old.get('support') or {}).get('event_ref') != support['event_ref']):
                    raise Conflict('limited risk feedback can only replace the same outstanding public event')
        if support is not None:
            edits = params['changes']
            if (not isinstance(edits, dict) or set(edits) != {'risks'} or not isinstance(edits['risks'], dict)
                    or set(edits['risks']) != {'conditions'}):
                raise ValueError('a verified public risk can only submit its event note')
            risk_source = edits['risks']['conditions']
            risk_text = trading_public_report.risk_text(db, run, target, support, risk_source,
                                                        assessed_at=params['assessed_at'])
            params['changes'] = {'risks': {'conditions': risk_text}}
            # Show the same verified event once. Splitting at the first
            # paragraph repeated the entire lead again in the risks section.
            presentation = {'lead': {'path': 'risk_updates.' + event, 'quote': risk_text.strip()}}
        obligations = set(params.pop('obligation_ids', []))
        open_notices = {}
        changed_notices = []
        daily_update = False
        if purpose in ('DAILY', 'UPDATE') or (displayed_correction and obligations):
            context = delivery.context(db, destination=target, at=run['known_at'])
            if bound is not None:
                _check_update_assessment(bound, material(db, run).get('feedback_assessment'),
                                         context, obligations, params)
            daily_update = purpose == 'UPDATE' and complete and context['daily_due']
            if purpose == 'DAILY' and not context['daily_due']:
                raise Conflict('the daily feedback has a confirmed receipt already')
            open_notices = {item['obligation_id']: item for item in context['obligations']}
            if obligations - open_notices.keys():
                raise Conflict('use the outstanding feedback for this destination')
            if purpose == 'UPDATE' and not obligations and event:
                obligations.update(key for key, item in open_notices.items() if event == item['trigger_ref'])
            changed_notices = [open_notices[key] for key in sorted(obligations) if open_notices[key].get('change')]
        manual = params.get('decision_coverage') or {}
        if not isinstance(manual, dict) or any(isinstance(v, dict) and ('replaces_draft' in v or 'reviewed_position' in v)
                                               for v in manual.values()):
            raise ValueError('use original obligation ids and displayed excerpts. The service binds draft replacements.')
        replacement = params.get('supersedes') or {}
        renewed = {}
        if advice and replacement and changed_notices and purpose in ('UPDATE', 'DAILY'):
            draft_id = replacement.get('report_id')
            prior_base = delivery.report_base(db, target)
            for index, item in enumerate(changed_notices):
                if not prior_base or item.get('report_id') != draft_id:
                    continue
                revised = delivery.revised_position_risk(db, item, draft_id, advice, prior_base['report_id'])
                if revised:
                    revised = checked_change(db, target, prior_base, advice, revised)
                    if change is not None and change != revised:
                        raise Conflict('use the adopted replacement risk against the same received edition')
                    key = item['obligation_id']
                    if key in manual and manual[key] != {'excerpt': revised['after']}:
                        raise Conflict('omit coverage of the replaced risk. The exact adopted risk will be verified.')
                    changed_notices[index] = {**item, 'change': revised}
                    renewed[key] = {'replaces_draft': draft_id, 'excerpt': revised['after']}
        risk_quotes = []
        if advice and not support and params.get('assessed_at') and purpose in ('UPDATE', 'DAILY'):
            for item in changed_notices:
                key = item['obligation_id']
                if key in manual or key in renewed:
                    continue
                revised = delivery.reviewed_position(db, item, target, advice, params['assessed_at'])
                if revised:
                    renewed[key] = {'reviewed_position': revised}
                    risk_quotes.extend(trading_report.sentences(revised['risk']))
        if renewed:
            params['decision_coverage'] = {**manual, **renewed}
        changes_to_show = [item['change'] for item in changed_notices
                           if 'reviewed_position' not in renewed.get(item['obligation_id'], {})]
        if change:
            changes_to_show.append(change)
        position_quotes = risk_quotes + [item['after'] for item in changes_to_show
                           if isinstance(item, dict) and item.get('path') == 'allocation.' + trading_policy.POSITION_SUBJECT
                           and isinstance(item.get('after'), str) and item['after'].strip()]
        expected_copy = params.pop('public_copy_id', None)
        if support and expected_copy is not None:
            raise ValueError('the public event uses its own evidence and edition')
        recovery = dict(params) if support else None
        risk_review = risk_source.get('review_ref') if isinstance(risk_source, dict) else None
        try:
            body, document, position_line, base, records = compose_report(
                db, run, release, target, refs, support, complete, params, purpose=purpose,
                position_quotes=position_quotes, risk_review=risk_review)
        except (trading_risk_seed.SeedPending, trading_public_report.LegacyReviewRequired) as gap:
            if support is None:
                raise
            if action == 'preview_report':
                return {'status': 'AWAITING_REPORT_BASIS', 'missing': str(gap)}
            return delivery.defer_public_risk(db, target, support, recovery, str(gap), review_ref=risk_review)
        if support is None and ((action == 'report' or expected_copy is not None)
                                and expected_copy != document['public_copy_id']):
            raise Conflict('preview the current public copy, then submit its public_copy_id')
        document['purpose'] = purpose
        if action == 'preview_report' and purpose in ('UPDATE', 'DAILY'):
            cited = next((ref for ref in refs if ref['object_id'] == trading_portfolio.OBJECT_ID), None)
            _scoped_feedback(material(db, run).get('feedback_assessment'), base, cited, require_current=True)
        due = None
        if support is None and base and purpose != 'RISK':
            due = delivery.allocation_correction(db, base, trading_portfolio.current(db), document['public_market'])
            if due and (not displayed_correction or event != due['report_id']):
                raise Conflict('the adopted allocation corrects a confirmed display; use purpose=CORRECTION and event_ref='
                               + due['report_id'] + ' with the latest base_report_id, and explain the corrected fact')
        if displayed_correction:
            delivery.check_displayed_correction(db, target, params.get('supersedes'), event)
            document['corrects'] = event
            explanation = plain(params['reason'], 'what the original report got wrong and the corrected arrangement')
            if support is None and base and due and (
                    due.get('planning_correction') or due.get('wallet_correction') or due.get('financing_correction')
                    or due.get('spot_timing') or due.get('rate_timing') or due.get('scenario_scope')):
                explanation = due['reason']
            document['correction_reason'] = explanation
        if presentation is not None:
            document = trading_report.present(document, presentation)
        if presentation is not None or displayed_correction or document.get('decision_display'):
            body = trading_report.render(document)
        direct_notice = None
        if purpose == 'UPDATE':
            if change is not None and not obligations:
                source = next((ref for ref in refs if ref['digest'] == event and
                               (ref['object_id'] != trading_portfolio.OBJECT_ID or change.get('path') == 'allocation.spot')), None)
                if source is None:
                    raise ValueError('bind the intraday change to its adopted market or member decision')
                record = Entities(db).get(source['kind'], source['object_id'], version=source['version'])
                change = checked_change(db, target, base, record, change)
                subject = 'spot' if record['object_id'] == trading_portfolio.OBJECT_ID else record['payload']['subject']
                direct_notice = {'decision': source, 'subject': subject, 'trigger_ref': event, 'change': change}
                if subject == trading_policy.POSITION_SUBJECT:
                    direct_notice['scope'] = 'DIRECTION'
            if not obligations and direct_notice is None and not daily_update:
                raise Conflict('no material feedback is due. For an actual change use event_ref of the adopted '
                               'decision digest and change {base_report_id,path,before,after,impact}, '
                               'or cite the original verified plan execution obligation')
            if direct_notice:
                notice_id, _ = delivery._notice_identity(
                    db, {**direct_notice, 'kind': purpose, 'destination': target}, target)
                changed_notices.append({**direct_notice, 'obligation_id': notice_id})
            direction_due = (advice and (document.get('position_explanation') or {}).get('decision') == reference(advice)
                             and any(open_notices[k].get('scope') == 'DIRECTION'
                                     and open_notices[k].get('subject') == trading_policy.POSITION_SUBJECT
                                     and not open_notices[k].get('change')
                                     for k in obligations if k in open_notices))
            if base and not daily_update and (changed_notices or direction_due):
                from .trading_report_inputs import intraday_presentation
                other_subjects = {open_notices[k]['subject'] for k in obligations if k in open_notices and not open_notices[k].get('change')}
                earlier = material(db, run).get('feedback_assessment') or {}
                authored = plain(params['reason'], 'what changed and why it affects this arrangement')
                adopted = _assessment_summary(earlier)
                summary = adopted or authored
                if direction_due:
                    # Automatic hedge notices lack an explicit changed excerpt. Retain all adopted modules
                    # and show the reason once even when two repricings are covered by the same final edition.
                    comparison = delivery.position_update_basis(db, target, base, advice, run['known_at'])
                    if comparison and comparison not in summary:
                        summary = summary + ' ' + comparison
                    document['change_summary'] = summary
                if changed_notices:
                    intraday_presentation(db, document, base, changed_notices, frozen_market(db, run), other_subjects,
                                          reason=summary)
                _check_update_reason(adopted, authored, document.get('change_summary'))
                body = trading_report.render(document)
        if support is None:
            from .trading_report_inputs import consolidate_allocation, consolidate_observations
            coverage = params.get('decision_coverage') or {}
            protected = delivery.absorbed_spot_changes(db, document, changed_notices, refs, body)
            reduced = consolidate_allocation(document, records, protected, coverage)
            if consolidate_observations(document, protected, coverage) or reduced or len(protected) != len(changed_notices):
                body = trading_report.render(document)
        bound_directions = {}
        if not support and document.get('portfolio_conclusion'):
            lead = document['portfolio_conclusion']
            manual = params.get('decision_coverage') or {}
            if not isinstance(manual, dict):
                raise ValueError('key decision_coverage by obligation id')
            manual = manual.copy()
            for key in obligations:
                item = open_notices.get(key) or {}
                if (item.get('subject') == delivery.PORTFOLIO_RISK and key not in manual
                        and item.get('decision') != lead.get('source') and lead.get('choice')):
                    # Bind the exact successor phrase. The normal check below
                    # still verifies versions, provenance and actual display.
                    manual[key] = {'excerpt': trading_report.response_text(lead['choice'])}
            if manual:
                params['decision_coverage'] = manual
        if not support and (purpose == 'UPDATE' or displayed_correction) and position_line:
            manual = params.get('decision_coverage') or {}
            if not isinstance(manual, dict):
                raise ValueError('key decision_coverage by obligation id')
            bound_directions = delivery.repriced_coverage(
                db, run['ref'], (open_notices[k] for k in sorted(obligations) if k not in manual),
                refs, document, body, position_line)
            if bound_directions:
                params['decision_coverage'] = {**manual, **bound_directions}
        if purpose in ('DAILY', 'UPDATE'):
            obligations.update(item['obligation_id'] for item in delivery.covered_updates(
                context['obligations'], target, refs, document, body))
        if purpose == 'DAILY':
            for key in sorted(obligations):
                coverage = (params.get('decision_coverage') or {}).get(key)
                delivery._check_decision_coverage(db, open_notices[key], refs, body, coverage, position_line, document)
        elif purpose == 'UPDATE' or displayed_correction:
            for notice in changed_notices:
                if notice['change']['impact'] == 'PLAN_READY':
                    continue
                coverage = (params.get('decision_coverage') or {}).get(notice['obligation_id'])
                original = open_notices.get(notice['obligation_id'], notice)
                delivery._check_decision_coverage(db, original, refs, body, coverage, position_line, document)
        if not support:
            delivery.check_receiver_edition(delivery.receiver(db, target), document, complete)
            trading_fund_flows.check_report(db, document['public_market'], body)
        if bound is not None and document.get('change_summary') != params['reason']:
            raise Conflict('原评估与本次盘中首段不同。核变化后的实际依据再预览。')
        if action == 'preview_report':
            if support:
                return {'base_report_id': document['base_report_id'], 'assessed_at': document['assessed_at'],
                        'risk_update': next(entry['text'] for entry in document['risk_updates']
                                            if entry['event_ref'] == support['event_ref'])}
            # This branch already knows the complete set of obligations. Other
            # paths can register a daily, direct or event obligation at freeze.
            if replacement and purpose == 'UPDATE' and not daily_update and direct_notice is None:
                old = delivery._by_id(db, replacement['report_id'], delivery.REPORT)
                delivery.check_replacement(old['payload'], target, document, sorted(refs, key=encode), obligations)
            layout = document.get('presentation') or {}
            return {'body': body, 'assessed_at': document['assessed_at'],
                    'base_report_id': document['base_report_id'], 'public_copy_id': document['public_copy_id'],
                    'display': {'shortened': sorted(layout.get('shorten', {})),
                                'deduplicated': sorted(layout.get('deduplicated', {})),
                                'omit_budget_balance': bool(document.get('omit_budget_balance'))},
                    **({'position_line': position_line} if position_line else {}),
                    **trading_report.position_lead(document, position_line),
                    **({'covered_position_obligations': sorted(bound_directions)} if bound_directions else {}),
                    **({'reassessed_risks': sorted(renewed)} if renewed else {}),
                    **trading_public_report.shared_sentence_context(trading_report.displayed_modules(document))}
        if purpose == 'DAILY' or daily_update:
            day_ref = context['day']
            if context['first_report_due']:
                day_ref += '/' + str(context['receiver_generation'])
            obligation = delivery.require_report(db, subject='daily-feedback', trigger_ref=day_ref,
                                                 reason=params['reason'], kind='DAILY', legacy_destination=target)
            obligations.add(obligation['obligation_id'])
        if direct_notice is not None:
            obligation = delivery.require_report(db, reason=params['reason'], legacy_destination=target, **direct_notice)
            obligations.add(obligation['obligation_id'])
        if purpose not in {'UPDATE', 'DAILY'}:
            event = plain(params['event_ref'], 'original material event reference')
            if not (displayed_correction or event in {item['digest'] for item in refs}
                    or db.metadata('trading.public.' + event.removeprefix('sha256:'))):
                raise ValueError('refer to the actual changed decision or stored event evidence')
            obligation = delivery.require_report(db, subject='material-feedback',
                trigger_ref=event if displayed_correction else identity(sorted(refs, key=encode), event),
                reason=params['reason'], kind=purpose,
                legacy_destination=target)
            obligations.add(obligation['obligation_id'])
        event = params.pop('event_ref', None)
        snapshot = material(db, run)
        assessment = report_feedback_assessment(db, run, snapshot, reason=params['reason'], purpose=purpose,
                                                support=support, base=base, event=event, obligations=obligations, decisions=refs)
        report = delivery.prepare(db, destination=target, run_ref=run['ref'], complete=complete, body=body,
                                  obligation_ids=sorted(obligations), support=support, position_line=position_line,
                                  document=document, feedback_assessment=assessment, **params)
        saved = report.get('feedback_assessment')
        current = snapshot.get('feedback_assessment') or {}
        if (saved and report['run_ref'] == run['ref'] and current != saved
                and (not current or millis(current['decided_at']) <= millis(saved['decided_at']))):
            db.metadata(material_key(run['ref']), {**snapshot, 'feedback_assessment': saved}, write=True)
        report = {**report, 'destination': delivery._receiver(report)}
        if support is not None:
            return {k: report[k] for k in ('report_id', 'destination', 'body_hash', 'status', 'obligation_ids')}
        return report
    if action == 'begin_delivery':
        if params.pop('expected_destination') != target:
            raise Conflict('host and service disagree about the original approved destination')
        existing = delivery.get(db, report_id=params['report_id'])
        if existing['status'] not in {'PENDING', 'NOT_SENT_CONFIRMED'} or existing.get('superseded_by'):
            return delivery.begin(db, destination=target, run_ref=run['ref'], **params)
        delivery._require_dispatchable(db, target)
        if existing.get('support'):
            risk_support(db, run, **existing['support'])
            if existing.get('document', {}).get('legacy_public_review'):
                trading_public_report.check_legacy_source(db, target, existing['document'])
            if existing.get('document', {}).get('risk_public_copy'):
                trading_public_report.verify_frozen(db, target, existing['document'])
            seed_sources = existing.get('document', {}).get('seed_sources')
            if seed_sources:
                trading_risk_seed.check_sources(db, run, release, seed_sources)
        else:
            market, records, _, portfolio = validate_report_decisions(
                db, run, release, existing['decisions'], complete=existing['complete'],
                whole_layout='document' in existing, frozen_display=True)
            document = existing.get('document', {})
            if document.get('public_copy_id'):
                base = delivery.report_base(db, target, stored=not document.get('used_displayed_base'))
                staged = trading_public_report.for_report(db, run, target, market, base)
                if staged['copy_id'] != document['public_copy_id']:
                    raise Conflict('the public wording changed after review; recompose before first dispatch')
            from .trading_comparison import dispatch_sales
            params['spot_check'] = dispatch_sales(portfolio)
            position = records.get(trading_policy.POSITION_SUBJECT)
            if position:
                from .trading_hedge import dispatch_check
                params['hedge_check'] = dispatch_check(position)
        return delivery.begin(db, destination=target, run_ref=run['ref'], **params)
    raise ValueError('unsupported trading operation')


def risk_support(db, run, event_ref, valid_until, assessed_at=None):
    material(db, run)
    provenance = db.metadata('trading.public.' + event_ref.removeprefix('sha256:'))
    if (not provenance or provenance['provider'] != 'PUBLIC_SOURCE_RETRIEVAL'
            or not millis(provenance['known_at']) <= millis(assessed_at or run['known_at'])
            <= millis(run['known_at']) < millis(valid_until)):
        raise Conflict('limited risk feedback requires an actual public event within its reviewed relevance window')
    return {'event_ref': event_ref, 'valid_until': valid_until}


def _pending_check(condition):
    # A final review is still evidence. Only open obligations, including
    # separately linked predecessors, belong in the work queue.
    return condition['pending'] or (condition.get('prior_check') or {}).get('pending', False)


def _due_checks(state):
    for condition in state['conditions']:
        for check in (condition, condition.get('prior_check')):
            if check and check['due']:
                yield check


def _unchecked_due(state):
    for check in _due_checks(state):
        checked = check['review_known_ms']
        if checked is None or checked < millis(check['next_review_at']):
            yield check


def _latest_by_origin(checks):
    """Multiple successors can still point at the exact same unresolved original review."""
    pending = {}
    for check in checks:
        source = check['origin']
        key = (source['kind'], source['object_id'], source['version'], source['digest'], check['id'])
        # Use the latest exact target of a continued test. Never join different original checks by name.
        if key not in pending or pending[key]['target']['version'] < check['target']['version']:
            pending[key] = check
    return list(pending.values())


def _distinct_market_checks(state):
    return _latest_by_origin(_unchecked_due(state))


def _open_market_checks(state):
    """Due for this observation, not necessarily awaiting an initial assessment."""
    result = []
    for check in _distinct_market_checks(state):
        row = {'target': check['target'], 'condition_id': check['id'], 'next_review_at': check['next_review_at'],
               'original_due_at': check.get('review_at'), 'origin': check['origin'],
               'observation_end': check['observation_end'], 'close_at': check['close_at'],
               'last_outcome': (check.get('review') or {}).get('outcome')}
        prior = check.get('review_ref')
        if prior:
            row.update(review_ref=prior, last_review_ms=check['review_known_ms'])
        result.append(row)
    return result


def _review_progress(due):
    """Keep the original order for references. The first item is not a priority or age ranking."""
    counts = {}
    for row in due:
        outcome = row.get('last_outcome') or 'NO_REVIEW_RECORDED'
        counts[outcome] = counts.get(outcome, 0) + 1
    unseen = counts.get('NO_REVIEW_RECORDED', 0)
    return {'due': len(due), 'follow_up': len(due) - unseen, 'without_prior_review': unseen,
            'prior_outcomes': counts, 'earliest_due_at': min((row['next_review_at'] for row in due), key=millis, default=None)}


def _direct_sources(dependencies):
    return {r['digest'].removeprefix('sha256:') for r in dependencies
            if r['type'] == 'BLOB' and r.get('relation', 'EVIDENCE') == 'EVIDENCE'}


def _read_source(db, digest, missing):
    # One missing original must not prevent other independent checks.
    try:
        return db.value(digest)
    except (OSError, Conflict, ValueError):
        missing.add(digest)
        return None


def _registered_sources(db, digests, until, missing, *, after=-1, market_receipts=None, reader=None):
    names = sorted('trading.public.' + d for d in digests)
    for pos in range(0, len(names), 500):
        part = names[pos:pos + 500]
        if reader:
            run, snapshot = reader
            citations = _current_citations(db, [n.removeprefix('trading.public.') for n in part])
        rows = db.rows('SELECT name,digest FROM node_metadata WHERE name IN (' +
                       ','.join(['%s'] * len(part)) + ')', tuple(part))
        for row in rows:
            meta = _read_source(db, row['digest'], missing)
            if not isinstance(meta, dict):
                continue
            collection = market_receipts is not None and meta.get('provider') == 'ANONYMOUS_MARKET_COLLECTION'
            if not collection and meta.get('provider') != 'PUBLIC_SOURCE_RETRIEVAL':
                continue
            digest = row['name'].removeprefix('trading.public.')
            if meta.get('digest') != digest or not all(isinstance(meta.get(k), str) for k in ('known_at', 'observed_at')):
                missing.add(digest)
                continue
            try:
                known, observed = millis(meta['known_at']), millis(meta['observed_at'])
            except (ValueError, OverflowError, OSError):
                missing.add(digest)
                continue
            if not after < known <= until:
                continue
            if reader and not source_available(db, run, digest, meta, snapshot=snapshot, citations=citations):
                continue
            doc = _read_source(db, digest, missing)
            if collection:
                if isinstance(doc, dict) and doc.get('cutoff') == meta['observed_at'] and observed <= known:
                    market_receipts.append({k: meta[k] for k in ('digest', 'known_at', 'observed_at', 'provider')})
                else:
                    missing.add(digest)
                continue
            if (not isinstance(doc, dict) or doc.get('known_at') != meta['known_at']
                    or doc.get('observed_at') != meta['observed_at'] or observed > known
                    or not all(isinstance(doc.get(k), str) for k in ('url', 'source', 'content'))):
                missing.add(digest)
                continue
            yield doc['url'], {k: meta[k] for k in ('digest', 'known_at', 'observed_at')}, doc


def _current_protection_book(db, run, market, policy_basis):
    """Reuse one uncommitted quote across field reads only while it is still live."""
    from .trading_hedge import decision_quote
    snapshot = material(db, run)
    source = snapshot.get('latest_books', {}).get('execution/BTCUSDT-PERP')
    if not source or not snapshot.get('protection_basis'):
        return None
    meta = db.metadata('trading.public.' + source['digest']) or {}
    if not meta.get('observed_at') or not db.blobs.path(source['digest']).is_file():
        return None
    # Never automatically select a quote older than the live pricing
    # window. An explicitly cited assessment retains its original clock.
    until = _protection_reuse_end(meta['observed_at'])
    if max(millis(run['known_at']), millis()) >= until:
        return None
    try:
        quote = decision_quote(db, source, market, run['ref'], run['known_at'], policy_basis=policy_basis)
    except Conflict:
        return None
    quote.pop('source')
    return {'contract': quote, 'source': source,
            'valid_until': stamp(datetime.fromtimestamp(until / 1000, timezone.utc))}


def _fund_reading(quote, source, receipt):
    # Keep the trading calendar and rule originals on the node.
    session = {k: receipt['regular_session'][k] for k in ('open', 'close')}
    return {'quote': quote, 'source': source,
            'receipt': {'received_at': receipt['received_at'], 'regular_session': session}}


def _current_fund_books(db, run, snapshot, ready, wanted):
    """Only current personal offers. Reuse cannot advance a price or session clock."""
    from .trading_entry import ask
    ref = ready.get('account_snapshot')
    if (not wanted or not ref or snapshot.get('account_snapshot') != ref
            or not ready.get('market') or snapshot.get('market_binding') != ready['market']):
        return {}
    account = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
    if not account or reference(account) != ref:
        raise Conflict('the account binding for the selected fund quotes has changed')
    basis = {'market': ready['market'], 'run': run['ref']}
    at = run['known_at']
    now = max(millis(at), millis())
    result = {}
    for asset in sorted(wanted):
        source = snapshot.get('latest_books', {}).get('execution/equity/' + asset) or {}
        digest = source.get('digest')
        if source.get('type') != 'BLOB' or not digest:
            continue
        meta = db.metadata('trading.public.' + digest) or {}
        if (meta.get('digest') != digest or meta.get('run') != identity(run['ref'])
                or meta.get('execution_basis') != basis or not meta.get('valid_until')):
            continue
        receipt = meta.get('direct_book_receipt') or {}
        try:
            if (not receipt or not account['recorded_ms'] <= millis(receipt['requested_at'])
                    <= millis(receipt['received_at']) <= millis(at) or millis(meta['valid_until']) <= now):
                continue
            original = _read_source(db, digest, set())
            if not original or original.get('known_at') != receipt['received_at']:
                continue
            quote = original['content']
            raw = {'asset': asset, 'currency': 'USD', 'source': source, 'quote': quote,
                   'price': json.loads(quote)['data']['ap']}
            proof = ask(db, raw, {}, asset, at, 0, execution_basis=basis)
            if not proof.get('session_verified'):
                continue
            cutoff = min(millis(meta['valid_until']), proof['observed_ms'] + 900_000,
                         millis(receipt['regular_session']['close']))
        except (Conflict, ValueError, TypeError, KeyError, ArithmeticError):
            continue
        if now < cutoff:
            result[asset] = {**_fund_reading(quote, source, receipt),
                             'valid_until': stamp(datetime.fromtimestamp(cutoff / 1000, timezone.utc))}
    return result


def _bind_fund_asks(db, run, snapshot, market, account, scope, inputs):
    """Price a complete fund group only after the public freeze and account binding.

    The references are temporary inputs to the private calculation. Never
    replace a public mark, extend an offer clock or imply access in USD.
    """
    if not account or not any(k.startswith('execution/equity/') for k in snapshot.get('latest_books', {})):
        return
    from .binance_prices import regular_closes
    at = run['known_at']
    groups = fund_quote_groups(scope, inputs, {'regular_closes': regular_closes(snapshot, at)}, at)
    complete = {name: assets for name, assets in groups.items()
                if set(assets) == scope[name]['inputs']['weights'].keys()}
    if not complete:
        return
    books = _current_fund_books(db, run, snapshot, {'market': market, 'account_snapshot': account},
                                {a for group in complete.values() for a in group})
    for name, assets in complete.items():
        if not books.keys() >= set(assets):
            continue
        marks = {}
        for asset in assets:
            book = books[asset]
            frame = json.loads(book['quote'])['data']
            receipt = book['receipt']
            marks[asset] = {'kind': 'FUND_SESSION_ASK', 'currency': 'USD', 'price': frame['ap'],
                            'observed_ms': frame['T'], 'received_at': receipt['received_at'],
                            'valid_until': book['valid_until'], 'session': receipt['regular_session'],
                            'source': book['source']}
        if any(m['session'] != marks[assets[0]]['session'] for m in marks.values()):
            continue
        scope[name]['fund_asks'] = marks
        if name in scope.get('basket-topup', {}).get('baskets', {}):
            scope['basket-topup'].setdefault('fund_asks', {})[name] = marks


def _current_basket_books(db, run, market, baskets):
    """Only the latest complete set for an identical run and market. Do not renew its clock."""
    wanted = set(baskets)
    if len(wanted) > 64 or len(wanted) != len(baskets):
        raise ValueError('select at most 64 distinct direct spot baskets')
    at = millis(run['known_at'])
    now = max(at, millis())
    rows = db.rows("SELECT request_digest,result_digest FROM operations WHERE status='COMMITTED' "
                   "AND operation_id LIKE %s AND finished_ms BETWEEN %s AND %s ORDER BY finished_ms DESC,operation_id",
                   ('hourly:' + run['ref'] + ':book_quote:%', now - 900000, at))
    latest = {}
    for row in rows:
        if not wanted:
            break
        request = _read_source(db, row['request_digest'], set()) or {}
        params = request.get('params') or {}
        name = params.get('basket')
        if (name not in wanted or request.get('method') != 'trading.book_quote'
                or params != {'run_ref': run['ref'], 'basket': name}):
            continue
        # A newer failed/partial comparison supersedes the earlier set.
        wanted.remove(name)
        response = _read_source(db, row['result_digest'], set()) or {}
        books = response.get('books')
        if (not books or response.get('basket') != name or response.get('gaps')
                or response.get('topup_comparison') != {'basket': name, 'books': books}):
            continue
        expiry = []
        for ref in books.values():
            digest = ref.get('digest')
            meta = db.metadata('trading.public.' + digest) if digest else None
            if (not meta or meta.get('digest') != digest or ref.get('type') != 'BLOB'
                    or meta.get('execution_basis') != {'market': market, 'run': run['ref']}
                    or not meta.get('direct_book_receipt') or not meta.get('known_at') or millis(meta['known_at']) > at
                    or not meta.get('valid_until') or millis(meta['valid_until']) <= now
                    or not db.blobs.path(digest).is_file()):
                break
            expiry.append(meta['valid_until'])
        else:
            latest[name] = {**response, 'valid_until': min(expiry, key=millis)}
    return latest


def _exposure_changes(db, run, context, portfolio, prior):
    """Measure changes only on live receipts for this keyed account and market."""
    from . import trading_proportional, trading_recovery
    policy = context['policies'].get('basket-topup')
    if (not policy or not portfolio or not prior or not context.get('spot_comparisons')
            or reference(prior) != portfolio['payload']['decisions'].get('basket-topup')
            or not (context.get('account_snapshot') or {}).get('reference')
            or policy['inputs'].get('opportunity_basis') != 'DISCOUNT_RECOVERY'):
        return {}
    review = (portfolio['payload'].get('member_reviews') or {}).get('basket-topup') or {}
    groups = (review.get('current_choice') or {}).get('groups') or {}
    old = {name: code for name, row in groups.items() if name in context['spot_comparisons']
           for code in ('EXPOSURE_UNKNOWN', 'EXPOSURE_SENSITIVITY') if code in row.get('constraints', ())}
    if not old:
        return {}
    market = context['market']
    books = _current_basket_books(db, run, market, list(old))
    changes = {}
    for name, quote in books.items():
        try:
            trial = trading_proportional.preview(db, policy, context['market_inputs'], market, prior,
                                                 run['known_at'], quote['topup_comparison'], run['ref'])
        except ValueError:
            # A rejected comparison does not prove either loss or restoration.
            continue
        cases = trial['cases']
        if not trading_recovery.unknown_exposure(cases):
            continue
        current = ('EXPOSURE_SENSITIVITY' if trading_recovery.has_exposure_sensitivity(cases)
                   else 'EXPOSURE_UNKNOWN')
        if current != old[name]:
            changes[name] = {'before': old[name], 'after': current, 'books': quote['books'],
                             'funding_basis': trial['sizing_basis'], 'sizes': [c['pct'] for c in cases],
                             'assets': sorted(trial['baskets'][name]['valuation_gaps'])}
    return changes


def _book_display(doc):
    """Original top of book, with depth counts. Keep raw transport out of the decision view."""
    try:
        raw = json.loads(doc['quote'])
        if not isinstance(raw, dict):
            return {'detail_required': True}
        if isinstance(raw.get('data'), dict) and raw['data'].get('e') == 'quote':
            session = (doc.get('receipt') or {}).get('regular_session') or {}
            return {'quote': raw['data'], 'regular_session': {
                k: session[k] for k in ('open', 'close') if k in session}}
        if all(isinstance(raw.get(side), list) for side in ('bids', 'asks')):
            return {'quote': {side: raw[side][:1] for side in ('bids', 'asks')},
                    'levels_observed': {side: len(raw[side]) for side in ('bids', 'asks')}}
    except (ValueError, TypeError, KeyError):
        pass
    return {'detail_required': True}


def _public_book_rows(db, run, snapshot, rows):
    for row in rows:
        request = _read_source(db, row['request_digest'], set()) or {}
        params = request.get('params') or {}
        if request.get('method') != 'trading.book_quote' or params.get('run_ref') != run['ref']:
            continue
        if params.keys() == {'run_ref', 'research_quotes'}:
            # The operation contains references, not a second copy of each book.
            result = _read_source(db, row['result_digest'], set()) or {}
            for item in params['research_quotes']:
                symbol = item['symbol']
                source = (result.get('books') or {}).get(symbol)
                slot = ('research/equity/' if item.get('currency') == 'USD' else 'research/spot/') + symbol
                if (source and source == (snapshot.get('latest_books') or {}).get(slot)
                        and symbol not in (result.get('gaps') or {})):
                    yield item, {'source': source}
        elif params.get('symbol') and not params.keys() - {'run_ref', 'symbol', 'currency', 'levels'}:
            yield params, _read_source(db, row['result_digest'], set()) or {}


def _live_books(db, run, snapshot):
    """Locate the same run's already collected public offers. No private executable quotes."""
    now = millis()
    rows = db.rows("SELECT request_digest,result_digest FROM operations WHERE status='COMMITTED' "
                   "AND operation_id LIKE %s AND finished_ms BETWEEN %s AND %s ORDER BY finished_ms DESC,operation_id",
                   ('hourly:' + run['ref'] + ':book_quote:%', now - 900000, millis(run['known_at'])))
    latest = {}
    for params, doc in _public_book_rows(db, run, snapshot, rows):
        selection = (params['symbol'], params.get('currency'), params.get('levels'))
        if selection in latest:
            continue
        source = doc.get('source') or {}
        digest = source.get('digest') if source.get('type') == 'BLOB' else None
        if not digest:
            continue
        meta = db.metadata('trading.public.' + digest) or {}
        if (not (meta.get('direct_book_receipt') or {}).get('received_at') or meta.get('execution_basis')
                or meta.get('run') != identity(run['ref']) or not meta.get('valid_until')
                or not source_available(db, run, digest, meta, snapshot=snapshot)):
            continue
        if 'quote' not in doc:
            raw = _read_source(db, digest, set())
            if not raw or raw.get('url') != meta['direct_book_receipt'].get('url'):
                continue
            doc = {'quote': raw['content'], 'receipt': meta['direct_book_receipt']}
        latest[selection] = {**{k: v for k, v in params.items() if k != 'run_ref'}, 'source': source,
                             'observed_at': meta['observed_at'], 'valid_until': meta['valid_until'],
                             'received_at': meta['direct_book_receipt']['received_at'], **_book_display(doc)}
    return list(latest.values())


def _run_originals(db, run_ref, until, missing, *, admitted=None, reader=None, rates=None):
    """Locate existing native receipts by exact operation and run. Retrieval is distinct from adoption."""
    key = fingerprint(run_ref.encode())
    receipts = db.rows("SELECT operation_id,request_digest,result_digest,finished_ms FROM operations "
                       "WHERE status='COMMITTED' AND (operation_id LIKE %s OR operation_id LIKE %s OR operation_id LIKE %s "
                       "OR operation_id LIKE %s OR operation_id LIKE %s) AND finished_ms<=%s ORDER BY finished_ms,operation_id",
                       ('edgar:' + key + ':%', 'bitstamp:' + key + ':%', 'macro:' + key + ':%',
                        'btc-window:' + key + ':%', 'hourly:' + run_ref + ':evidence:%', until))
    by_digest = {}
    for row in receipts:
        ref = _read_source(db, row['result_digest'], missing)
        if isinstance(ref, dict) and ref.get('type') == 'BLOB' and isinstance(ref.get('digest'), str):
            if admitted is None or ref['digest'] in admitted:
                by_digest[ref['digest']] = row
    result = []
    for url, ref, doc in _registered_sources(db, by_digest, until, missing, reader=reader):
        row = by_digest[ref['digest']]
        request = {**doc, 'run_ref': run_ref, 'retrieved_at': doc['known_at']}
        del request['known_at']
        if fingerprint(encode({'method': 'trading.evidence', 'params': request})) != row['request_digest']:
            # Manual originals can use an equivalent offset or fractional
            # precision. Check the exact committed request before normalizing.
            raw = _read_source(db, row['request_digest'], missing)
            if not isinstance(raw, dict) or raw.get('method') != 'trading.evidence':
                missing.add(ref['digest'])
                continue
            params = dict(raw.get('params') or {})
            for field in ('observed_at', 'retrieved_at'):
                if params.get(field):
                    params[field] = stamp(params[field])
            if params != request:
                missing.add(ref['digest'])
                continue
        if millis(ref['known_at']) > row['finished_ms']:
            missing.add(ref['digest'])
            continue
        if rates is not None and reader and doc['source'] == 'FRED direct original':
            # Use the original already authenticated for this public view.
            # On an hourly refresh the prior worksheet key can change, but the
            # exact receipt, economic day and retrieval time do not.
            try:
                query = trading_macro.original_query(doc)
                if query and 'DFII10' in query.get('series', ()):
                    observation = trading_macro.real_yield(trading_macro.project(doc, query),
                                                            {'type': 'BLOB', 'digest': ref['digest']}, ref['known_at'])
                    if observation:
                        rates.append(observation)
            except (KeyError, ValueError, TypeError):
                pass  # Keep the source visible for inspection. Do not infer a rate.
        result.append({**ref, 'url': url, 'source': doc['source'], 'recorded_ms': row['finished_ms']})
    return sorted(result, key=lambda r: (r['recorded_ms'], r['digest']))


def _issuer_source(url):
    uri = urlsplit(url)
    if uri.query or uri.fragment or uri.scheme != 'https':
        return None
    if uri.netloc in ('www.sec.gov', 'data.sec.gov'):
        filing = re.fullmatch(r'/Archives/edgar/data/([0-9]{1,10})/([0-9]{18})/([^/]+)', uri.path)
        if filing:
            number = filing[2]
            return {'cik': filing[1].zfill(10), 'kind': 'ARCHIVE', 'document': filing[3],
                    'accession': number[:10] + '-' + number[10:12] + '-' + number[12:]}
    if uri.netloc == 'data.sec.gov':
        index = re.fullmatch(r'/submissions/CIK([0-9]{10})\.json', uri.path)
        if index:
            return {'cik': index[1], 'kind': 'SUBMISSIONS'}
        fact = re.fullmatch(r'/api/xbrl/companyconcept/CIK([0-9]{10})/us-gaap/([A-Za-z][A-Za-z0-9]{1,160})\.json',
                            uri.path)
        if fact:
            return {'cik': fact[1], 'kind': 'CONCEPT', 'concept': fact[2]}


def _source_index(db, market, snapshot=None, *, reader, flow_tables=None):
    """Index only the passed public decision. Keep bodies behind their registered digests."""
    hosts, paths, issuers, funds, missing = {}, {}, {}, [], set()
    by_issuer, cited, macro = {}, set(), []
    until = min(market['known_ms'], millis(snapshot['public_known_at'])) if snapshot else market['known_ms']
    for url, ref, doc in _registered_sources(db, _direct_sources(market['dependencies']), until, missing, reader=reader):
        uri = urlsplit(url)
        site = uri.hostname
        if not site:
            continue
        hosts[site] = hosts.get(site, 0) + 1
        if (doc['content'].startswith('base64:') and
                (url in trading_macro.RATE_ORIGINALS.values()
                 or site in ('www.federalreserve.gov', 'fred.stlouisfed.org')
                 and (uri.path == '/graph/fredgraph.csv' or uri.path.startswith('/mediacenter/files/FOMCpresconf')))):
            macro.append({**ref, 'url': url})
        if snapshot and trading_fund_flows.is_flow_source(url):
            funds.append((url, ref, doc))
            try:
                trading_fund_flows.validate_original(doc, ref=ref, tables=flow_tables)
            except ValueError:
                # A later unreadable edition still prevents unqualified reuse.
                missing.add(ref['digest'])
        filing = _issuer_source(url)
        if filing:
            cik = filing['cik']
            cited.add(ref['digest'])
            by_issuer.setdefault(cik, []).append({**ref, **filing, 'url': url, 'cited': True})
            if filing['kind'] == 'ARCHIVE' and (cik not in issuers or millis(issuers[cik]['known_at']) < millis(ref['known_at'])):
                issuers[cik] = {**ref, 'document': filing['document']}
        if uri.path.startswith('/api/') and '?' in url:
            template = site + uri.path
            names = sorted({k for k, _ in parse_qsl(uri.query) if re.fullmatch('[A-Za-z0-9_-]{1,48}', k)})
            if template not in paths or millis(paths[template]['known_at']) < millis(ref['known_at']):
                paths[template] = {'parameters': names, **ref}
    for original in _run_originals(db, market['source_ref'], until, missing, reader=reader):
        filing = _issuer_source(original['url'])
        if filing and original['digest'] not in cited:
            by_issuer.setdefault(filing['cik'], []).append({**original, **filing, 'cited': False})
    for rows in by_issuer.values():
        rows.sort(key=lambda r: (millis(r['known_at']), r['digest']), reverse=True)
    index = {'market': trading_decisions.binding(market), 'hosts': hosts, 'api_examples': paths,
             'issuer_filings': issuers, 'issuer_sources': by_issuer, 'unreadable_source_digests': sorted(missing)}
    if funds:
        index['fund_flow_sources'] = sorted(({**ref, 'url': url} for url, ref, _ in funds if ref['digest'] not in missing),
                                             key=lambda r: (millis(r['known_at']), r['digest']), reverse=True)
    if macro:
        index['macro_sources'] = sorted(macro, key=lambda r: millis(r['known_at']), reverse=True)
    result = {'source_index': index}
    if snapshot:
        result['fund_flow_basis'] = trading_fund_flows.prior_basis(
            funds, snapshot.get('fund_histories', {}), tables=flow_tables)
    return result


def _source_coverage(url, doc):
    """Keep the issuer's reported holdings date separate from the URL used to request it."""
    import csv
    uri = urlsplit(url)
    if uri.hostname != 'www.ishares.com' or not uri.path.endswith('/latest-holdings.csv'):
        return {}
    requested = [v for k, v in parse_qsl(uri.query) if k == 'asOfDate']
    dates = {'requested_date': requested[0]} if len(requested) == 1 else {}
    try:
        content = doc['content'].lstrip('\ufeff \r\n\t')
        rows = json.loads(content) if content.startswith('[') else csv.reader(content.splitlines()[:16], strict=True)
        reported = [row[1] for row in rows if isinstance(row, list) and len(row) >= 2
                    and row[0] == 'Fund Holdings as of']
        if len(reported) == 1:
            dates['holdings_as_of'] = datetime.strptime(reported[0], '%b %d, %Y').date().isoformat()
    except (csv.Error, ValueError, TypeError):
        pass
    if 'holdings_as_of' not in dates or len(requested) > 1:
        dates['date_check'] = 'UNVERIFIED'
    elif not requested:
        dates['date_check'] = 'AS_REPORTED'
    else:
        dates['date_check'] = 'MATCH' if requested[0] == dates['holdings_as_of'] else 'MISMATCH'
    return dates


def _condition_originals(db, condition, at, *, reader):
    """Separate actually cited evidence from title matches. Neither changes the condition."""
    missing, cited, suggestions = set(), [], []
    ref = condition.get('review_ref')
    if ref and condition.get('review_known_ms') is not None:
        prior = _read_source(db, ref['digest'].removeprefix('sha256:'), missing)
        if prior:
            until = min(millis(at), condition['review_known_ms'])
            for url, source, doc in _registered_sources(db, _direct_sources(prior['dependencies']), until, missing, reader=reader):
                cited.append({**source, 'source': doc['source'], 'url': url, 'via': 'PRIOR_REVIEW',
                              **_source_coverage(url, doc)})
    # Only search public titles and URLs. Match whole instrument or release
    # names, not excerpts of the investment conclusion or a user's portfolio.
    def names_in(text):
        # Match release codes such as G.19 and G19. Preserve issuer distinctions.
        words = re.sub(r'(?<![a-z0-9])([a-z])\.(?=[0-9])', r'\1', text.casefold())
        symbols = set(re.findall(r'(?<![a-z0-9])[a-z][a-z0-9]{2,20}(?![a-z0-9])', words))
        # Also preserve complete regulatory file numbers, including their short prefix.
        return symbols | set(re.findall(r'(?<![a-z0-9])[a-z]{1,5}[0-9]+(?:-[0-9]+)+(?![a-z0-9])', words))
    tokens = names_in(condition.get('criterion', ''))
    visited, used = set(), {r['digest'] for r in cited}
    for via, link in (('ORIGIN_MATCH', 'origin'), ('TARGET_MATCH', 'target')):
        target = condition.get(link) or {}
        if (not tokens or target.get('object_id') != trading_decisions.MARKET_PREFIX + MARKET
                or target.get('kind') != 'DECISION' or target['digest'] in visited):
            continue
        current = Entities(db).get('DECISION', target['object_id'], version=target['version'])
        if (not current or current['scope'] != 'PUBLIC' or current['digest'] != target['digest']
                or max(current['recorded_ms'], current['known_ms']) > millis(at)):
            continue
        visited.add(target['digest'])
        sources = _direct_sources(current['dependencies']) - used
        for url, source, doc in _registered_sources(db, sources, current['known_ms'], missing, reader=reader):
            used.add(source['digest'])
            matched = tokens & names_in(url + ' ' + doc['source'])
            if matched:
                suggestions.append({**source, 'source': doc['source'], 'url': url, 'matched': sorted(matched),
                                    'via': via, **_source_coverage(url, doc)})
    counts = {}
    for row in suggestions:
        for name in row['matched']:
            counts[name] = counts.get(name, 0) + 1
    # A specific release code outranks a domain name. Avoid filling the visible list with a ubiquitous ticker.
    suggestions.sort(key=lambda r: (not any('-' in name for name in r['matched']),
                                    -len(r['matched']), min(counts[k] for k in r['matched']),
                                    -millis(r['observed_at']), -millis(r['known_at']), r['digest']))
    return {'prior_review': sorted(cited, key=lambda r: r['digest']), 'title_or_url_matches': suggestions[:12],
            'other_matches': len(suggestions[12:]), 'unreadable_source_digests': sorted(missing)}


def _validate_source_filter(host, match):
    if host is not None and (not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9.-]{1,253}', host)):
        raise ValueError('use the exact public hostname without a scheme, port or path')
    if match is not None and (not isinstance(match, str) or not 2 <= len(match.strip()) <= 120):
        raise ValueError('supply a literal title or URL fragment of 2 to 120 characters')


def _matches_source(host, match, url, title):
    return ((host is None or urlsplit(url).hostname == host.lower())
            and (match is None or match.strip().casefold() in title.casefold()
                 or match.strip().casefold() in url.casefold()))


def _personal_source_history(db, *, subject, at, run, host=None, match=None):
    """Locate public originals used by a plan, without exposing that association to market research."""
    _validate_source_filter(host, match)
    if host is None and match is None:
        raise ValueError('specify a source host or title fragment for the affected decision')
    owner = trading_decisions.current_decision(db, subject, as_of=at)
    if (not owner or owner['scope'] != 'PERSONAL' or owner['payload']['subject'] != subject
            or not Entities(db).available(owner)):
        raise ValueError('select only current personal sources')
    name = owner['object_id']
    latest = {r['target_key']: owner for r in db.rows(
        "SELECT target_key FROM dependencies WHERE source_key=%s AND source_version=%s "
        "AND target_type='BLOB' AND relation='EVIDENCE'", (owner['entity_key'], owner['version']))}
    missing, sources = set(), []
    for url, ref, doc in _registered_sources(db, latest, millis(at), missing, reader=(run, material(db, run))):
        if not _matches_source(host, match, url, doc['source']):
            continue
        used = latest[ref['digest']]
        if millis(ref['known_at']) > used['known_ms']:
            missing.add(ref['digest'])
            continue
        cited_by = {'kind': 'PLAN', 'object_id': name, 'version': used['version'], 'digest': used['digest']}
        sources.append({**ref, 'url': url, 'source': doc['source'], 'cited_by': cited_by})
    sources.sort(key=lambda r: (millis(r['observed_at']), millis(r['known_at']), r['digest']), reverse=True)
    return {'subject': subject, 'versions_checked': 1,
            'sources': sources, 'unreadable_source_digests': sorted(missing)}


def _market_source_history(db, *, version, at, run, host=None, match=None):
    """Select retrievable originals belonging to the current market revision."""
    from .business_versions import resolve
    _validate_source_filter(host, match)
    name = trading_decisions.MARKET_PREFIX + MARKET
    number = resolve(db, 'DECISION', name, version)
    if not 0 < number < 2 ** 63:
        raise ValueError('use an existing market version')
    market = trading_decisions.current_market(db, MARKET)
    if (not market or market['version'] != number or market['scope'] != 'PUBLIC' or not Entities(db).available(market)
            or max(market['known_ms'], market['recorded_ms']) > millis(at)):
        raise ValueError('use only work.source_index.market.version when present. For open checks use condition with its exact target')
    reader = (run, material(db, run))
    if host is None and match is None:
        return {'market': trading_decisions.binding(market), **_source_index(db, market, reader=reader)}
    missing = set()
    sources = []
    for url, ref, doc in _registered_sources(db, _direct_sources(market['dependencies']), market['known_ms'], missing, reader=reader):
        if _matches_source(host, match, url, doc['source']):
            sources.append({**ref, 'source': doc['source'], 'url': url, **_source_coverage(url, doc)})
    sources.sort(key=lambda r: (millis(r['known_at']), r['digest']))
    cited = {row['digest'] for row in sources}
    supplemental = [row for row in _run_originals(db, market['source_ref'], market['known_ms'], missing, reader=reader)
                    if row['digest'] not in cited and _matches_source(host, match, row['url'], '')]
    return {'market': trading_decisions.binding(market), 'sources': sources, 'registered_only': supplemental,
            'unreadable_source_digests': sorted(missing)}


def _review_inputs(db, checks, missing):
    # The same observation may support many independent windows. Resolve each immutable
    # review once and preserve the original condition and its own schedule.
    public_reviews = {}
    for check in checks:
        ref = check.get('review_ref')
        if not ref:
            yield ()
            continue
        old = _read_source(db, ref['digest'], missing)
        if not old or old.get('payload', {}).get('condition_id') != check['id']:
            missing.add(ref['digest'])
            yield ()
            continue
        inputs = _direct_sources(old['dependencies'])
        # A monthly assessment cites its original public review. Follow only that exact link.
        linked = old['payload'].get('public_review')
        if linked and check['origin']['kind'] == 'PLAN':
            digest = linked['digest']
            if digest not in public_reviews:
                public_reviews[digest] = _read_source(db, digest, missing)
            observed = public_reviews[digest]
            if (observed and linked.get('kind') == 'REVIEW'
                    and {'type': 'BLOB', 'digest': digest, 'relation': 'PUBLIC_CONDITION_REVIEW'} in old['dependencies']
                    and observed['payload']['subject']['kind'] == 'DECISION'
                    and observed['payload']['condition_id'] == check.get('market_condition')):
                inputs.update(_direct_sources(observed['dependencies']))
            else:
                missing.add(digest)
        yield tuple(sorted(inputs))


def _updated_review_sources(db, market, state, *, reader, flow_tables=None):
    """Locate later public material. A common URL does not determine any condition's outcome."""
    missing, earlier = set(), {}
    checks = _distinct_market_checks(state)
    for index, sources in enumerate(_review_inputs(db, checks, missing)):
        for digest in sources:
            earlier.setdefault(digest, []).append((index, checks[index]))
    if not earlier:
        return [], missing, []

    by_url, shared, receipts = {}, {}, []
    if flow_tables is None:
        flow_tables = {}
    for url, ref, doc in _registered_sources(db, earlier, market['known_ms'], missing, market_receipts=receipts, reader=reader):
        rows = trading_fund_flows.comparison_rows(url, ref, doc, tables=flow_tables)
        by_url.setdefault(url, []).append((ref, fingerprint(doc['content'].encode()), rows))
        receipts.append({**ref, 'source': doc['source'], 'url': url})
    for ref in receipts:
        indices = tuple(i for i, c in earlier[ref['digest']] if millis(ref['known_at']) <= c['review_known_ms'])
        if len(indices) > 1:
            shared.setdefault(indices, []).append(ref)
    first = min(c['review_known_ms'] for group in earlier.values() for _, c in group)
    updates = []
    direct = _direct_sources(market['dependencies']) if by_url else set()
    for url, ref, doc in _registered_sources(db, direct, market['known_ms'], missing, after=first, reader=reader):
        if url not in by_url:
            continue
        later_rows = trading_fund_flows.comparison_rows(url, ref, doc, tables=flow_tables)
        observed = millis(ref['observed_at'])
        digest = fingerprint(doc['content'].encode())
        for old, content, earlier_rows in by_url[url]:
            if observed < millis(old['observed_at']) or content == digest:
                continue
            indices = [i for i, c in earlier[old['digest']]
                       if millis(old['known_at']) <= c['review_known_ms'] < millis(ref['known_at'])
                       and (not c.get('observation_end') or observed <= millis(c['observation_end']))]
            if indices:
                entry = {'earlier': old, 'later': ref, 'source': doc['source'], 'unchecked_indices': indices}
                if earlier_rows is not None:
                    entry['fund_flow_changes'] = trading_fund_flows.edition_changes(earlier_rows, later_rows)
                updates.append(entry)
    updates.sort(key=lambda x: (x['unchecked_indices'][0], x['later']['known_at'],
                                x['earlier']['digest'], x['later']['digest']))
    shared_rows = [{'unchecked_indices': list(indices), 'sources': sorted(rows, key=lambda r: r['digest'])}
                   for indices, rows in sorted(shared.items(), key=lambda item: (-len(item[0]), item[0]))]
    return updates, missing, shared_rows


def _history_scope(db, run, market, portfolio, base, reviewed_states):
    """Only prior private conditions can be separated from the current personal and hedge checks."""
    state = trading_decisions.decision_state(db, market, at=run['known_at'])
    checks = _distinct_market_checks(state)
    public_progress = _review_progress(_open_market_checks(state))
    subjects = [None] * len(checks)
    for subject, reviewed in sorted(reviewed_states.items()):
        if reviewed['status'] not in ('CURRENT', 'UNRESOLVED') or _unchecked_due_condition(reviewed):
            return {'status': 'NEEDS_CURRENT_COMPARISON', 'subject': subject, 'public_progress': public_progress}
        prior = _latest_by_origin(c for c in _unchecked_due(reviewed) if c.get('from_prior_version'))
        subjects.extend([subject] * len(prior))
        checks.extend(prior)
    if not checks:
        return None
    # Track the individual evidence windows even if a common source may be read just once.
    snapshot = material(db, run)
    if (state['status'] != 'CURRENT' or not portfolio or portfolio['payload']['market'] != reference(market)
            or not snapshot.get('account_snapshot') or not base or not base.get('report_id')):
        return {'count': len(checks), 'status': 'NEEDS_CURRENT_COMPARISON', 'public_progress': public_progress}
    linked = {}
    for name, value in market['payload']['result'].get('valuations', {}).items():
        for cid in value.get('condition_ids', []):
            linked.setdefault(cid, []).append(name)
    groups, origins, missing = {}, [], set()
    for idx, (c, inputs) in enumerate(zip(checks, _review_inputs(db, checks, missing))):
        # Labels and direct links are leads, never proof of impact or independence.
        subject = subjects[idx]
        valuations = tuple(sorted(linked.get(c['id'], ()))) if subject is None else ()
        prior = c.get('review') or {}
        key = (subject, inputs or (idx,), valuations, prior.get('outcome'), c['next_review_at'])
        kind = 'PUBLIC' if subject is None else 'PROTECTION' if subject == trading_policy.POSITION_SUBJECT else 'ALLOCATION'
        group = groups.setdefault(key, {'group': len(groups), 'subject': subject, 'kind': kind,
                                       'indices': [], 'sources': list(inputs),
                                       'valuations': list(valuations), 'last_outcome': prior.get('outcome'),
                                       'due_at': c['next_review_at']})
        group['indices'].append(idx)
        origins.append({'condition_id': c['id'], 'origin': c['origin']['digest'], 'target': c['target']['digest'],
                        'review': (c.get('review_ref') or {}).get('digest')})
    position = trading_decisions.current_decision(db, trading_policy.POSITION_SUBJECT, as_of=run['known_at'])
    scope = {'market': reference(market), 'portfolio': reference(portfolio),
             'public_progress': public_progress,
             'position': reference(position) if position else None, 'account': snapshot['account_snapshot'],
             'base_report_id': base['report_id'], 'checks': origins, 'groups': list(groups.values()),
             'missing_review_digests': sorted(missing)}
    return {'basis': identity(run['ref'], scope), **scope}


def _check_history_impact(db, run, market, portfolio, base, review, refs, reviewed_states):
    scope = _history_scope(db, run, market, portfolio, base, reviewed_states)
    if not scope and review is None:
        return None
    if (not scope or not scope.get('basis') or scope['missing_review_digests'] or not isinstance(review, dict)
            or set(review) != {'basis', 'comparisons', 'combined_effect'} or review['basis'] != scope['basis']):
        raise Conflict('read trading.feedback.history_scope for the current checks and actual last display. '
                       'Only evidence of unchanged decisions and risks permits silence; keep uncertain work limited')
    # A stale receipt, a count of checks or a generic "no change" cannot cover today's decision.
    current = material(db, run)['market']
    if not any(ref == {'type': 'ENTITY', **reference(market)}
               or (ref['type'] == 'BLOB' and ref['digest'].removeprefix('sha256:') == current) for ref in refs):
        raise Conflict('include the current public market or its original market_evidence with this comparison')
    plain(review['combined_effect'], 'joint effect on positions, amounts, protection and last displayed risks')
    remaining = set(range(len(scope['groups'])))
    comparisons = review['comparisons']
    if not isinstance(comparisons, list) or not comparisons:
        raise ValueError('compare each group against the current decision')
    for item in comparisons:
        if (not isinstance(item, dict) or set(item) != {'groups', 'if_supported', 'if_refuted', 'unchanged_because'}
                or not isinstance(item['groups'], list) or not item['groups']):
            raise ValueError('give the groups, both outcomes and the economic basis for unchanged advice')
        for idx in item['groups']:
            if type(idx) is not int or idx not in remaining:
                raise Conflict('use each group once from this exact history_scope')
            remaining.remove(idx)
        for key in ('if_supported', 'if_refuted', 'unchanged_because'):
            plain(item[key], key)
    if remaining:
        raise Conflict('unassessed history groups cannot be marked immaterial')
    return {**review, 'scope': scope}


def _unchecked_due_condition(state):
    # A live condition and a predecessor it explicitly depends on remain hard checks.
    return next((c['id'] for c in _unchecked_due(state) if not c.get('from_prior_version')), None)


def _require_current_feedback_review(db, run, release, market, reviewed_states):
    from . import trading_decisions as decisions
    scope, scope_status = run_policies(db, run, release, account_ref=trading_accounts.run_reference(db, run))
    inputs = decisions.market_inputs(db, market, at=run['known_at'])
    hedge = hedge_context(db, run, scope, scope_status, market, inputs=inputs)
    if hedge.get('policy'):
        reviewed = hedge['review']
        reviewed_states[trading_policy.POSITION_SUBJECT] = reviewed
        if reviewed['status'] not in {'CURRENT', 'UNRESOLVED'} or _unchecked_due_condition(reviewed):
            raise Conflict('review the independent holdings-based hedge before choosing silence')
    portfolio = trading_portfolio.current(db)
    scope, scope_status = allocation_scope(scope, scope_status)
    saved = (portfolio or {}).get('payload', {})
    if portfolio:
        if not trading_portfolio.effective(portfolio, run['known_at']) or not trading_portfolio.sale_current(db, portfolio, run):
            raise Conflict('renew the holding comparison before choosing silence after a session or sell quote change')
        holdings = portfolio_holdings(db, trading_accounts.run_reference(db, run), run=run)
        discipline = saved.get('spot_discipline', {})
        if discipline.get('basis') != holdings.get('basis') or discipline.get('risk_basis') != holding_risk_basis(holdings, inputs, run['known_at']):
            raise Conflict('review the actual holdings and their current holding risk before choosing silence')
    if trading_policy.POSITION_SUBJECT in saved.get('decisions', {}):
        raise Conflict('adopt the allocation portfolio independently of the hedge advisory')
    capture = scope_status.get('capture_policy_terms', {})
    if capture and (saved.get('allocation_method') != decisions.ALLOCATION_METHOD
                    or capture.keys() - saved.get('policy_status', {}).get('unavailable', {}).keys()):
        raise Conflict('review the changed policy scopes or record their evidence gap before concluding that no feedback is needed')
    adopted = portfolio['payload']['decisions'] if portfolio else {}
    prior = portfolio['payload'].get('unavailable_members', {}) if portfolio else {}
    ended = (adopted.keys() | prior.keys()) & set(scope_status['ended'])
    if ended:
        raise Conflict('adopt the confirmed scope ending before choosing silence: ' + ', '.join(sorted(ended)))
    comparison = trading_portfolio.scenario_review(db, portfolio, market) if scope else None
    if comparison and comparison['requires_adoption']:
        raise Conflict('adopt the joint effect of the current market scenarios before choosing silence')
    if not scope:
        return hedge
    records = {subject: decisions.current_decision(db, subject) for subject in scope}
    if trading_portfolio.public_review_inputs(db, records, run['known_at']):
        raise Conflict('assess the outstanding public changes on their affected portfolio members before choosing silence')
    changes = trading_portfolio.changed_inputs(db, portfolio, records)
    for subject, record in records.items():
        if not record or adopted.get(subject) != reference(record) or subject in changes:
            raise Conflict('adopt the affected member in the current portfolio before choosing silence: ' + subject)
        state = personal_state(db, record, scope[subject], run, portfolio=portfolio, market_inputs=inputs)
        reviewed_states[subject] = state
        if state['status'] not in {'CURRENT', 'UNRESOLVED'}:
            raise Conflict('reassess the affected decision before choosing silence: ' + subject)
        due = _unchecked_due_condition(state)
        if due:
            raise Conflict('check the due decision condition before choosing silence: ' + subject + '/' + due)
    return hedge


def _silent_hedge(db, run, snapshot, hedge):
    """Only carry the reviewed decision attached to this run's own market and personal snapshot."""
    from . import trading_delivery as delivery
    ref = hedge.get('current')
    if not ref or not snapshot.get('account_snapshot'):
        return None
    record = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
    if (not record or reference(record) != ref or record['source_ref'] != run['ref']
            or record['scope'] != 'PERSONAL' or record['payload']['subject'] != trading_policy.POSITION_SUBJECT
            or record['payload'].get('market') != snapshot.get('market_binding')
            or (record['payload'].get('account_basis') or {}).get('snapshot') != snapshot['account_snapshot']):
        return None
    text = delivery.silent_hedge_review(record, at=run['known_at'], current=hedge['review']['status'] == 'CURRENT')
    return {'decision': ref, 'summary': text} if text else None


def _decision_limit(limit, portfolio):
    # An unresolved effect belongs to a current decision. A queue length identifies no such dependency.
    terms = ('subject', 'missing_fact', 'possible_change', 'next_check')
    subjects = {'market', 'spot', 'portfolio', 'report', trading_policy.POSITION_SUBJECT,
                *portfolio['payload']['decisions']}
    if (not isinstance(limit, dict) or set(limit) != set(terms) or not isinstance(limit.get('subject'), str)
            or limit['subject'] not in subjects):
        raise Conflict('EVIDENCE_LIMITED for a current portfolio requires evidence_limit with subject '
                       '(market, spot, portfolio, report, existing-position or adopted member), missing_fact, '
                       'possible_change and next_check. See history_scope.public_progress. Follow-ups alone do not '
                       'determine the effect. For proven unchanged choices compare the groups before SILENT.')
    return {k: plain(limit[k], 'evidence_limit.' + k) for k in terms}


def _current_spot_review(assessment, base, portfolio, market):
    # The run may reassess a hedge or correct a preview. Those do not undo
    # the reviewed comparison between this exact display and portfolio.
    from .trading_delivery import matches_spot_risk_review
    review = (assessment or {}).get('unchanged_spot_risk')
    if (market and matches_spot_risk_review(review, base, portfolio)
            and portfolio['payload']['market'] == market
            and isinstance(review.get('reason'), str) and review['reason'].strip()):
        return review


def assess_feedback(db, run, release, *, outcome, reason, evidence, unchanged_spot_risk=None, history_review=None,
                    evidence_limit=None, reopen_spot_risk=False, unchanged_monthly_sources=None):
    from . import trading_delivery as delivery
    snapshot = material(db, run)
    if evidence_limit is not None and outcome != 'EVIDENCE_LIMITED':
        raise ValueError('evidence_limit describes only a proposed evidence limitation')
    if history_review is not None and outcome != 'SILENT':
        raise ValueError('history_review supports only a proposed silent assessment')
    if outcome not in ('SILENT', 'EVIDENCE_LIMITED', 'REPORT_REQUIRED'):
        raise ValueError('record the real feedback determination')
    if outcome == 'REPORT_REQUIRED':
        from .trading_decisions import interim_issue
        if issue := interim_issue({'reason': reason}):
            raise ValueError(issue)
    if unchanged_monthly_sources is not None:
        if (outcome == 'EVIDENCE_LIMITED' or not isinstance(unchanged_monthly_sources, list)
                or not unchanged_monthly_sources):
            raise ValueError('review the actual monthly comparisons and current evidence')
        for review in unchanged_monthly_sources:
            plain(review.get('reason'), 'why the same monthly plan, limits and risk still apply')
    if unchanged_spot_risk is not None and not snapshot.get('market_binding'):
        raise Conflict('review the adopted spot risk against the last display after freezing the market')
    refs = public_evidence(db, evidence, run=run, required=outcome != 'EVIDENCE_LIMITED' or unchanged_spot_risk is not None)
    correction = base = joint = None
    derived_reason = False
    target = None
    if snapshot.get('market_binding'):
        try:
            target = destination(db)
        except Conflict:
            if outcome != 'EVIDENCE_LIMITED':
                raise
        else:
            if closed := delivery.reconcile_revised_updates(db, target, run['known_at']):
                snapshot = {**snapshot, 'withdrawn_updates': [*snapshot.get('withdrawn_updates', []), *closed]}
            delivery.reconcile_covered_updates(db, target, run['known_at'])
            delivery.reconcile_direction_updates(db, target, run['known_at'])
    # A known correction or a new risk is still reportable when another decision lacks evidence.
    # Never derive a new notice from an old run superseded by a subsequent market.
    latest = trading_decisions.current_market(db, MARKET) if target else None
    current_binding = bool(latest and snapshot['market_binding'] == reference(latest))
    if type(reopen_spot_risk) is not bool or (reopen_spot_risk and
            (unchanged_spot_risk is not None or outcome != 'REPORT_REQUIRED')):
        raise ValueError('reopen a reviewed spot risk only for a report without an unchanged risk claim')
    if unchanged_monthly_sources is not None and not current_binding:
        raise Conflict('review the cited monthly sources only for the current market and portfolio')
    if (unchanged_spot_risk is not None or reopen_spot_risk) and not current_binding:
        raise Conflict('compare spot risk only for the current market and portfolio')
    if current_binding:
        base, joint = delivery.report_base(db, target), trading_portfolio.current(db)
        prior_review = _current_spot_review(snapshot.get('feedback_assessment'), base, joint, snapshot['market_binding'])
        if reopen_spot_risk:
            if not prior_review:
                raise Conflict('no matching unchanged spot risk review to reopen')
        elif unchanged_spot_risk is None:
            unchanged_spot_risk = prior_review
        if unchanged_spot_risk is not None:
            if (not delivery.matches_spot_risk_review(unchanged_spot_risk, base, joint)
                    or joint['payload']['market'] != snapshot['market_binding']):
                raise Conflict('use the current portfolio and last actual display for the spot risk review')
            unchanged_spot_risk = {**unchanged_spot_risk,
                'reason': plain(unchanged_spot_risk['reason'], 'why the displayed spot risk still applies')}
        correction = delivery.allocation_correction(db, base, joint, snapshot['market_binding'])
        outcomes = delivery.allocation_updates(db, base, joint, snapshot['market_binding'],
                                              unchanged_spot_risk=unchanged_spot_risk,
                                              compare=bool(unchanged_monthly_sources))
        outcomes = delivery.reviewed_monthly_updates(outcomes, unchanged_monthly_sources, strict=True)
        risk = delivery.response_update(db, target, base, joint, snapshot['market_binding'])
        if risk or outcomes:
            if outcome != 'REPORT_REQUIRED':
                effects = [item['change']['after'] for item in outcomes]
                if risk:
                    effects.insert(0, risk['impact'])
                reason = ' '.join(dict.fromkeys(effects))
                derived_reason = True
            if risk:
                delivery.require_report(db, subject=delivery.PORTFOLIO_RISK, decision=risk['portfolio'],
                    trigger_ref=identity(risk['base_report_id'], delivery.PORTFOLIO_RISK, risk['after']),
                    reason=risk['impact'], kind='UPDATE', legacy_destination=target)
            for item in outcomes:
                ref = item['member']
                member = Entities(db).get(ref['kind'], ref['object_id'], version=ref['version'])
                register_notification(db, member, {'reason': reason, 'change': item['change']}, assessed_change=True)
            outcome = 'REPORT_REQUIRED'
        # Reconcile only after any replacement notice exists in this transaction.
        delivery.reconcile_reverted_updates(db, target, base=base, portfolio=joint,
                                           unchanged_spot_risk=unchanged_spot_risk)
    comparison_ready = bool(current_binding and base and base.get('report_id') and joint
                            and joint['payload']['market'] == snapshot['market_binding']
                            and joint['payload'].get('allocation_method') == trading_decisions.ALLOCATION_METHOD)
    if comparison_ready and not correction:
        delivery.reconcile_taker_notices(db, target, base, snapshot['market_binding'], run['known_at'])
    if outcome == 'SILENT' and not correction:
        market = frozen_market(db, run)
        status = delivery.context(db, destination=destination(db), at=run['known_at'])
        if status['daily_due'] or status['due_obligation_ids']:
            raise Conflict('daily or due material feedback is outstanding; check the original obligation and delivery')
        if status['pending'] or status['reconcile']:
            raise Conflict('check the original pending report or unknown delivery before choosing silence')
        if not comparison_ready:
            raise Conflict('compare the current portfolio with the actual last display before choosing silence')
        reviewed_states = {}
        hedge = _require_current_feedback_review(db, run, release, market, reviewed_states)
        history_review = _check_history_impact(db, run, market, joint, base, history_review, refs, reviewed_states)
    if correction:
        obligation = delivery.require_report(db, subject='material-feedback', trigger_ref=correction['report_id'],
                                            reason=correction['reason'], kind='CORRECTION', due_at=run['known_at'],
                                            legacy_destination=target)
        outcome, reason = 'REPORT_REQUIRED', correction['reason']
    result = {'outcome': outcome, 'reason': plain(reason, 'actual feedback basis'), 'evidence': refs,
              'decided_at': run['known_at'], 'recorded_by': 'ASSESS_FEEDBACK'}
    if outcome == 'EVIDENCE_LIMITED' and comparison_ready:
        result['evidence_limit'] = _decision_limit(evidence_limit, joint)
    if outcome == 'SILENT':
        if history_review is not None:
            result['history_review'] = history_review
        reviewed = _silent_hedge(db, run, snapshot, hedge)
        if reviewed:
            result['silent_hedge'] = reviewed
    constraints = {}
    if snapshot.get('market_binding') and outcome == 'REPORT_REQUIRED':
        trading_fund_flows.check_report(db, snapshot['market_binding'], result['reason'])
        if target:
            constraints = delivery.dispatch_constraints(db, target, at=run['known_at'])
            if 'dispatch_blocked' in constraints:
                result['dispatch_blocked'] = constraints['dispatch_blocked']
            elif constraints.get('readback_required') and comparison_ready and not correction:
                status = delivery.context(db, destination=target, at=run['known_at'])
                if following := delivery.separate_report(db, target, status, run['known_at']):
                    constraints['separate_report'] = following
    if unchanged_spot_risk is not None:
        result['unchanged_spot_risk'] = unchanged_spot_risk
    if unchanged_monthly_sources:
        result['unchanged_monthly_sources'] = unchanged_monthly_sources
    if correction:
        result.update(correction_of=correction['report_id'], obligation_id=obligation['obligation_id'])
    elif derived_reason:
        result['reason_source'] = 'ALLOCATION_COMPARISON'
    db.metadata(material_key(run['ref']), {**snapshot, 'feedback_assessment': result}, write=True)
    # A live readback requirement belongs to the current attempts, not to
    # the investment assessment reused when the report is eventually frozen.
    return {**result, **constraints}
