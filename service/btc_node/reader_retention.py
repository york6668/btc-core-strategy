"""Retire receipt payloads without changing the current report or price history."""

from .codec import identity
from .reader_store import COMMON_HEADERS, native


PROJECTION_SUMMARY = 'reader.price_projection'


def projection_summary(result):
    return {**{k: result[k] for k in ('at_ms', 'status', 'processed', 'remaining') if k in result},
            'gap_count': len(result['gaps'])}


def expired(db):
    """A successfully extracted, superseded attachment no longer serves the reader."""
    if not native(db):
        return
    from .reader_store import reader_module
    report_asset = reader_module(db.settings, 'market_reader').report_asset
    latest = {}
    for r in db.iter_rows('SELECT chat_id,message_id,text FROM collector_messages '
                          'WHERE text IS NOT NULL ORDER BY message_id DESC'):
        asset = report_asset(r['text'])
        if asset:
            latest.setdefault((r['chat_id'], asset), r['message_id'])
    projected = {r['document_key']: r['digest'] for r in db.iter_rows(
        "SELECT document_key,digest FROM projection_sources WHERE outcome IN ('READER_PRICES_V1','READER_INVALID_V1')")}
    newest = {(row['chat_id'], row['parent_id']): row['latest'] for row in db.iter_rows(
        'SELECT a.chat_id,a.parent_id,MAX(a.message_id) latest FROM collector_attachments a '
        'JOIN collector_messages m ON a.chat_id=m.chat_id AND a.message_id=m.message_id AND a.revision=m.revision '
        'GROUP BY a.chat_id,a.parent_id')}
    for r in db.iter_rows(
        'SELECT a.chat_id,a.message_id,a.revision,a.parent_id,a.raw_digest,p.text,b.byte_length,'
        'm.revision AS current_revision FROM collector_attachments a LEFT JOIN blobs b ON b.digest=a.raw_digest '
        'LEFT JOIN collector_messages p ON p.chat_id=a.chat_id AND p.message_id=a.parent_id '
        'LEFT JOIN collector_messages m ON m.chat_id=a.chat_id AND m.message_id=a.message_id'):
        key = (r['chat_id'], r['message_id'], r['revision'])
        if r['raw_digest'] and projected.get(identity('reader-prices', *key)) != r['raw_digest']:
            continue
        if r['revision'] == r['current_revision']:
            if r['text'] is None:
                continue  # Orphan can still determine the newest symbol.
            asset = report_asset(r['text'])
            if not asset or (r['parent_id'] >= latest.get((r['chat_id'], asset), r['parent_id'])
                             and newest.get((r['chat_id'], r['parent_id'])) == r['message_id']):
                continue
        yield key, r['raw_digest'], r['byte_length'] or 0


# Unrelated Telegram messages are not owned by the market collector. Only
# positive report identities can retire their text and derived evidence.
DETAILS = {
    'collector_validation_history': ('validation_id', 'chat_id', 'message_id', 'revision'),
    'collector_download_failures': ('chat_id', 'message_id', 'revision', 'attempt'),
    'message_revisions': ('revision_id', 'chat_id', 'message_id', 'content_fingerprint'),
    'collector_revisions': ('chat_id', 'message_id', 'revision'),
    'messages': ('chat_id', 'message_id', 'last_seen_at_utc'),
    'collector_updates': ('update_id', 'digest', 'status'),
    'collector_messages': ('chat_id', 'message_id', 'revision', 'update_id'),
}
PRIMARY = {'messages': 2, 'collector_messages': 2, 'collector_revisions': 3, 'collector_download_failures': 4}


def obsolete_messages(db, receipts):
    discard = {k: set() for k in DETAILS}
    if not native(db):
        return discard
    from .reader_store import reader_module
    report_asset = reader_module(db.settings, 'market_reader').report_asset
    def topic(text):
        if (text or '').startswith(COMMON_HEADERS):
            return 'COMMON'
        return report_asset(text)

    latest, parents, children, retained = {}, set(), set(), set()
    for row in db.iter_rows('SELECT chat_id,message_id,text FROM collector_messages WHERE text IS NOT NULL '
                            'ORDER BY message_id DESC'):
        symbol = topic(row['text'])
        if symbol:
            marker = row['chat_id'], symbol
            if marker in latest:
                parents.add((row['chat_id'], row['message_id']))
            else:
                latest[marker] = row['message_id']
    for r in db.iter_rows('SELECT chat_id,message_id,parent_id,revision,download_status FROM collector_attachments'):
        key = r['chat_id'], r['message_id'], r['revision']
        if key in receipts or r['download_status'] == 'expired':
            children.add(key[:2])
        else:
            retained.update((key[:2], (r['chat_id'], r['parent_id'])))
    stale = (parents | children) - retained
    updates = set()
    for r in db.iter_rows('SELECT chat_id,message_id,revision,update_id FROM collector_messages'):
        if (r['chat_id'], r['message_id']) in stale:
            discard['collector_messages'].add(tuple(r[k] for k in DETAILS['collector_messages']))
            updates.add(r['update_id'])
    for r in db.iter_rows('SELECT chat_id,message_id,last_seen_at_utc,current_text FROM messages'):
        symbol = topic(r['current_text'])
        chat, msg = r['chat_id'], r['message_id']
        if symbol and msg < latest.get((chat, symbol), msg) and (chat, msg) not in retained:
            stale.add((chat, msg))
            discard['messages'].add((chat, msg, r['last_seen_at_utc']))
    for table in ('collector_revisions', 'message_revisions', 'collector_validation_history', 'collector_download_failures'):
        fields = DETAILS[table]
        for row in db.iter_rows('SELECT ' + ','.join(fields) + ' FROM ' + table):
            msg = row['chat_id'], row['message_id']
            if msg in stale or ('revision' in row and (*msg, row['revision']) in receipts):
                discard[table].add(tuple(row[k] for k in fields))
    # Only the confirmed reader cursor is allowed to retire dedup evidence.
    for r in db.iter_rows("SELECT u.update_id,u.digest,u.status FROM collector_updates u JOIN sync_state s "
                          "ON s.singleton_id=1 AND u.update_id<s.last_update_id WHERE u.status='stored'"):
        if r['update_id'] in updates:
            discard['collector_updates'].add((r['update_id'], r['digest'], r['status']))
    return discard
