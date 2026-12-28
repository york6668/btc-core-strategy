"""Node-owned, single-writer initialization and current-state recovery."""
from .codec import Conflict, millis
from .database import Database


def run(settings, command, args):
    db = Database(settings)
    try:
        if command in {'backup', 'restore-database'}:
            from . import backup
            return backup.create(db, args.directory) if command == 'backup' else backup.restore(db, args.directory)
        if command != 'select-docker-writer':
            raise ValueError('unsupported administration operation')
        with db.writer(), db.transaction():
            current = db.metadata('writer')
            if current and current.get('owner') == 'DOCKER':
                return current
            if current or db.one("SELECT 1 FROM operations LIMIT 1") or db.one("SELECT 1 FROM entities LIMIT 1"):
                raise Conflict('only an initialized, empty node can select a new writer')
            return db.metadata('writer', {'owner': 'DOCKER', 'changed_ms': millis()}, write=True)
    finally:
        db.close()
