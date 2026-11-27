"""The station's store: state and events commit together, numbers are never reused, and a
conflict renumbers in order."""

import sqlite3

import pytest

from meshcore_net.store import SCHEMA_VERSION, SENT_KEEP_MS, Event, Store, StoreError

NOW = 1_796_693_400_000


def ev(n: int) -> Event:
    return Event("command", NOW + n, {"from_call": "KJ5HST", "key_fp": "a1b2c3d4e5f6", "text": f"NET {n}",
                                      "accepted": True})


def test_a_new_store_is_migrated_and_empty(tmp_path):
    s = Store(tmp_path / "station.db")
    assert s.version == SCHEMA_VERSION
    assert s.load_state() is None and s.pending() == [] and s.pending_count() == 0


def test_state_and_events_survive_a_reopen_in_order(tmp_path):
    path = tmp_path / "station.db"
    s = Store(path)
    assert s.commit({"v": 1, "net": None}, [ev(1), ev(2)], NOW) == [1, 2]
    s.close()
    s = Store(path)
    assert s.load_state() == {"v": 1, "net": None}
    assert [e["seq"] for e in s.pending()] == [1, 2]
    assert s.pending()[0] == {"seq": 1, "type": "command", "at": NOW + 1, "data": ev(1).data}
    assert s.commit({"v": 1, "net": "x"}, [ev(3)], NOW) == [3]


def test_a_failed_commit_writes_neither_state_nor_events():
    s = Store(":memory:")
    s.commit({"n": 1}, [ev(1)], NOW)
    bad = Event("command", NOW, {"x": object()})  # not JSON: fails after the state was written in the transaction
    with pytest.raises(TypeError):
        s.commit({"n": 2}, [ev(2), bad], NOW)
    assert s.load_state() == {"n": 1}
    assert [e["seq"] for e in s.pending()] == [1]
    s2_rows = s.db.execute("SELECT state FROM engine").fetchall()
    assert [r["state"] for r in s2_rows] == ['{"n":1}']


def test_a_rolled_back_commit_leaves_the_engine_row_as_it_was(tmp_path):
    """The state row and the outbox share one transaction: if the event insert fails, the
    state written just before it is rolled back too."""
    path = tmp_path / "station.db"
    s = Store(path)
    s.commit({"n": 1}, [], NOW)
    s.db.execute("CREATE TRIGGER no_more BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    with pytest.raises(sqlite3.IntegrityError):
        s.commit({"n": 2}, [ev(1)], NOW)
    s.close()
    assert Store(path).load_state() == {"n": 1}


def test_an_unchanged_state_with_no_events_writes_nothing():
    s = Store(":memory:")
    s.commit({"n": 1}, [], NOW)
    s.db.execute("UPDATE engine SET saved_at = 0")
    assert s.commit({"n": 1}, [], NOW + 1000) == []
    assert s.db.execute("SELECT saved_at FROM engine").fetchone()[0] == 0


def test_sent_events_leave_the_pending_list_and_set_aside_ones_are_never_resent():
    s = Store(":memory:")
    s.commit({}, [ev(i) for i in range(1, 6)], NOW)
    s.mark_sent([1, 2], NOW)
    s.set_aside([3], "events[0].data.text: too long")
    assert [e["seq"] for e in s.pending()] == [4, 5]
    assert s.pending_count() == 2 and s.set_aside_count() == 1
    assert [r["set_aside"] for r in s.recent(5)][2] == "events[0].data.text: too long"


def test_numbers_are_never_reused_after_old_events_are_pruned():
    s = Store(":memory:")
    s.commit({}, [ev(1), ev(2), ev(3)], NOW)
    s.mark_sent([1, 2, 3], NOW)
    s.mark_sent([], NOW + SENT_KEEP_MS + 1)  # prunes everything old except the newest row
    assert [r["seq"] for r in s.recent(10)] == [3]
    assert s.commit({}, [ev(4)], NOW) == [4]


def test_renumbering_after_a_conflict_keeps_order_and_clears_both_ranges():
    s = Store(":memory:")
    s.commit({}, [ev(i) for i in range(1, 6)], NOW)
    s.mark_sent([1, 2], NOW)
    assert s.renumber_pending(above=40) == 3
    assert [(e["seq"], e["at"]) for e in s.pending()] == [(41, NOW + 3), (42, NOW + 4), (43, NOW + 5)]
    assert s.commit({}, [ev(6)], NOW) == [44]
    # The website's highest may be below what this store has already used.
    assert s.renumber_pending(above=10) == 4
    assert [e["seq"] for e in s.pending()] == [45, 46, 47, 48]


def test_a_store_from_a_newer_version_is_refused(tmp_path):
    path = tmp_path / "station.db"
    Store(path).db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(StoreError, match="newer MeshCoreNet"):
        Store(path)


def test_saved_values():
    s = Store(":memory:")
    assert s.get("config") is None
    s.put("config", "{}")
    s.put("config", '{"schema":1}')
    assert s.get("config") == '{"schema":1}'
