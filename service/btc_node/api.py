"""Single service boundary used by the socket client, CLI and stdio MCP."""
from __future__ import annotations

import base64
from pathlib import Path

from .codec import Conflict, encode, fingerprint, millis
from .database import Database
from .contracts import validate_object_read
from .entities import Entities
from .series import Series
from . import trading


READS = {'status', 'object.get', 'object.list', 'object.history', 'conditions.due',
         'prices.query', 'prices.products', 'context.public', 'context.personal', 'storage.status',
         'acceptance.window', 'acceptance.status', 'failure.get', 'failure.list', 'model.deep.status', 'model.defect.check',
         'task.status', 'schedule.status', 'schedule.window'} | trading.READS
WRITES = {'object.put', 'review.resolve', 'prices.register', 'prices.ingest', 'prices.repair_seller_references', 'prices.repair_seller_knowledge',
          'evidence.put', 'market.freeze', 'facts.project', 'acceptance.start', 'acceptance.inspect_run', 'acceptance.record', 'acceptance.defect', 'acceptance.repair', 'acceptance.verify_scope', 'failure.resolve',
          'model.deep.claim', 'model.deep.finish', 'model.deep.reconcile', 'model.defect.open', 'model.defect.resolve',
          'task.submit', 'task.assess', 'task.start', 'task.finish', 'task.reconcile', 'task.repair',
          'schedule.tick', 'schedule.claim'} | trading.WRITES
HOST_METHODS = {'core.recover', 'reader.status', 'host.capacity', 'pipeline.status'}


def invoke(database, method, params):
    validate_object_read(method, params)
    from . import business_versions as versions
    if method.startswith(('object.', 'trading.', 'context.')) or method in ('market.freeze', 'facts.project', 'conditions.due'):
        params = versions.resolve_references(database, params)
    result = _invoke(database, method, params)
    if (method == 'trading.personal_ready' and params.keys() == {'run_ref'}
            and result.get('account_snapshot')):
        bound = _bound_policy(database, params['run_ref'])
        if bound:
            result = {**result, 'bound_agreement_hash': bound}
    return versions.present(database, method, params, result)


def _invoke(database, method, params):
    if method in trading.READS | trading.WRITES:
        return trading.invoke(database, method, params)
    objects, series = Entities(database), Series(database)
    params = dict(params)
    if method in {'object.get','object.list','object.history','conditions.due'}:
        binding=params.pop('market_binding',None)
        personal=params.get('scope')=='PERSONAL'
        if method=='object.history':
            owner=objects.get(params['kind'],params['object_id'])
            personal=bool(owner and owner['scope']=='PERSONAL')
        if personal:
            bound=objects.available(objects.get('DECISION', binding['object_id'], version=binding['version'])) if binding else None
            if not bound or bound['scope']!='PUBLIC' or bound['digest']!=binding['digest']:
                raise ValueError('freeze independent market judgement before reading personal objects')
    if method.startswith('acceptance.'):
        from . import acceptance
        return getattr(acceptance, method.split('.')[1])(database, **params)
    if method.startswith('failure.'):
        from . import failures
        return getattr(failures, 'listing' if method == 'failure.list' else method.split('.')[1])(database, **params)
    if method.startswith('model.'):
        from . import deep_gate
        action = method.split('.')[-1]
        if method == 'model.deep.status': return deep_gate.status(database)
        if method == 'model.defect.check': return deep_gate.check_scope(database, **params)
        if method == 'model.deep.claim': return deep_gate.claim(database, **params)
        if method == 'model.deep.finish': return deep_gate.finish(database, **params)
        if method == 'model.deep.reconcile': return deep_gate.reconcile_unknown(database, **params)
        if method == 'model.defect.open': return deep_gate.open_fault(database, **params)
        if method == 'model.defect.resolve': return deep_gate.resolve_fault(database, **params)
        raise ValueError('unsupported model gate method: ' + action)
    if method.startswith('task.'):
        from . import tasks
        action = method.split('.')[-1]
        return getattr(tasks, action)(database, **params)
    if method.startswith('schedule.'):
        from . import scheduler
        action = method.split('.')[-1]
        return getattr(scheduler, action)(database, **params)
    if method == 'status':
        return {'schema': database.one('SELECT version FROM node_schema WHERE singleton=1')['version'],
                'writer': database.metadata('writer'),
                'trading': {'active': database.one("SELECT 1 FROM entities WHERE kind='DECISION' AND object_id=%s",
                                                       ('trading/market/allocation',)) is not None,
                            'service_sources': {
                                name: fingerprint((Path(__file__).parent / name).read_bytes())
                                for name in trading.SERVICE_SOURCES}},
                'pending_operations': database.rows("SELECT operation_id,status,started_ms FROM operations WHERE status<>'COMMITTED'"),
                'objects': database.rows('SELECT kind,scope,COUNT(*) AS count FROM entities GROUP BY kind,scope')}
    if method in ('object.put', 'market.freeze'):
        spec = params['spec']
        if spec.get('active', True) and spec['kind'] != 'REVIEW':
            if not isinstance(spec.get('purpose'), str) or not spec['purpose'].strip():
                raise ValueError('an analytical object needs an explicit current purpose')
            if not spec.get('valid_until') or millis(spec['valid_until']) <= millis():
                raise ValueError('provide the end of the current analytical use')
            for ref in spec.get('dependencies', ()):
                if ref.get('type') == 'ENTITY' and not objects.available(
                        objects.get(ref['kind'], ref['object_id'], version=ref.get('version'))):
                    raise Conflict('a new analytical use cannot cite an expired object')
    if method == 'object.get':
        selected = dict(params)
        scope = selected.pop('scope')
        result = objects.get(**selected)
        if result and result['scope'] != scope:
            raise ValueError('object belongs to a different analysis phase')
        return objects.available(result)
    if method == 'object.list':
        return objects.list(**params)
    if method == 'object.history':
        return objects.history(**params)
    if method == 'object.put':
        if set(params) != {'spec', 'expected_version'}:
            raise ValueError('only spec and expected_version are accepted')
        spec = params['spec']
        if spec['object_id'].startswith('trading/'):
            raise ValueError('formal trading records use the closed-loop service')
        if not isinstance(spec.get('payload'), dict):
            raise ValueError('typed business payload must be an object')
        if spec['kind'] == 'DELIVERY':
            raise ValueError('delivery changes use the native delivery protocol and its validated projection')
        if spec['kind'] == 'ALLOCATION':
            market = spec['payload'].get('market_binding', {})
            reference = objects.get('DECISION', market.get('object_id', ''), version=market.get('version'))
            if not objects.available(reference) or reference['scope'] != 'PUBLIC' or reference['digest'] != market.get('digest'):
                raise ValueError('allocation requires the frozen independent market judgement')
        return objects.put(**params)
    if method == 'review.resolve':
        objects.resolve(**params)
        return {'resolved': params['requirement']}
    if method == 'conditions.due':
        return objects.due(**params)
    if method == 'prices.register':
        return series.instrument(**params)
    if method == 'prices.ingest':
        return series.ingest(**params)
    if method == 'prices.query':
        return series.query(**params)
    if method == 'prices.products':
        return series.products(**params)
    if method == 'prices.repair_seller_references':
        return series.repair_seller_references(**params)
    if method == 'prices.repair_seller_knowledge':
        return series.repair_seller_knowledge(**params)
    if method == 'evidence.put':
        data = base64.b64decode(params['base64'], validate=True)
        if len(data) > 24 * 1024 * 1024:
            raise ValueError('split evidence exceeding 24 MiB')
        return {'digest': database.put_blob(data), 'bytes': len(data)}
    if method == 'market.freeze':
        from . import deep_gate
        if not deep_gate.check_scope(database, scope='btc/market')['allowed']:
            raise Conflict('known public-market defect blocks a new freeze')
        if set(params) != {'spec', 'expected_version'}:
            raise ValueError('only spec and expected_version are accepted')
        spec = params['spec']
        if spec['object_id'].startswith('trading/'):
            raise ValueError('formal trading records use the closed-loop service')
        if spec['kind'] != 'DECISION' or spec['scope'] != 'PUBLIC':
            raise ValueError('only an independent public judgement may be frozen')
        result = objects.put(**params)
        frozen = objects.get('DECISION', spec['object_id'])
        return {**result, 'market_binding': {field: frozen[field] for field in ('object_id', 'version', 'digest')}}
    if method == 'context.public':
        return {'objects': objects.list(scope='PUBLIC', **params),
                'due': objects.due(scope='PUBLIC'), 'personal_inputs': 'WITHHELD'}
    if method == 'context.personal':
        binding = params['market_binding']
        frozen = objects.available(objects.get('DECISION', binding['object_id'], version=binding['version']))
        if not frozen or frozen['scope'] != 'PUBLIC' or frozen['digest'] != binding['digest']:
            raise ValueError('freeze independent market judgement before requesting personal context')
        return {'market': frozen, 'objects': objects.list(scope='PERSONAL'),
                'due': objects.due(scope='PERSONAL'),
                'fact_authority': 'confirmed local files; recommendations never change holdings'}
    if method == 'facts.project':
        supplied = dict(params)
        binding = supplied.pop('market_binding')
        frozen = objects.available(objects.get('DECISION', binding['object_id'], version=binding['version']))
        if not frozen or frozen['scope'] != 'PUBLIC' or frozen['digest'] != binding['digest']:
            raise ValueError('freeze independent market judgement before extracting personal facts')
        from .fact_views import project
        return project(database, **supplied)
    if method == 'storage.status':
        from .lifecycle import status
        return status(database)
    raise ValueError('unsupported service method: ' + method)


def dispatch(settings, request):
    method, params = request['method'], request.get('params', {})
    if method == 'core.recover':
        return recover_reconciliation(settings, **params)
    if method == 'host.capacity':
        db=Database(settings)
        try:
            from .lifecycle import record_host_capacity
            return record_host_capacity(db,params)
        finally:db.close()
    if method == 'pipeline.status':
        from .acceptance import pipeline
        db = Database(settings)
        try:
            db.execute('START TRANSACTION READ ONLY')
            return pipeline(db, **params)
        finally:
            db.close()
    if method == 'reader.status':
        if params:
            raise ValueError('reader.status takes no arguments')
        from .reader_store import status
        db = Database(settings)
        try:
            db.execute('START TRANSACTION READ ONLY')
            return status(db)
        finally:
            db.close()
    if method not in READS | WRITES:
        raise ValueError('unsupported service method')
    database = Database(settings)
    try:
        if method in READS:
            with database.transaction():
                return invoke(database, method, params)
        operation_id = request.get('operation_id')
        if not isinstance(operation_id, str) or not 0 < len(operation_id) <= 191:
            raise ValueError('stable operation_id required for retryable writes')
        with database.writer(), database.transaction():
            return _write_operation(database, request)
    finally:
        database.close()


def _prior_operation(database, operation_id, request_digest):
    """Check this exact transaction before returning any replayable result."""
    if (database.metadata('writer') or {}).get('owner') != 'DOCKER':
        raise Conflict('comparison mode is read only; the Docker writer has not been activated')
    if database.one("SELECT operation_id FROM operations WHERE status<>'COMMITTED' LIMIT 1"):
        raise Conflict('recover the interrupted core operation before another business write')
    database.reject_completed(operation_id)
    prior = database.one('SELECT * FROM operations WHERE operation_id=%s', (operation_id,))
    if prior:
        if prior['request_digest'] != request_digest:
            raise Conflict('operation_id already used for another request')
        if prior['status'] != 'COMMITTED':
            raise Conflict('operation needs recovery before retry')
    return prior


def _bound_policy(database, run_ref):
    # Only the original transaction may certify a binding. Comparison
    # readers, interrupted operations and old receipts give no shortcut.
    key = 'trading-policy:' + fingerprint(run_ref.encode())
    request = {'method': 'trading.bind_policy', 'params': {'run_ref': run_ref}}
    try:
        prior = _prior_operation(database, key, fingerprint(encode(request)))
    except Conflict:
        return
    if not prior:
        return
    result = database.value(prior['result_digest'])
    state = result.get('status') or {}
    if state.get('state') == 'CURRENT' and not state.get('unavailable') and (
            result.get('policy_version') or {}).get('version'):
        return result.get('agreement_hash')


def _write_operation(database, request):
    """One writer/transaction owner calls this for the original stable ID."""
    method, params, operation_id = request['method'], request.get('params', {}), request['operation_id']
    # Preserve the bytes seen at admission, even if the command normalizes
    # a nested field. An explicit validation rejection needs no disk copy.
    original = encode({'method': method, 'params': params})
    request_digest = fingerprint(original)
    prior = _prior_operation(database, operation_id, request_digest)
    if prior:
        result = database.value(prior['result_digest'])
        if method in {'model.deep.claim', 'task.start', 'schedule.claim'}:
            # A lost admission response may have preceded a real launch.
            # An idempotent replay is never permission to launch again.
            return {**result, 'action': 'RECONCILE_EXISTING_NO_LAUNCH'}
        if method == 'trading.receiver' and result.get('action') == 'CREATE':
            return {**result, 'action': 'RECONCILE'}
        if method == 'trading.record_delivery' and params.get('action') == 'BEGIN_NOTICE':
            return {**result, 'ready_to_send': False}
        if method == 'trading.begin_delivery':
            return {**{k: v for k, v in result.items() if k != 'request_body'}, 'ready_to_send': False}
        return result
    result = invoke(database, method, params)
    database.put_blob(original)
    result_digest = database.put_blob(encode(result))
    if method.startswith('trading.'):
        from . import acceptance
        acceptance.observe(database, method, params, result, request_digest, result_digest, millis())
    database.execute('INSERT INTO operations(operation_id,request_digest,status,started_ms,finished_ms,'
                     'result_digest) VALUES(%s,%s,%s,%s,%s,%s)',
                     (operation_id, request_digest, 'COMMITTED', millis(), millis(), result_digest))
    return result


def recover_reconciliation(settings, *, operation_id, original_request):
    """Resolve only the saved original node transaction, never an external run.

    Absence alone is not proof that a late request cannot still arrive. Under
    the same writer barrier, settle using its exact original ID/request; both
    the delayed original dispatcher and later recovery see that one commit.
    """
    if (not isinstance(original_request, dict)
            or set(original_request) != {'method', 'params', 'operation_id'}
            or original_request['method'] != 'task.reconcile'
            or original_request['operation_id'] != operation_id):
        raise ValueError('exact original task.reconcile request required')
    params = original_request['params']
    if (not isinstance(params, dict)
            or set(params) - {'task_id', 'attempt_id', 'outcome', 'evidence_ref', 'completion_ref'}
            or not {'task_id', 'attempt_id', 'outcome', 'evidence_ref'} <= set(params)
            or not isinstance(params['attempt_id'], str)
            or not isinstance(operation_id, str) or not 0 < len(operation_id) <= 191
            or operation_id != 'schedule-reconcile-' + params['attempt_id']
            or params['evidence_ref'] != 'node-worker/' + params['attempt_id'] + '/reconcile-intent.json'):
        raise ValueError('original attempt and reconciliation intent binding required')
    database = Database(settings)
    try:
        with database.writer(), database.transaction():
            result = _write_operation(database, original_request)
            return {'recovery': 'ORIGINAL_NODE_TRANSACTION_RECONCILED',
                    'operation_id': operation_id, 'result': result}
    finally:
        database.close()
