from fmr_tg_scanner.storage import SQLiteDB


def test_frontier_allows_slow_audit_backup(tmp_path):
    db = SQLiteDB(tmp_path / "search.sqlite")
    try:
        assert db.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 90000
    finally:
        db.close()
