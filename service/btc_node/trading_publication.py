"""Private report publication and short, independent native notifications.

The report, its destination and the original attempt never follow a changed
route. A confirmed Page is evidence of publication, not of a person reading
it. A thread ID alone is not evidence that the notification was displayed.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from .codec import Conflict, fingerprint, identity, millis, stamp, utc

SCHEMA = 'BTC_PRIVATE_PAGE_V1'
TITLE = '资产配置与交易系统｜正式报告'
JST = ZoneInfo('Asia/Tokyo')


def _cursor(page_id):
    return 'trading.report.page.' + identity(page_id)


def target(db):
    config = json.loads(Path(db.settings['host_node_config']).read_bytes())
    value = config.get('report_page') or {}
    policy = (config.get('policy_publication') or {}).get('private_page') or {}
    key = value.get('page_id')
    if (not isinstance(key, str) or not re.fullmatch(r'page_[a-f0-9]{32}', key)
            or value.get('page_url') != 'https://chatgpt.com/space/' + key
            or key == policy.get('page_id') or not policy.get('owner') or value.get('owner') != policy['owner']
            or value.get('title') != TITLE or type(value.get('sequence')) is not int or value['sequence'] < 0):
        raise Conflict('verify the original private report Page and owner separately from the policy')
    last = db.metadata(_cursor(key)) or {}
    return {k: value[k] for k in ('page_id', 'page_url', 'title', 'owner')} | {
        'sequence': last.get('sequence', value['sequence'])}


def anchor(page):
    return page['page_id'] + '@' + str(page['sequence'])


def display(receipt):
    return receipt.get('page', {}) if receipt.get('schema') == SCHEMA else receipt.get('assistant', {})


def validate(report, receipt, body=None):
    page = receipt.get('page') or {}
    frozen = report.get('publication') or {}
    attempt = report.get('attempt') or {}
    seq = page.get('sequence')
    if (not frozen or receipt.get('schema') != SCHEMA or receipt.get('destination') != frozen
            or receipt.get('attempt_id') != attempt.get('attempt_id') or not attempt.get('attempt_id')
            or attempt.get('publication') != frozen or attempt.get('anchor_ref') != anchor(frozen)
            or receipt.get('request_ref') != attempt['attempt_id'] or not receipt.get('verified_by')
            or page.get('page_id') != frozen['page_id'] or page.get('owner') != frozen['owner']
            or page.get('title') != TITLE or page.get('owner_only') is not True
            or type(seq) is not int or seq <= frozen['sequence'] or page.get('projected') != seq
            or page.get('record_ref') != anchor(page) or not page.get('body')
            or receipt.get('record_refs') != [attempt['attempt_id'], page['record_ref']]
            or not millis(attempt['started_at']) <= millis(page['completed_at']) <= millis(receipt['checked_at']) <= millis()
            or fingerprint(page['body'].encode('utf-8')) != report['body_hash']
            or (body is not None and body != page['body'])):
        raise Conflict('require the original Page, sole owner, updated revision and complete frozen text')
    return 'EXACT'


def link(report, run_ref, destination):
    receipt = report.get('receipt') or {}
    if (report.get('status') != 'DELIVERED' or report.get('destination') != destination
            or report.get('text_match') != 'EXACT' or not report.get('run_ref')):
        return None
    try:
        validate(report, receipt)
    except (KeyError, TypeError, Conflict, ValueError):
        return None
    page = receipt['page']
    url = receipt['destination']['page_url']
    scope = 'CURRENT' if report['run_ref'] == run_ref else 'EARLIER'
    when = utc(page['completed_at']).astimezone(JST).strftime('%Y-%m-%d %H:%M JST')
    return {'report_id': report['report_id'], 'scope': scope, 'run_ref': report['run_ref'],
            'request_ref': receipt['attempt_id'], 'record_ref': page['record_ref'], 'url': url,
            'checked_at': receipt['checked_at'], 'channel': 'PRIVATE_PAGE', 'sequence': page['sequence'],
            'markdown': f'[最新正式报告]({url})，{when} 已核对本次发布内容'}


def _index(destination):
    return 'trading.publication.notifications.' + identity(destination['thread_id'])


def _notice(report_id):
    return 'trading.publication.notice.' + identity(report_id)


def notification(db, report_id):
    return db.metadata(_notice(report_id))


def pending(db, destination):
    return [item for key in db.metadata(_index(destination)) or [] if (item := notification(db, key))]


def publish(db, report, receipt):
    target_page = target(db)
    page = receipt['page']
    if report['publication'] != target_page:
        raise Conflict('check the original revision. Do not overwrite a newer publication')
    validate(report, receipt)
    db.metadata(_cursor(page['page_id']), {'report_id': report['report_id'], 'sequence': page['sequence'],
                                           'body_hash': report['body_hash']}, write=True)
    from .trading_delivery import _receiver
    waiting = []
    for old in pending(db, report['destination']):
        if old['state'] == 'PENDING':
            db.metadata(_notice(old['report_id']), {**old, 'state': 'SUPERSEDED_UNSENT',
                        'replaced_by': report['report_id']}, write=True)
        else:
            waiting.append(old['report_id'])
    kind = {'DAILY': '日报', 'UPDATE': '重要更新', 'RISK': '风险提醒',
            'CORRECTION': '更正'}.get(report['document'].get('purpose'), '报告')
    when = utc(report['document']['assessed_at']).astimezone(JST).strftime('%Y-%m-%d %H:%M:%S JST')
    # Never enqueue the report, an account fact or a request to reconstruct it.
    text = f'资产配置{kind}已发布，评估于 {when}。[查看最新正式报告]({target_page["page_url"]})。无需复述或分析。'
    entry = {'report_id': report['report_id'], 'attempt_id': receipt['attempt_id'], 'state': 'PENDING',
             'receiver': _receiver(report), 'page_ref': page['record_ref'], 'text': text, 'run_ref': report['run_ref']}
    db.metadata(_notice(report['report_id']), entry, write=True)
    db.metadata(_index(report['destination']), [*waiting, report['report_id']], write=True)


def record_notice(db, report, action, receipt, run_ref):
    from .trading_delivery import receiver
    key = report['report_id']
    entry = notification(db, key)
    if (not entry or report['status'] != 'DELIVERED' or receipt.get('attempt_id') != entry['attempt_id']
            or receipt.get('page_ref') != entry['page_ref'] or entry['receiver'] != receipt.get('receiver')):
        raise Conflict('match the original publication and the private notification channel')
    state = entry['state']
    if action == 'BEGIN_NOTICE':
        if state != 'PENDING':
            return {'status': 'NOTICE_' + state, 'report_id': key, 'ready_to_send': False}
        cursor = receipt.get('anchor_ref')
        page = target(db)
        if (not isinstance(cursor, str) or not cursor.strip() or anchor(page) != entry['page_ref']
                or receiver(db, report['destination'])['receiver'] != entry['receiver']
                or any(row['state'] in ('SENDING', 'ACCEPTED', 'BLOCKED') for row in pending(db, report['destination']))):
            raise Conflict('verify the original pending notice and current private cursor first')
        entry.update(state='SENDING', started_at=stamp(), run_ref=run_ref, anchor_ref=cursor)
    elif action == 'ACK_NOTICE' and state == 'SENDING':
        if receipt.get('thread_id') != entry['receiver']['thread_id']:
            raise Conflict('a different thread cannot acknowledge this notification')
        entry.update(state='ACCEPTED', accepted_at=stamp())
    elif action == 'VERIFY_NOTICE' and state in ('SENDING', 'ACCEPTED'):
        from .trading_delivery import _restore_links
        checked = receipt['checked_at']
        message = receipt.get('message_ref')
        if (not message or message == entry['anchor_ref'] or receipt.get('anchor_ref') != entry['anchor_ref']
                or receipt.get('role') != 'user' or receipt.get('truncated') is not False
                or not isinstance(receipt.get('text'), str) or _restore_links(receipt['text']) != entry['text']
                or not millis(entry['started_at']) // 1000 <= millis(receipt['message_at']) // 1000
                <= millis(checked) // 1000 <= millis() // 1000):
            raise Conflict('use the exact visible notification after its original cursor')
        bound = 'trading.notice.message.' + identity(entry['receiver']['thread_id'], message)
        if db.metadata(bound):
            raise Conflict('this visible notification is already recorded')
        db.metadata(bound, key, write=True)
        entry.update(state='VISIBLE', message_ref=message, checked_at=checked, message_at=receipt['message_at'])
        index = _index(report['destination'])
        db.metadata(index, [k for k in db.metadata(index) if k != key], write=True)
    elif action == 'BLOCK_NOTICE' and state == 'SENDING' and receipt.get('refusal'):
        entry.update(state='BLOCKED', reason=receipt['refusal'], checked_at=stamp())
    else:
        raise Conflict('recover the original notification only. Do not resend')
    db.metadata(_notice(key), entry, write=True)
    return {'status': 'NOTICE_' + entry['state'], 'report_id': key, 'notification': entry,
            'ready_to_send': action == 'BEGIN_NOTICE'}
