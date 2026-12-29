import sqlite3

import pytest

from g2y_native.store import LocalStore


def test_snapshot_roundtrip_and_version_bump(store):
    v0 = store.data_version()
    ts = store.put_snapshot("public/feed", "feed", {"ads": [{"ad_id": "a1", "title": "É"}]})
    assert ts > 0
    snap = store.get_snapshot("public/feed")
    assert snap["kind"] == "feed"
    assert snap["payload"]["ads"][0]["title"] == "É"
    assert snap["bytes"] > 0
    assert store.data_version() == v0 + 1

    store.put_snapshot("public/feed", "feed", {"ads": []})
    snap = store.get_snapshot("public/feed")
    assert snap["payload"] == {"ads": []}
    assert store.data_version() == v0 + 2

    keys = {row["key"] for row in store.list_snapshots()}
    assert keys == {"public/feed"}
    assert store.delete_snapshot("public/feed") is True
    assert store.get_snapshot("public/feed") is None
    assert store.delete_snapshot("public/feed") is False


def test_snapshot_pruning_keeps_newest(store):
    for i in range(6):
        store.put_snapshot(f"public/k{i}", "feed", {"i": i}, fetched_at=1000 + i)
    removed = store.prune_snapshots(keep=3)
    assert removed == 3
    keys = {row["key"] for row in store.list_snapshots()}
    assert keys == {"public/k3", "public/k4", "public/k5"}


def test_outbox_enqueue_validation(store):
    with pytest.raises(ValueError):
        store.enqueue("GET", "/cart/add/a1")
    with pytest.raises(ValueError):
        store.enqueue("POST", "cart/add/a1")
    with pytest.raises(ValueError):
        store.enqueue("POST", "/cart/add/a1", body_kind="xml")
    with pytest.raises(ValueError):
        store.enqueue("POST", "/cart/add/a1", op_id="bad id")
    with pytest.raises(sqlite3.IntegrityError):
        store.enqueue("POST", "/cart/add/a1", op_id="op_duplicate_1")
        store.enqueue("POST", "/cart/add/a2", op_id="op_duplicate_1")


def test_outbox_lifecycle_and_counts(store):
    v0 = store.data_version()
    item = store.enqueue(
        "POST", "/cart/add/a1",
        body={"quantity": 2}, body_kind="form",
        headers={"X-Requested-With": "XMLHttpRequest"},
        description="Ajoute nan panier", op_id="op_abcdefgh",
    )
    assert item["status"] == "pending"
    assert item["op_id"] == "op_abcdefgh"
    assert item["body"] == {"quantity": 2}
    assert item["headers"]["X-Requested-With"] == "XMLHttpRequest"
    assert store.pending_count() == 1
    counts = store.outbox_counts()
    assert counts == {"pending": 1, "failed": 0, "sending": 0, "total": 1}
    assert store.data_version() > v0

    assert store.mark_sending(item["id"]) is True
    assert store.mark_sending(item["id"]) is False  # no longer pending
    sending = store.get_outbox_item(item["id"])
    assert sending["status"] == "sending"
    assert sending["attempts"] == 1

    assert store.mark_pending(item["id"], "Pa gen koneksyon.") is True
    pending = store.get_outbox_item(item["id"])
    assert pending["status"] == "pending"
    assert pending["last_error"] == "Pa gen koneksyon."

    assert store.mark_failed(item["id"], "Stock fini", 400, "<html>err</html>") is True
    failed = store.get_outbox_item(item["id"])
    assert failed["status"] == "failed"
    assert failed["server_status"] == 400
    assert failed["last_error"] == "Stock fini"
    assert store.outbox_counts()["failed"] == 1

    assert store.retry_failed(item["id"]) is True
    assert store.get_outbox_item(item["id"])["status"] == "pending"
    assert store.get_outbox_item(item["id"])["server_status"] is None

    store.mark_failed(item["id"], "again", 400, "x")
    assert store.retry_all_failed() == 1
    assert store.outbox_counts()["pending"] == 1

    assert store.complete_item(item["id"], 200, '{"success": true}', message="replay") is True
    assert store.get_outbox_item(item["id"]) is None
    assert store.complete_item(item["id"]) is False
    log = store.list_sync_log()
    assert log[0]["op_id"] == "op_abcdefgh"
    assert log[0]["path"] == "/cart/add/a1"
    assert log[0]["status"] == "ok"
    assert log[0]["message"] == "replay"

    second = store.enqueue("POST", "/cart/remove/2", body_kind="none", op_id="op_abcdefgi2")
    assert store.discard_item(second["id"]) is True
    assert store.discard_item(second["id"]) is False
    assert store.outbox_counts()["total"] == 0


def test_outbox_sending_row_is_recovered_after_restart(config, store):
    item = store.enqueue("POST", "/cart/add/a1", op_id="op_restart_01")
    store.mark_sending(item["id"])
    assert store.get_outbox_item(item["id"])["status"] == "sending"
    store.close()

    reopened = LocalStore(config.db_path)
    try:
        recovered = reopened.get_outbox_item(item["id"])
        assert recovered["status"] == "pending"
        assert reopened.pending_count() == 1
    finally:
        reopened.close()


def test_session_and_logout_clears_private_state_only(store):
    store.put_snapshot("public/feed", "feed", {"ads": []})
    store.put_snapshot("private/wallet/balance", "wallet", {"balance": 9})
    store.save_session([{"name": "session", "value": "abc", "domain": "testserver"}],
                       user={"identifier": "alice"})
    store.set_meta("last_user_identifier", "alice")
    store.enqueue("POST", "/cart/add/a1", op_id="op_logout_01")

    record = store.load_session()
    assert record["user"]["identifier"] == "alice"
    assert record["cookies"][0]["name"] == "session"

    removed = store.logout_clear()
    assert removed == 1
    assert store.load_session() is None
    assert store.get_meta("last_user_identifier") is None
    assert store.get_snapshot("private/wallet/balance") is None
    assert store.get_snapshot("public/feed") is not None
    assert store.outbox_counts()["total"] == 0


def test_clear_private_state_and_clear_session(store):
    store.put_snapshot("public/feed", "feed", {"ads": []})
    store.put_snapshot("private/notifications", "notifications", {"items": []})
    store.save_session([{"name": "session", "value": "abc"}], user={"identifier": "alice"})
    store.enqueue("POST", "/cart/add/a1", op_id="op_private_01")

    # Session loss keeps the outbox for the same user's next login.
    store.clear_session()
    assert store.load_session() is None
    assert store.outbox_counts()["pending"] == 1

    removed = store.clear_private_state(purge_outbox=True)
    assert removed == 1
    assert store.get_snapshot("private/notifications") is None
    assert store.get_snapshot("public/feed") is not None
    assert store.outbox_counts()["total"] == 0


def test_add_sync_note_is_bounded(store):
    for i in range(80):
        store.add_sync_note("info", f"note {i}", 200)
    rows = store.list_sync_log(limit=100)
    assert len(rows) == 60
    assert rows[0]["message"] == "note 79"


def test_meta_roundtrip(store):
    assert store.get_meta("missing", "fallback") == "fallback"
    store.set_meta("konferans_recent", ["ABC", "XYZ"])
    assert store.get_meta("konferans_recent") == ["ABC", "XYZ"]
    store.delete_meta("konferans_recent")
    assert store.get_meta("konferans_recent") is None
