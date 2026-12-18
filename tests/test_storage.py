import sqlite3

import pytest

from rupost_bot.storage import InstanceLock, Store


def test_restart_keeps_jobs_cursor_pause_and_delivery_mapping(tmp_path):
    path = tmp_path / "state.sqlite3"
    first = Store(path)
    assert first.ensure_epoch("account", 100, 10) == "initial"
    first.enqueue("account", 100, 12, [(11, "one"), (12, "two")])
    first.delivered(first.ready("account", 0)["id"], 42)
    first.pause("account", True)
    first.close()
    second = Store(path)
    try:
        assert second.state("account")["cursor"] == 12
        assert second.paused("account")
        assert second.pending("account") == 1
        assert second.ready("account", 0)["uid"] == 12
        assert second.db.execute("SELECT telegram_id FROM outbox WHERE uid=11").fetchone()[0] == 42
    finally:
        second.close()


def test_unique_uid_scoped_by_epoch_and_account(store):
    store.ensure_epoch("a", 1, 0)
    store.ensure_epoch("b", 1, 0)
    for _ in range(2):
        store.enqueue("a", 1, 1, [(1, "a")])
    store.enqueue("b", 1, 1, [(1, "b")])
    assert store.pending("a") == 1
    assert store.pending("b") == 1
    assert store.ensure_epoch("a", 2, 99) == "reset"
    assert store.pending("a") == 0
    assert store.state("a")["cursor"] == 99
    assert store.pending("b") == 1


def test_outbox_and_cursor_are_atomic_on_disk_failure(store):
    store.ensure_epoch("a", 1, 0)
    store.db.execute(
        "CREATE TRIGGER fail_insert BEFORE INSERT ON outbox "
        "WHEN NEW.uid=2 BEGIN SELECT RAISE(ABORT,'simulated disk failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        store.enqueue("a", 1, 2, [(1, "first"), (2, "second")])
    assert store.state("a")["cursor"] == 0
    assert store.pending("a") == 0


def test_retry_and_pruning_do_not_lose_pending_jobs(store):
    store.ensure_epoch("a", 1, 0)
    store.enqueue("a", 1, 3, [(1, "first"), (2, "second"), (3, "third")])
    one = store.ready("a", 0)
    store.retry(one["id"], 50)
    assert store.ready("a", 0)["uid"] == 2
    store.delivered(store.ready("a", 0)["id"], 20)
    store.delivered(store.ready("a", 0)["id"], 30)
    store.prune("a", keep=1)
    assert store.pending("a") == 1
    assert store.ready("a", 50)["attempts"] == 1
    assert store.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 2


def test_second_instance_rejected_and_lock_released(tmp_path):
    path = tmp_path / "state.sqlite3"
    with InstanceLock(path), pytest.raises(RuntimeError):
        with InstanceLock(path):
            pytest.fail("second instance acquired the lock")
    with InstanceLock(path):
        pass
