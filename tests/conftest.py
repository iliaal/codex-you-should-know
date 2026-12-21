import sqlite3

import pytest

_connect = sqlite3.connect


def _connect_without_fsync(*args, **kwargs):
    connection = _connect(*args, **kwargs)
    try:
        connection.execute("PRAGMA synchronous=OFF")
    except sqlite3.DatabaseError:
        # Leave the error for the code under test, which reports unreadable databases itself.
        pass
    return connection


@pytest.fixture(autouse=True)
def _skip_sqlite_fsync(monkeypatch):
    # Test databases are discarded with tmp_path, so per-commit fsyncs only add disk latency.
    monkeypatch.setattr(sqlite3, "connect", _connect_without_fsync)
