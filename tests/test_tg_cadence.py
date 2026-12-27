"""Offline regression tests for shard_lag.measure."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from fmr_tg_scanner.cadence import measure


class ShardLagTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for part in ['clean', 0, 1, 2, 3]:
            db_path = self.path(part)
            db_path.parent.mkdir(parents=True)
            with closing(sqlite3.connect(db_path)) as db:
                db.executescript("""
                    CREATE TABLE tg_raw_messages(
                        post_key TEXT PRIMARY KEY, content_revision_hash TEXT,
                        shared_body_hash TEXT, last_observed_at REAL, process_status TEXT);
                    CREATE TABLE tg_cleaning_queue(
                        post_key TEXT PRIMARY KEY, content_revision_hash TEXT,
                        shared_body_hash TEXT, enqueued_at REAL, updated_at REAL, status TEXT,
                        next_retry_at REAL DEFAULT 0);
                """)

    def path(self, part):
        if isinstance(part, int):
            part = f'workers/{part}'
        return self.root / part / 'search-v3/search.sqlite'

    def add(self, part, key, rev='r1', seen=80, status='pending'):
        with closing(sqlite3.connect(self.path(part))) as db, db:
            fields = (key, rev, 'body-' + rev, seen)
            db.execute('INSERT INTO tg_raw_messages VALUES(?,?,?,?,?)',
                       (*fields, 'done' if status == 'done' else 'pending'))
            db.execute('INSERT INTO tg_cleaning_queue VALUES(?,?,?,?,?,?,0)', (*fields, seen, status))

    def test_four_shards_and_empty_legacy(self):
        legacy = self.path('legacy')
        legacy.parent.mkdir(parents=True)
        legacy.touch()
        for i in range(4):
            self.add(i, f'key-{i}', seen=75+i)
        self.assertEqual(measure(self.root, 100), {
            'unsynced': 4, 'oldest_seconds': 25, 'conflicting_ties': 0, 'clean': {},
            'due_now': 0, 'due_replaced': 0, 'distinct_due_or_unsynced': 4,
            'by_source': {'legacy': 0, **{f'workers/{i}': 1 for i in range(4)}}})

    def test_only_due_current_revisions_and_no_double_counting(self):
        self.add('clean', 'edited')
        self.add(1, 'edited', 'r2', seen=92)
        self.add(3, 'new')
        self.add('clean', 'retry', status='retry_wait')
        self.add('clean', 'later', status='retry_wait')
        self.add('clean', 'stale')
        with closing(sqlite3.connect(self.path('clean'))) as db, db:
            db.execute("UPDATE tg_cleaning_queue SET next_retry_at=101 WHERE post_key='later'")
            db.execute("UPDATE tg_cleaning_queue SET shared_body_hash='old' WHERE post_key='stale'")
        result = measure(self.root, 100)
        self.assertEqual(result['due_now'], 2)
        self.assertEqual(result['due_replaced'], 1)
        self.assertEqual(result['distinct_due_or_unsynced'], 3)
        self.assertEqual(measure(self.root,101)['distinct_due_or_unsynced'],4)

    def test_edit_age_uses_latest_revision(self):
        self.add(0, 'edited', seen=95)
        with closing(sqlite3.connect(self.path(0))) as db, db:
            db.execute('UPDATE tg_cleaning_queue SET enqueued_at=1')
        self.assertEqual(measure(self.root, 100)['oldest_seconds'],5)

    def test_already_synced(self):
        for i, status in enumerate(('done', 'pending', 'retry_wait')):
            self.add(i, status)
            self.add('clean', status, status=status)
        result = measure(self.root, 100)
        self.assertEqual(result['unsynced'], 0)
        self.assertEqual(result['oldest_seconds'], 0)
        self.assertEqual(result['clean'], {'pending': 1, 'retry_wait': 1})

    def test_newest_edit_wins_across_workers_and_clean(self):
        self.add(0, 'edited', seen=60)
        self.add('clean', 'edited', seen=65, status='done')
        self.add(1, 'edited', 'r2', seen=90)
        self.add(2, 'obsolete', seen=70)
        self.add('clean', 'obsolete', 'r2', seen=95, status='done')
        result = measure(self.root, 100)
        self.assertEqual(result['unsynced'], 1)
        self.assertEqual(result['by_source']['workers/1'], 1)
        self.assertEqual(result['oldest_seconds'], 10)

    def test_duplicate_and_conflicting_tie(self):
        self.add(0, 'duplicate')
        self.add(1, 'duplicate')
        self.add(2, 'tie')
        self.add(3, 'tie', 'r2')
        result = measure(self.root, 100)
        self.assertEqual(result['unsynced'], 1)
        self.assertEqual(result['conflicting_ties'], 1)

    def test_read_only_and_does_not_create_missing_shard(self):
        self.add(0, 'secret-key')
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes())
                    for p in self.root.rglob('*') if p.is_file()}
        before = snapshot()
        self.assertNotIn('secret-key', str(measure(self.root, 100)))
        self.assertEqual(before, snapshot())
        self.path(3).unlink()
        with self.assertRaises(sqlite3.OperationalError):
            measure(self.root, 100)
        self.assertFalse(self.path(3).exists())


if __name__ == '__main__':
    unittest.main()
