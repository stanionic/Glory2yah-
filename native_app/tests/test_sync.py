import time

import pytest

from fakes import FakeResponse, json_route
from g2y_native.errors import AuthError

LOGIN_HTML = (
    '<html><head><meta name="csrf-token" content="tok-login"></head></html>'
)
SHOWCASE_HTML = (
    '<div class="konf-scroll-item" data-type="video" data-title="Live" '
    'data-url="/media/live.m3u8" data-room="K1"></div>'
    '<div class="konf-scroll-item" data-type="audio" data-title="Audio" '
    'data-url="/media/a.mp3"></div>'
)
TRIPS_HTML = (
    '<a class="mn-trip-card" href="/mennenm/trip/5">'
    '<div class="mn-trip-route">Pòtoprens → Okay</div>'
    '<div class="mn-trip-meta">Jodi a 08:00</div>'
    '<div class="mn-trip-price">1,000 Gk</div>'
    '<span class="mn-chip mn-chip-open"></span>'
    '</a>'
)


def login(client, backend, identifier="alice", password="secret"):
    backend.users.setdefault(identifier, password)
    return client.login(identifier, password)


def seed_public(backend):
    backend.routes[("GET", "/api/feed")] = json_route({
        "success": True,
        "ads": [{"ad_id": "a1", "title": "Ad"}],
        "page": 1,
    })
    backend.routes[("GET", "/mache/api/products")] = json_route({
        "success": True,
        "products": [{"ad_id": "p1", "title": "Prod"}],
        "has_more": False,
    })
    backend.routes[("GET", "/konferans/")] = FakeResponse(200, text=SHOWCASE_HTML)


def seed_private(backend):
    backend.routes[("GET", "/api/gkach/balance")] = json_route({
        "success": True, "balance": 1234,
    })
    backend.routes[("GET", "/gkach/api/summary")] = json_route({
        "success": True, "total_earned": 5000,
    })
    backend.routes[("GET", "/api/notifications")] = json_route({
        "success": True, "notifications": [{"id": 1, "message": "Hello"}],
    })
    backend.routes[("GET", "/wifi/customer/purchases")] = json_route({
        "success": True, "purchases": [{"id": 9}],
    })
    backend.routes[("GET", "/wifi/vendor/dashboard")] = FakeResponse(
        403, json_data={"error": "vendor only"},
    )
    backend.routes[("GET", "/mennenm/my-trips")] = FakeResponse(200, text=TRIPS_HTML)


def seed_all(backend):
    seed_public(backend)
    seed_private(backend)


# ------------------------------------------------------------------ status
def test_status_reports_counts_session_and_version(engine, store, client):
    st = engine.status()
    for key in (
        "online", "syncing", "last_sync", "last_probe", "last_error",
        "needs_login", "pending", "failed", "total_queued", "has_session",
        "user", "data_version", "last_stats",
    ):
        assert key in st
    assert st["online"] is None
    assert st["has_session"] is False
    assert st["pending"] == 0
    assert isinstance(st["data_version"], int)

    store.enqueue("POST", "/cart/add/a1", op_id="op_status_001")
    store.enqueue("POST", "/cart/remove/2", op_id="op_status_002")
    store.mark_failed(2, "fail", 400, "x")
    st = engine.status()
    assert st["pending"] == 1
    assert st["failed"] == 1
    assert st["total_queued"] == 2
    assert st["user"] == {}


def test_notify_logged_in_clears_error_state(engine):
    engine.needs_login = True
    engine.last_error = "boom"
    engine.notify_logged_in()
    st = engine.status()
    assert st["needs_login"] is False
    assert st["last_error"] is None


# ------------------------------------------------------------------ replay
def test_replay_empty_outbox(engine, client):
    stats = engine.replay_outbox()
    assert stats == {
        "processed": 0, "failed": 0, "needs_login": False,
        "remaining": 0, "messages": [],
    }


def test_replay_without_session_requires_login_and_keeps_items(engine, store, backend):
    store.enqueue("POST", "/cart/add/a1", body_kind="none", op_id="op_nosess_001")
    stats = engine.replay_outbox()
    assert stats["needs_login"] is True
    assert stats["processed"] == 0
    assert stats["remaining"] == 1
    assert backend.log == []


def test_replay_success_removes_item_attaches_ledger_id_and_logs(engine, store, client, backend):
    login(client, backend)
    backend.routes[("POST", "/api/notifications/5/read")] = json_route({"success": True})
    store.enqueue(
        "POST", "/api/notifications/5/read",
        headers={"X-Requested-With": "XMLHttpRequest"},
        body_kind="none", description="Make li", op_id="op_notif_read_1",
    )
    stats = engine.replay_outbox()
    assert stats["processed"] == 1
    assert stats["failed"] == 0
    assert stats["remaining"] == 0
    assert stats["needs_login"] is False
    assert store.list_outbox() == []

    post = backend.calls("POST", "/api/notifications/5/read")[0]
    assert post["headers"]["X-G2Y-Offline-Op"] == "op_notif_read_1"
    assert post["headers"]["X-CSRFToken"]
    assert post["headers"]["X-Requested-With"] == "XMLHttpRequest"
    log = store.list_sync_log()
    assert log[0]["op_id"] == "op_notif_read_1"
    assert log[0]["status"] == "ok"
    assert log[0]["server_status"] == 200
    assert log[0]["message"] == ""


def test_replay_duplicate_response_is_marked_replay(engine, store, client, backend):
    login(client, backend)
    backend.routes[("POST", "/api/ads/ad1/like")] = FakeResponse(
        200, json_data={"success": True},
        headers={"X-G2Y-Offline-Replay": "duplicate"},
    )
    store.enqueue("POST", "/api/ads/ad1/like", body={"v": 1}, op_id="op_like_00001")
    stats = engine.replay_outbox()
    assert stats["processed"] == 1
    log = store.list_sync_log()
    assert log[0]["message"] == "replay"


def test_replay_business_refusals_mark_failed_and_continue(engine, store, client, backend):
    login(client, backend)
    backend.routes[("POST", "/cart/add/a1")] = json_route(
        {"success": False, "error": "Epi vid"}, status=200,
    )
    backend.routes[("POST", "/cart/remove/2")] = FakeResponse(
        400, json_data={"error": "Stock fini"},
    )
    backend.routes[("POST", "/cart/add/a3")] = FakeResponse(
        403, json_data={"error": "Aksè refize"},
    )
    backend.routes[("POST", "/cart/add/a4")] = json_route({"success": True})
    for i, path in enumerate(("/cart/add/a1", "/cart/remove/2", "/cart/add/a3", "/cart/add/a4"), 1):
        store.enqueue("POST", path, body_kind="none", op_id=f"op_mix_{i:04d}")

    stats = engine.replay_outbox()
    assert stats["processed"] == 1
    assert stats["failed"] == 3
    assert stats["remaining"] == 0
    assert "Epi vid" in stats["messages"]
    assert "Stock fini" in stats["messages"]
    assert "Aksè refize" in stats["messages"]

    items = {item["path"]: item for item in store.list_outbox()}
    assert set(items) == {"/cart/add/a1", "/cart/remove/2", "/cart/add/a3"}
    assert items["/cart/add/a1"]["status"] == "failed"
    assert items["/cart/add/a1"]["last_error"] == "Epi vid"
    assert items["/cart/add/a1"]["server_status"] == 200
    assert items["/cart/add/a3"]["status"] == "failed"
    assert items["/cart/add/a3"]["server_status"] == 403
    assert store.outbox_counts()["failed"] == 3
    assert store.list_sync_log()[0]["path"] == "/cart/add/a4"

    # Replay again: failed items are not retried automatically.
    stats2 = engine.replay_outbox()
    assert stats2 == {
        "processed": 0, "failed": 0, "needs_login": False,
        "remaining": 0, "messages": [],
    }


@pytest.mark.parametrize("first_status", [408, 425, 429, 500, 502, 503])
def test_replay_transient_status_preserves_order_and_stops(
    engine, store, client, backend, first_status,
):
    login(client, backend)
    state = {"first": 0, "second": 0}

    def first_route(be, ctx):
        state["first"] += 1
        if state["first"] == 1:
            return FakeResponse(first_status, json_data={"error": "busy"})
        return FakeResponse(200, json_data={"success": True})

    def second_route(be, ctx):
        state["second"] += 1
        return FakeResponse(200, json_data={"success": True})

    backend.routes[("POST", "/cart/add/a1")] = first_route
    backend.routes[("POST", "/cart/add/a2")] = second_route
    store.enqueue("POST", "/cart/add/a1", body_kind="none", op_id=f"op_t1_{first_status}")
    store.enqueue("POST", "/cart/add/a2", body_kind="none", op_id=f"op_t2_{first_status}")

    stats = engine.replay_outbox()
    assert stats["processed"] == 0
    assert stats["remaining"] == 2
    assert state["first"] == 1
    assert state["second"] == 0  # order is preserved: second is not sent yet
    first_item = store.list_outbox()[0]
    assert first_item["status"] == "pending"
    assert first_item["last_error"] == f"Sèvè a pa disponib ({first_status})."
    assert first_item["attempts"] == 1
    second_item = store.list_outbox()[1]
    assert second_item["attempts"] == 0

    stats2 = engine.replay_outbox()
    assert stats2["processed"] == 2
    assert stats2["remaining"] == 0
    assert state == {"first": 2, "second": 1}
    post_paths = [
        c["path"] for c in backend.log
        if c["method"] == "POST" and c["path"] != "/auth/login"
    ]
    assert post_paths == ["/cart/add/a1", "/cart/add/a1", "/cart/add/a2"]


@pytest.mark.parametrize("status,location", [
    (401, None),
    (302, "/auth/login?next=/cart/add/a1"),
])
def test_replay_auth_loss_keeps_item_pending_and_clears_session(
    engine, store, client, backend, status, location,
):
    login(client, backend)
    headers = {"Location": location} if location else {}
    backend.routes[("POST", "/cart/add/a1")] = FakeResponse(
        status, json_data={"error": "login"} if not location else None,
        headers=headers,
    )
    store.enqueue("POST", "/cart/add/a1", body_kind="none", op_id="op_auth_loss1")
    stats = engine.replay_outbox()
    assert stats["needs_login"] is True
    assert stats["processed"] == 0
    assert stats["remaining"] == 1
    assert engine.status()["needs_login"] is True
    assert store.load_session() is None
    assert client.has_local_session() is False
    item = store.list_outbox()[0]
    assert item["status"] == "pending"
    assert item["last_error"] == "Sesyon an ekspire - konekte ankò."


def test_replay_network_drop_marks_pending_and_stops(engine, store, client, backend):
    login(client, backend)
    backend.routes[("POST", "/cart/add/a1")] = json_route({"success": True})
    backend.routes[("POST", "/cart/add/a2")] = json_route({"success": True})
    store.enqueue("POST", "/cart/add/a1", body_kind="none", op_id="op_drop_0001")
    store.enqueue("POST", "/cart/add/a2", body_kind="none", op_id="op_drop_0002")
    backend.offline = True
    stats = engine.replay_outbox(csrf_token="csrf-manual")
    assert stats["processed"] == 0
    assert stats["remaining"] == 2
    assert client.online is False
    items = store.list_outbox()
    assert [i["status"] for i in items] == ["pending", "pending"]
    assert items[0]["last_error"] == "Pa gen koneksyon."
    assert items[1]["attempts"] == 0
    # Only the first item was attempted; the second stayed untouched.
    add_attempts = [c["path"] for c in backend.log if c["path"].startswith("/cart/add/")]
    assert add_attempts == ["/cart/add/a1"]


def test_replay_fetch_csrf_offline_returns_without_marking(engine, store, client, backend):
    login(client, backend)
    store.enqueue("POST", "/cart/add/a1", body_kind="none", op_id="op_csrf_off_1")
    backend.offline = True
    stats = engine.replay_outbox()
    assert stats["processed"] == 0
    assert stats["remaining"] == 1
    assert stats["needs_login"] is False
    assert stats["messages"]
    assert client.online is False
    item = store.list_outbox()[0]
    assert item["status"] == "pending"
    assert item["attempts"] == 0


def test_replay_rotates_csrf_once_mid_replay(engine, store, client, backend):
    login(client, backend)
    backend.routes[("POST", "/cart/add/a1")] = json_route({"success": True})
    store.enqueue("POST", "/cart/add/a1", body_kind="none", op_id="op_csrf_mid_1")
    backend.reject_next_csrf = True
    stats = engine.replay_outbox()
    assert stats["processed"] == 1
    assert stats["failed"] == 0
    assert stats["remaining"] == 0
    posts = backend.calls("POST", "/cart/add/a1")
    assert len(posts) == 2
    assert posts[0]["headers"]["X-CSRFToken"] != posts[1]["headers"]["X-CSRFToken"]
    assert posts[0]["headers"]["X-G2Y-Offline-Op"] == "op_csrf_mid_1"
    assert posts[1]["headers"]["X-G2Y-Offline-Op"] == "op_csrf_mid_1"
    assert store.pending_count() == 0


# --------------------------------------------------------------- refreshes
def test_refresh_public_caches_feed_mache_and_showcase(engine, store, client, backend):
    seed_public(backend)
    stats = engine.refresh_public()
    assert stats == {
        "refreshed": 3, "errors": [], "skipped": [],
        "needs_login": False, "offline": False,
    }
    feed = store.get_snapshot("public/feed")
    assert feed["kind"] == "feed"
    assert feed["payload"]["ads"][0]["ad_id"] == "a1"
    mache = store.get_snapshot("public/mache/all/recent")
    assert mache["kind"] == "mache"
    assert mache["payload"]["products"][0]["ad_id"] == "p1"
    showcase = store.get_snapshot("public/konferans/showcase")
    assert showcase["kind"] == "konferans"
    assert showcase["payload"]["count"] == 2
    assert showcase["payload"]["media"][0]["title"] == "Live"
    # Query params are sent as configured (page/per_page/category/sort).
    feed_call = [c for c in backend.log if c["path"] == "/api/feed"][0]
    assert feed_call["params"] == {"page": 1, "per_page": 20}
    mache_call = [c for c in backend.log if c["path"] == "/mache/api/products"][0]
    assert mache_call["params"] == {
        "page": 1, "per_page": 40, "category": "all", "sort": "recent",
    }


def test_refresh_public_reports_errors_and_skips_without_crashing(engine, store, client, backend):
    backend.routes[("GET", "/api/feed")] = FakeResponse(500, json_data={"error": "db down"})
    backend.routes[("GET", "/mache/api/products")] = FakeResponse(404, json_data={"error": "gone"})
    stats = engine.refresh_public()
    assert stats["offline"] is False
    assert stats["refreshed"] == 0
    assert stats["skipped"] == ["mache"]
    assert any(e.startswith("feed:") for e in stats["errors"])
    assert any(e.startswith("konferans:") for e in stats["errors"])
    assert store.get_snapshot("public/feed") is None


def test_refresh_public_offline_never_reports_cached_as_fresh(engine, store, client, backend):
    store.put_snapshot("public/feed", "feed", {"ads": [{"ad_id": "cached"}]})
    client.offline_override = True
    stats = engine.refresh_public()
    assert stats["offline"] is True
    assert stats["refreshed"] == 0
    assert store.get_snapshot("public/feed")["payload"]["ads"][0]["ad_id"] == "cached"


def test_refresh_private_without_session_skips(engine, backend):
    stats = engine.refresh_private()
    assert stats == {
        "refreshed": 0, "errors": [], "skipped": ["no_session"],
        "needs_login": False, "offline": False,
    }
    assert backend.log == []


def test_refresh_private_only_filters_tasks(engine, store, client, backend):
    login(client, backend)
    seed_private(backend)
    stats = engine.refresh_private(only=("wallet_summary",))
    assert stats["refreshed"] == 1
    assert stats["skipped"] == []
    assert store.get_snapshot("private/wallet/summary")["payload"]["total_earned"] == 5000
    assert store.get_snapshot("private/wallet/balance") is None
    assert backend.calls("GET", "/api/gkach/balance") == []


def test_refresh_private_full_with_vendor_403_skips_and_mennen(engine, store, client, backend):
    login(client, backend)
    seed_private(backend)
    store.put_snapshot("private/wifi/vendor", "wifi_vendor", {"dashboard": {}, "packages": []})
    stats = engine.refresh_private()
    assert stats["refreshed"] == 6  # 5 JSON tasks + mennen HTML
    assert stats["skipped"] == ["wifi_vendor"]
    assert stats["errors"] == []
    assert stats["needs_login"] is False
    assert stats["offline"] is False
    assert store.get_snapshot("private/wallet/balance")["payload"]["balance"] == 1234
    assert store.get_snapshot("private/wallet/summary")["payload"]["total_earned"] == 5000
    assert store.get_snapshot("private/notifications")["payload"]["notifications"][0]["id"] == 1
    assert store.get_snapshot("private/cart/count")["payload"] == {"count": 0}
    assert store.get_snapshot("private/wifi/purchases")["payload"]["purchases"][0]["id"] == 9
    assert store.get_snapshot("private/wifi/vendor") is None
    trips = store.get_snapshot("private/mennen/trips")
    assert trips["kind"] == "mennen"
    assert trips["payload"]["count"] == 1
    assert trips["payload"]["trips"][0]["trip_id"] == 5
    assert trips["payload"]["trips"][0]["route"] == "Pòtoprens → Okay"


def test_refresh_private_skips_404_tasks_and_keeps_errors(engine, store, client, backend):
    login(client, backend)
    seed_private(backend)
    backend.routes[("GET", "/wifi/customer/purchases")] = FakeResponse(404, json_data={"error": "no"})
    backend.routes[("GET", "/gkach/api/summary")] = FakeResponse(500, json_data={"error": "boom"})
    stats = engine.refresh_private()
    assert stats["skipped"] == ["wifi_purchases", "wifi_vendor"]
    assert any(e.startswith("wallet_summary:") for e in stats["errors"])
    assert stats["refreshed"] == 4  # balance, notifications, cart, mennen


def test_wifi_vendor_success_caches_combined_snapshot(engine, store, client, backend):
    login(client, backend)
    backend.routes[("GET", "/wifi/vendor/dashboard")] = json_route({
        "success": True, "revenue": 700, "active": 3,
    })
    backend.routes[("GET", "/wifi/vendor/packages")] = json_route({
        "success": True, "packages": [{"id": 1, "name": "Basic"}],
    })
    stats = engine.refresh_private(only=("wifi_vendor",))
    assert stats["refreshed"] == 1
    assert stats["skipped"] == []
    snap = store.get_snapshot("private/wifi/vendor")
    assert snap["kind"] == "wifi_vendor"
    assert snap["payload"]["dashboard"]["revenue"] == 700
    assert snap["payload"]["packages"] == [{"id": 1, "name": "Basic"}]


def test_wifi_vendor_403_deletes_all_stale_vendor_snapshots(engine, store, client, backend):
    login(client, backend)
    backend.routes[("GET", "/wifi/vendor/dashboard")] = json_route({"success": True, "revenue": 1})
    backend.routes[("GET", "/wifi/vendor/packages")] = FakeResponse(
        403, json_data={"error": "vendor only"},
    )
    for key in (
        "private/wifi/vendor", "private/wifi/vendor/dashboard",
        "private/wifi/vendor/packages",
    ):
        store.put_snapshot(key, "wifi_vendor", {"stale": True})
    stats = engine.refresh_private(only=("wifi_vendor",))
    assert stats["refreshed"] == 0
    assert stats["skipped"] == ["wifi_vendor"]
    for key in (
        "private/wifi/vendor", "private/wifi/vendor/dashboard",
        "private/wifi/vendor/packages",
    ):
        assert store.get_snapshot(key) is None


def test_mennen_auth_loss_marks_needs_login(engine, store, client, backend):
    login(client, backend)
    backend.routes[("GET", "/mennenm/my-trips")] = FakeResponse(
        200, text=LOGIN_HTML, final_url="http://testserver/auth/login",
    )
    stats = engine.refresh_private(only=("mennen",))
    assert stats["needs_login"] is True
    assert stats["refreshed"] == 0
    assert store.load_session() is None
    assert store.get_snapshot("private/mennen/trips") is None


def test_mennen_403_is_skipped(engine, store, client, backend):
    login(client, backend)
    backend.routes[("GET", "/mennenm/my-trips")] = FakeResponse(403, text="forbidden")
    stats = engine.refresh_private(only=("mennen",))
    assert stats["skipped"] == ["mennen"]
    assert stats["refreshed"] == 0
    assert stats["errors"] == []


def test_private_refresh_auth_loss_stops_remaining_tasks(engine, store, client, backend):
    login(client, backend)
    seed_private(backend)
    backend.routes[("GET", "/api/notifications")] = FakeResponse(
        302, headers={"Location": "/auth/login"},
    )
    stats = engine.refresh_private()
    assert stats["needs_login"] is True
    assert stats["refreshed"] == 2  # balance + summary only
    assert store.load_session() is None
    assert backend.calls("GET", "/wifi/customer/purchases") == []
    assert store.get_snapshot("private/cart/count") is None


def test_private_refresh_offline_falls_back_to_cache_but_marks_offline(engine, store, client, backend):
    login(client, backend)
    store.put_snapshot("private/notifications", "notifications", {"notifications": [{"id": 7}]})
    backend.offline = True
    stats = engine.refresh_private()
    assert stats["offline"] is True
    assert stats["refreshed"] == 0
    assert store.get_snapshot("private/notifications")["payload"]["notifications"][0]["id"] == 7


# ---------------------------------------------------------------- sync_now
def test_sync_now_offline_sets_error_and_fetches_nothing(engine, store, client, backend):
    backend.offline = True
    res = engine.sync_now(probe=True)
    assert res["online"] is False
    assert res["processed"] == 0
    assert res["refreshed_public"] == 0
    assert res["refreshed_private"] == 0
    assert res["needs_login"] is False
    st = engine.status()
    assert st["online"] is False
    assert st["syncing"] is False
    assert st["last_error"] == "Pa gen koneksyon."
    assert st["last_sync"] is None
    assert backend.calls("GET", "/api/feed") == []


def test_sync_now_busy_returns_busy(engine, backend):
    engine._sync_lock.acquire()
    try:
        res = engine.sync_now()
        assert res["busy"] is True
        assert res["syncing"] is False
        assert backend.log == []
    finally:
        engine._sync_lock.release()


def test_sync_now_full_flow_online_with_session(engine, store, client, backend):
    login(client, backend)
    seed_all(backend)
    for key in (
        "private/wifi/vendor", "private/wifi/vendor/dashboard",
        "private/wifi/vendor/packages",
    ):
        store.put_snapshot(key, "wifi_vendor", {"stale": True})

    res = engine.sync_now(probe=True)
    assert res["online"] is True
    assert res["busy"] is False
    assert res["processed"] == 0
    assert res["failed"] == 0
    assert res["refreshed_public"] == 3
    assert res["refreshed_private"] == 6
    assert res["needs_login"] is False
    assert res["errors"] == []
    st = engine.status()
    assert st["online"] is True
    assert st["syncing"] is False
    assert st["last_sync"] is not None
    assert st["last_error"] is None
    assert st["last_stats"]["refreshed_public"] == 3
    for key in (
        "public/feed", "public/mache/all/recent", "public/konferans/showcase",
        "private/wallet/balance", "private/wallet/summary", "private/notifications",
        "private/cart/count", "private/wifi/purchases", "private/mennen/trips",
    ):
        assert store.get_snapshot(key) is not None, key
    assert store.get_snapshot("private/wifi/vendor") is None


def test_sync_now_without_session_only_refreshes_public(engine, store, client, backend):
    seed_all(backend)
    res = engine.sync_now(probe=True)
    assert res["online"] is True
    assert res["refreshed_public"] == 3
    assert res["refreshed_private"] == 0
    assert res["needs_login"] is False
    assert store.get_snapshot("public/feed") is not None
    assert store.get_snapshot("private/wallet/balance") is None
    assert backend.calls("GET", "/api/gkach/balance") == []


def test_sync_now_replays_outbox_then_refreshes_private(engine, store, client, backend):
    login(client, backend)
    seed_all(backend)
    client.offline_override = True
    queued = client.mutate(
        "POST", "/cart/add/ad_1", body={"quantity": 2}, body_kind="form",
        description="Ajoute nan panier",
    )
    assert queued["queued"] is True
    client.offline_override = False

    res = engine.sync_now(probe=True)
    assert res["online"] is True
    assert res["processed"] == 1
    assert res["failed"] == 0
    assert res["needs_login"] is False
    assert res["refreshed_private"] == 6
    assert store.pending_count() == 0
    assert backend.cart_add_calls == 1
    # The private refresh after replay picked up the new cart count.
    assert store.get_snapshot("private/cart/count")["payload"] == {"count": 1}
    log = store.list_sync_log()
    assert log[0]["path"] == "/cart/add/ad_1"
    assert log[0]["server_status"] == 200


def test_sync_now_needs_login_from_private_refresh(engine, store, client, backend):
    login(client, backend)
    seed_all(backend)
    backend.routes[("GET", "/api/notifications")] = FakeResponse(
        401, json_data={"error": "login required"},
    )
    res = engine.sync_now(probe=True)
    assert res["online"] is True
    assert res["needs_login"] is True
    assert res["refreshed_public"] == 3
    assert res["refreshed_private"] == 2
    assert engine.status()["needs_login"] is True
    assert store.load_session() is None


def test_sync_now_sets_online_false_if_public_refresh_goes_offline(engine, store, client, backend):
    seed_public(backend)
    backend.healthy = True
    # Probe succeeds, then the feed call drops the network.
    original = backend.handle

    def handle(method, path, **kwargs):
        if path == "/api/feed":
            backend.offline = True
        return original(method, path, **kwargs)

    backend.handle = handle
    res = engine.sync_now(probe=True)
    assert res["online"] is False
    assert res["refreshed_public"] == 0
    assert engine.status()["online"] is False
    assert store.get_snapshot("public/feed") is None


def test_sync_now_probe_false_uses_cached_online_flag(engine, store, client, backend):
    seed_all(backend)
    res = engine.sync_now(probe=False)
    assert res["online"] is False
    assert backend.calls("GET", "/health") == []
    engine.online = True
    res2 = engine.sync_now(probe=False)
    assert res2["online"] is True
    assert res2["refreshed_public"] == 3
    assert backend.calls("GET", "/health") == []


# -------------------------------------------------------------------- tick
def test_tick_first_online_syncs_once_then_throttles(engine, store, client, backend):
    seed_public(backend)
    st = engine.tick()
    assert st["online"] is True
    assert st["last_sync"] is not None
    assert engine.last_sync_stats["refreshed_public"] == 3
    feed_calls = len(backend.calls("GET", "/api/feed"))
    assert feed_calls == 1

    sentinel = engine.last_sync
    engine.last_sync = sentinel  # fresh timestamp: not due yet
    st2 = engine.tick()
    assert st2["online"] is True
    assert engine.last_sync == sentinel
    assert len(backend.calls("GET", "/api/feed")) == 1


def test_tick_syncs_when_interval_elapsed(engine, store, client, backend):
    seed_public(backend)
    engine.tick()
    assert len(backend.calls("GET", "/api/feed")) == 1
    engine.last_sync = time.time() - 1000
    engine.tick()
    assert len(backend.calls("GET", "/api/feed")) == 2
    assert engine.last_sync > time.time() - 100


def test_tick_retries_pending_outbox_after_gap(engine, store, client, backend):
    login(client, backend)
    seed_all(backend)
    engine.tick()
    assert engine.last_sync_stats["refreshed_public"] == 3
    backend.routes[("POST", "/api/notifications/1/read")] = json_route({"success": True})
    store.enqueue("POST", "/api/notifications/1/read", body_kind="none",
                  op_id="op_tick_retry_1")
    # Not due by interval, but a pending item is retried after the retry gap.
    engine.last_sync = time.time()
    engine._last_replay_attempt = time.time() - 1000
    st = engine.tick()
    assert st["pending"] == 0
    assert engine.last_sync_stats["processed"] == 1

    # Immediately after an attempt, pending items wait for the retry gap.
    store.enqueue("POST", "/api/notifications/2/read", body_kind="none",
                  op_id="op_tick_retry_2")
    backend.routes[("POST", "/api/notifications/2/read")] = FakeResponse(
        503, json_data={"error": "busy"},
    )
    engine._last_replay_attempt = time.time()
    engine.last_sync = time.time()
    engine.tick()
    # Not retried yet because the last replay attempt was just made.
    assert engine.last_sync_stats["processed"] == 1


def test_tick_offline_probes_only(engine, store, client, backend):
    backend.offline = True
    st = engine.tick()
    assert st["online"] is False
    assert engine.last_sync is None
    assert len(backend.calls("GET", "/health")) == 1
    assert backend.calls("GET", "/api/feed") == []
    assert backend.calls("GET", "/auth/login") == []


def test_tick_reconnect_triggers_sync_after_outage(engine, store, client, backend):
    seed_public(backend)
    backend.offline = True
    engine.tick()
    assert engine.last_sync is None
    backend.offline = False
    st = engine.tick()
    assert st["online"] is True
    assert engine.last_sync is not None
    assert engine.last_sync_stats["refreshed_public"] == 3
