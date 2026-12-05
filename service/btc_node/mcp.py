"""MCP stdio adapter; domain calls use the very same dispatcher as CLI."""
from __future__ import annotations

import json
import sys

from .api import READS, WRITES
from .codec import encode
from .contracts import PARAMETERS


DESCRIPTIONS = {
    'schedule.status': 'Read the node-owned BTC scheduler mode, durable batches and heartbeat.',
    'schedule.window': 'Read the node-owned next execution window and recent scheduler tick.',
    'schedule.tick': 'Admit actual reader increments and original due conditions under the existing MySQL writer.',
    'schedule.claim': 'Atomically claim one eligible pinned task in active mode; replay never launches twice.',
    'task.status': 'Read persistent BTC execution obligations and their blockers without treating them as market conclusions.',
    'task.submit': 'Register an evidence-bound business question under a stable issue and pinned release; duplicate input is reused.',
    'task.assess': 'Distinguish an outstanding question from current permission to execute it, including faults and unresolved deep calls.',
    'task.start': 'Atomically admit one pinned attempt; deep research also reserves an identity-bound BTC-wide claim.',
    'task.finish': 'Record the actual original attempt result; failure and unknown remain blocked.',
    'task.reconcile': 'Reconcile an in-flight or uncertain original attempt without replaying its external effects.',
    'task.repair': 'Explicitly rebase a stopped task after changed input or release and verified repair evidence; retains prior attempts.',
    'model.deep.status': 'Read BTC-wide original deep-call claims, legacy day history and open defect state from the authoritative node.',
    'model.defect.check': 'Check whether an open authoritative defect blocks an ordinary affected model stage before work begins.',
    'model.deep.claim': 'Atomically reserve one identity-bound research BTC call before launch; no project calendar cap. Replays never authorize launch.',
    'model.deep.finish': 'Record the actual original deep-call outcome; failure and unknown retain their original identity and recovery requirements.',
    'model.deep.reconcile': 'Verify the original in-flight or unknown call outcome without launching a replacement.',
    'model.defect.open': 'Stop the affected scope for a known deterministic, semantic, service, permission or unknown fault.',
    'model.defect.resolve': 'Resume an affected scope only after the bound repair and recovery evidence is reviewed.',
    'context.public': 'Prepare public objects and outstanding conditions before market judgement. Personal data is withheld.',
    'market.freeze': 'Freeze the independent market judgement with version and evidence binding before personal adaptation.',
    'context.personal': 'Get confirmed fact projections, portfolio and outstanding reviews using an already frozen market binding.',
    'prices.query': 'Query one exact product and unit in an event window using only information known at as_of.',
    'object.get': 'Continue a region, retest, hypothesis, plan, research issue or delivery by stable identity and optional historical version.',
    'object.put': 'Commit an evidence-bound business judgement with expected_version. Does not infer fills, confirmations or market meaning.',
    'conditions.due': 'List conditions due by time or changed dependencies, including objects absent from reports.',
    'review.resolve': 'Resolve an affected condition using a stored, current, explicitly bound REVIEW.',
    'storage.status': 'Read logical content size, unique content bytes and retention/maintenance status.',
    'failure.get': 'Read a fault receipt and its explicit versioned resolution. Age and later runs do not imply closure.',
    'failure.list': 'List operational fault identities and explicit closure state, including retained closure records after process-file expiry.',
    'failure.resolve': 'Bind an actual successful recovery operation to the exact fault receipt version; retain its process file for 14 days after confirmation, with evidence/dependency protection.',
}
NODE_ONLY = {'schedule.tick', 'schedule.claim'} | {
    name for name in WRITES if name.startswith('trading.')
} | {'trading.web_sync_status', 'trading.personal', 'trading.personal_ready', 'trading.feedback', 'trading.preview_report', 'trading.research_archive',
     'trading.research_result'}
EXPOSED = (READS | WRITES) - NODE_ONLY


def run(settings):
    from .__main__ import answer, call
    for line in sys.stdin.buffer:
        request = {}
        try:
            request = json.loads(line)
            method = request['method']
            if 'id' not in request:
                continue
            if method == 'initialize':
                result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                          'serverInfo': {'name': 'btc-node', 'version': '1.0.0'}}
            elif method == 'ping':
                result = {}
            elif method == 'tools/list':
                result = {'tools': [{'name': name.replace('.', '_'),
                         'description': DESCRIPTIONS.get(name, name + ' through the BTC data service'),
                         'inputSchema': {'type': 'object', 'properties': {'params': PARAMETERS[name],
                                          'operation_id': {'type': 'string'}}, 'required': ['params'] +
                                         (['operation_id'] if name in WRITES else []), 'additionalProperties': False}}
                         for name in sorted(EXPOSED)]}
            elif method == 'tools/call':
                given = request['params']
                names = {name.replace('.', '_'): name for name in EXPOSED}
                arguments = given.get('arguments', {})
                if not isinstance(arguments, dict) or set(arguments) - {'params', 'operation_id'}:
                    raise ValueError('invalid method arguments')
                rpc = {**arguments, 'method': names[given['name']]}
                response = answer(settings, rpc) if settings.get('direct') else call(settings['socket'], rpc)
                result = {'content': [{'type': 'text', 'text': json.dumps(response, ensure_ascii=False)}],
                          'isError': not response['ok']}
            else:
                raise ValueError('unsupported MCP method')
            outgoing = {'jsonrpc': '2.0', 'id': request['id'], 'result': result}
        except (ValueError, KeyError, TypeError):
            outgoing = {'jsonrpc': '2.0', 'id': request.get('id'),
                        'error': {'code': -32602, 'message': 'invalid method or arguments'}}
        sys.stdout.buffer.write(encode(outgoing))
        sys.stdout.buffer.flush()
