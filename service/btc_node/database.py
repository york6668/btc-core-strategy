"""Small transaction boundary shared by CLI, MCP, import and execution."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path

from . import schema
from .codec import Blobs, Conflict, encode, millis


class Database:
    def __init__(self, settings):
        import pymysql
        self.settings = settings
        options = dict(settings['mysql'])
        password_file = options.pop('password_file')
        options['password'] = Path(password_file).read_text().strip()
        options.setdefault('connect_timeout', 10)
        options.setdefault('read_timeout', 120)
        options.setdefault('write_timeout', 120)
        self.connection = pymysql.connect(**options, charset='utf8mb4',
                                          autocommit=False,
                                          cursorclass=pymysql.cursors.DictCursor)
        self.blobs = Blobs(settings['objects'])
        self._wait_on_writer_contention = False
        self._touched_content = False

    def close(self):
        self.connection.close()

    def execute(self, sql, args=()):
        with self.connection.cursor() as cursor:
            cursor.execute(sql, args)
            return cursor.rowcount

    def rows(self, sql, args=()):
        with self.connection.cursor() as cursor:
            cursor.execute(sql, args)
            return list(cursor.fetchall())

    def iter_rows(self, sql, args=()):
        """Stream a large result without buffering it in the client process.

        The caller must consume or close the iterator before issuing another
        query on this connection. In particular, backups use a dedicated
        consistent-snapshot connection for this stream.
        """
        import pymysql
        with self.connection.cursor(pymysql.cursors.SSDictCursor) as cursor:
            cursor.execute(sql, args)
            yield from cursor

    def one(self, sql, args=()):
        rows = self.rows(sql, args)
        return rows[0] if rows else None

    def initialize(self):
        from .market_store import DDL as MARKET_DDL
        from .reader_schema import DDL as READER_DDL
        # MySQL DDL auto-commits; only initialize on explicit service startup.
        for statement in schema.DDL + MARKET_DDL + READER_DDL:
            self.execute(statement)
        self.execute('INSERT IGNORE INTO content_epoch(singleton,revision) VALUES(1,0)')
        if not self.one("SHOW INDEX FROM operations WHERE Key_name='operation_request'"):
            self.execute('ALTER TABLE operations ADD INDEX operation_request(request_digest),'
                         'ADD INDEX operation_result(result_digest)')
        row = self.one('SELECT version FROM node_schema WHERE singleton=1')
        if row and row['version'] == 1:
            from .business_versions import migrate
            migrate(self)
            self.execute('UPDATE node_schema SET version=%s WHERE singleton=1', (schema.VERSION,))
            row['version'] = schema.VERSION
        if row and row['version'] != schema.VERSION:
            raise Conflict('unsupported database schema; explicit migration required')
        if not row:
            self.execute('INSERT INTO node_schema(singleton,version) VALUES(1,%s)', (schema.VERSION,))
        self.connection.commit()

    @contextmanager
    def transaction(self):
        self._touched_content = False
        self.connection.begin()
        try:
            yield self
            self.connection.commit()
        except BaseException:
            if self.connection.open:
                self.connection.rollback()
            raise

    @contextmanager
    def wait_for_writer(self):
        """Keep the scheduled maintenance attempt alive across normal contention."""
        previous = self._wait_on_writer_contention
        self._wait_on_writer_contention = True
        try:
            yield
        finally:
            self._wait_on_writer_contention = previous

    @contextmanager
    def writer(self, timeout=30):
        # Serializes service writers and GC across CLI/MCP/server processes.
        self.connection.rollback()
        lock = 'btc-node:' + self.settings['mysql']['database']
        while True:
            row = self.one('SELECT GET_LOCK(%s,%s) AS acquired', (lock, timeout))
            if row and row['acquired'] == 1:
                break
            # 0 means the lock wasn't granted. Nothing in this phase has
            # executed, so retry only admission. NULL, I/O errors, and errors
            # after entering the context remain real failures.
            if not self._wait_on_writer_contention or not row or row['acquired'] != 0 or timeout <= 0:
                raise Conflict('another node writer is active; retry the same operation')
        try:
            yield
        finally:
            if self.connection.open:
                self.connection.rollback()
                self.one('SELECT RELEASE_LOCK(%s) AS released', (lock,))

    def reject_completed(self, operation_id):
        from .codec import fingerprint
        if self.one('SELECT 1 FROM operation_fences WHERE identity_digest=%s',
                    (fingerprint(operation_id.encode()),)):
            raise Conflict('this operation already completed and its content expired; never replay the effect')

    def content_changed(self):
        if not self._touched_content:
            self.execute('UPDATE content_epoch SET revision=revision+1 WHERE singleton=1')
            self._touched_content = True

    def put_blob(self, data):
        self.content_changed()
        digest = self.blobs.put(data)
        self.execute('INSERT IGNORE INTO blobs(digest,byte_length,created_ms) VALUES(%s,%s,%s)',
                     (digest, len(data), millis()))
        self.execute('UPDATE blobs SET unreferenced_ms=NULL WHERE digest=%s', (digest,))
        return digest

    def value(self, digest):
        return json.loads(self.blobs.get(digest))

    def metadata(self, name, value=None, *, write=False):
        if write:
            digest = self.put_blob(encode(value))
            self.execute('INSERT INTO node_metadata(name,digest) VALUES(%s,%s) '
                         'ON DUPLICATE KEY UPDATE digest=VALUES(digest)', (name, digest))
            refs = set()
            def collect(item):
                if isinstance(item, str):
                    candidate = item.removeprefix('sha256:')
                    if len(candidate) == 64 and all(c in '0123456789abcdef' for c in candidate): refs.add(candidate)
                elif isinstance(item, dict):
                    for v in item.values(): collect(v)
                elif isinstance(item, list):
                    for v in item: collect(v)
            collect(value)
            self.execute('DELETE FROM metadata_blobs WHERE name=%s', (name,))
            for ref in refs:
                self.execute('INSERT IGNORE INTO metadata_blobs(name,digest) SELECT %s,digest FROM blobs WHERE digest=%s', (name,ref))
            return value
        row = self.one('SELECT digest FROM node_metadata WHERE name=%s', (name,))
        return self.value(row['digest']) if row else None
