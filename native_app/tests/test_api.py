import pytest

from fakes import FakeResponse, FakeSession, json_route
from g2y_native.api import G2YClient
from g2y_native.config import (
    DEFAULT_SERVER_URL,
    NativeConfig,
    load_config,
    normalize_server_url,
)
from g2y_native.errors import (
    ApiError,
    AuthError,
    AuthRequired,
    LiveConnectionRequired,
    NativeError,
    OfflineError,
)

LOGIN_HTML = "<html><head><meta name=\"csrf-token\" content=\"tok-x\"></head></html>"


def do_login(client, identifier="alice", password="secret"):
    return client.login(identifier, password)


# ------------------------------------------------------------------ config
def test_normalize_server_url():
    assert normalize_server_url("") == DEFAULT_SERVER_URL
    assert normalize_server_url("  ") == DEFAULT_SERVER_URL
    assert normalize_server_url("https://example.test/") == "https://example.test"
    with pytest.raises(ValueError):
        normalize_server_url("ftp://example.test")
    with pytest.raises(ValueError):
        normalize_server_url("not a url")


def test_load_config_env_overrides_and_clamps(tmp_path):
    env = {
        "G2Y_NATIVE_SERVER_URL": "http://127.0.0.1:5000/",
        "G2Y_NATIVE_DATA_DIR": str(tmp_path / "data"),
        "G2Y_NATIVE_TIMEOUT": "2.5",
        "G2Y_NATIVE_PROBE_TIMEOUT": "0.01",
        "G2Y_NATIVE_PROBE_INTERVAL": "1.5",
        "G2Y_NATIVE_SYNC_INTERVAL": "3.5",
        "G2Y_NATIVE_PAGE_SIZE": "500",
    }
    cfg = load_config(environ=env)
    assert cfg.server_url == "http://127.0.0.1:5000"
    assert cfg.data_dir == tmp_path / "data"
    assert cfg.data_dir.exists()
    assert cfg.db_path.name == "native_offline.sqlite3"
    assert cfg.timeout == 2.5
    assert cfg.probe_timeout == 0.1  # clamped to minimum
    assert cfg.probe_interval == 1.5
    assert cfg.sync_interval == 3.5
    assert cfg.page_size == 50  # clamped to max

    # G2Y_SERVER_URL is accepted as a fallback alias.
    cfg2 = load_config(environ={"G2Y_SERVER_URL": "https://alias.test"}, data_dir=tmp_path / "d2")
    assert cfg2.server_url == "https://alias.test"
    assert cfg2.page_size == 20

    # Invalid numeric env values fall back to defaults instead of crashing.
    cfg3 = load_config(environ={"G2Y_NATIVE_TIMEOUT": "abc", "G2Y_NATIVE_PAGE_SIZE": "x"},
                       data_dir=tmp_path / "d3")
    assert cfg3.timeout == 12.0
    assert cfg3.page_size == 20


# ---------------------------------------------------------------- login/auth
def test_login_success_persists_cookies_never_password(client, store, backend, session):
    user = do_login(client)
    assert user == {"identifier": "alice", "label": "alice"}
    assert client.has_local_session() is True
    assert client.local_user()["identifier"] == "alice"
    record = store.load_session()
    assert record["user"]["identifier"] == "alice"
    assert any(c["name"] == "session" for c in record["cookies"])
    # The password is never persisted anywhere in the device store.
    raw = str(record)
    assert "secret" not in raw
    for entry in backend.log:
        assert "secret" not in str(entry["headers"])

    posts = backend.calls("POST", "/auth/login")
    assert len(posts) == 1
    assert posts[0]["data"]["identifier"] == "alice"
    assert posts[0]["data"]["csrf_token"]
    assert "X-G2Y-Offline-Op" not in posts[0]["headers"]
    assert store.outbox_counts()["total"] == 0
    assert any(c["path"] == "/cart/api/count" for c in backend.log)


def test_cookies_are_loaded_from_store_by_new_client(config, store, backend):
    first = G2YClient(config, store, session=FakeSession(backend))
    do_login(first)
    first.close()

    second_session = FakeSession(backend)
    second = G2YClient(config, store, session=second_session)
    assert second.has_local_session() is True
    assert second._verify_session() is True
    assert second.local_user()["identifier"] == "alice"


def test_expired_cookie_is_not_loaded(config, store, backend):
    store.save_session([
        {"name": "session", "value": "sess-alice", "domain": "testserver",
         "path": "/", "expires": 1},
    ], user={"identifier": "alice"})
    client = G2YClient(config, store, session=FakeSession(backend))
    assert len(list(client.http.cookies)) == 0
    assert client.has_local_session() is False


def test_login_bad_credentials_does_not_persist(client, store, backend):
    with pytest.raises(AuthError):
        do_login(client, "alice", "wrong")
    assert store.load_session() is None
    assert client.has_local_session() is False
    assert store.outbox_counts()["total"] == 0
    posts = backend.calls("POST", "/auth/login")
    assert len(posts) == 1


def test_login_requires_non_empty_fields(client, backend):
    with pytest.raises(AuthError):
        do_login(client, "", "")
    with pytest.raises(AuthError):
        do_login(client, "alice", "")
    assert backend.log == []


def test_login_offline_never_queues_and_never_stores_password(client, store, backend, config):
    backend.offline = True
    with pytest.raises(OfflineError):
        do_login(client)
    assert store.outbox_counts()["total"] == 0
    assert store.load_session() is None
    backend.offline = False
    client.offline_override = True
    with pytest.raises(OfflineError):
        do_login(client)
    assert store.outbox_counts()["total"] == 0


def test_login_retries_once_on_csrf_rotation(client, backend, session):
    # Force the first POST /auth/login to fail with a CSRF error.
    original_handle = backend.handle
    seen = {"posts": 0}

    def handle(method, path, **kwargs):
        if method == "POST" and path == "/auth/login":
            seen["posts"] += 1
            if seen["posts"] == 1:
                backend.reject_next_csrf = True
        return original_handle(method, path, **kwargs)

    backend.handle = handle
    user = do_login(client)
    assert user["identifier"] == "alice"
    assert len(backend.calls("POST", "/auth/login")) == 2
    assert len([c for c in backend.log if c["path"] == "/auth/login" and c["method"] == "GET"]) == 2


def test_login_verification_failure_rejects_session(client, store, backend):
    original = backend.handle

    def handle(method, path, **kwargs):
        if path == "/cart/api/count":
            return FakeResponse(302, headers={"Location": "/auth/login"})
        return original(method, path, **kwargs)

    backend.handle = handle
    with pytest.raises(AuthError):
        do_login(client)
    assert store.load_session() is None


def test_fetch_csrf_from_meta_input_and_cache(client, backend, session):
    token = client.fetch_csrf()
    assert token == "csrf-1"
    # Cached token avoids another GET.
    assert client.fetch_csrf() == "csrf-1"
    assert len(backend.calls("GET", "/auth/login")) == 1
    assert client.fetch_csrf(force=True) == "csrf-2"

    backend.csrf_in_hidden_input = True
    forced = client.fetch_csrf(force=True)
    assert forced == "csrf-3"
    assert len(backend.calls("GET", "/auth/login")) == 3


def test_fetch_csrf_missing_token_raises_api_error(client, backend):
    backend.routes[("GET", "/auth/login")] = FakeResponse(200, text="<html></html>")
    backend.routes[("GET", "/")] = FakeResponse(200, text="<html></html>")
    with pytest.raises(ApiError):
        client.fetch_csrf()


def test_logout_clears_local_state_even_offline(client, store, backend):
    do_login(client)
    store.put_snapshot("public/feed", "feed", {"ads": []})
    store.put_snapshot("private/wallet/balance", "wallet", {"balance": 5})
    store.enqueue("POST", "/cart/add/a1", op_id="op_logout_ui")
    client.offline_override = True
    client.logout()
    assert store.load_session() is None
    assert store.get_snapshot("public/feed") is not None
    assert store.get_snapshot("private/wallet/balance") is None
    assert store.outbox_counts()["total"] == 0
    assert len(list(client.http.cookies)) == 0
    # Offline logout never called the server.
    assert backend.calls("GET", "/auth/logout") == []


def test_online_logout_revokes_server_session(client, store, backend):
    do_login(client)
    client.logout()
    assert len(backend.calls("GET", "/auth/logout")) == 1
    assert store.load_session() is None
    assert not list(client.http.cookies)


# ------------------------------------------------------------------ probe
def test_probe_health_online_offline_and_unhealthy(client, backend):
    assert client.probe() is True
    assert client.online is True
    backend.healthy = False
    assert client.probe() is False
    assert client.online is False
    backend.healthy = True
    backend.offline = True
    assert client.probe() is False
    backend.offline = False
    client.offline_override = True
    assert client.probe() is False


# ---------------------------------------------------------------- GET cache
def test_get_json_caches_and_serves_stale_offline(client, store, backend, session):
    backend.routes[("GET", "/api/feed")] = json_route({"success": True, "ads": [{"ad_id": "a1"}]})
    res = client.get_json("/api/feed", params={"page": 1}, cache_key="public/feed", kind="feed")
    assert res["from_cache"] is False
    assert res["data"]["ads"][0]["ad_id"] == "a1"
    snap = store.get_snapshot("public/feed")
    assert snap["kind"] == "feed"
    assert snap["payload"]["ads"][0]["ad_id"] == "a1"

    client.offline_override = True
    offline = client.get_json("/api/feed", params={"page": 1}, cache_key="public/feed", kind="feed")
    assert offline["from_cache"] is True
    assert offline["data"] == snap["payload"]
    assert offline["fetched_at"] == snap["fetched_at"]


def test_get_json_offline_without_cache_raises(client):
    client.offline_override = True
    with pytest.raises(OfflineError):
        client.get_json("/api/feed", cache_key="public/feed", kind="feed")


def test_get_json_generates_query_specific_cache_key(client, store, backend):
    backend.routes[("GET", "/mache/api/products")] = json_route({"success": True, "products": []})
    res = client.get_json("/mache/api/products", params={"category": "home", "sort": "recent"}, kind="mache")
    assert res["cache_key"] == "get:/mache/api/products?category=home&sort=recent"
    assert store.get_snapshot(res["cache_key"]) is not None


def test_get_json_never_caches_sensitive_paths(client, store, backend):
    backend.routes[("GET", "/auth/me")] = json_route({"identifier": "alice"})
    res = client.get_json("/auth/me")
    assert res["data"] == {"identifier": "alice"}
    assert store.list_snapshots() == []
    client.offline_override = True
    with pytest.raises(OfflineError):
        client.get_json("/auth/me")


def test_get_json_5xx_falls_back_to_cache_when_present(client, store, backend):
    store.put_snapshot("public/feed", "feed", {"ads": [{"ad_id": "cached"}]})
    backend.routes[("GET", "/api/feed")] = FakeResponse(503, text="down")
    res = client.get_json("/api/feed", cache_key="public/feed", kind="feed")
    assert res["from_cache"] is True
    assert res["data"]["ads"][0]["ad_id"] == "cached"

    backend.routes[("GET", "/api/feed")] = FakeResponse(503, text="down")
    with pytest.raises(ApiError) as excinfo:
        client.get_json("/api/feed", cache_key="other/key", kind="feed")
    assert excinfo.value.status == 503


def test_get_json_4xx_raises_api_error_with_payload(client, backend):
    backend.routes[("GET", "/api/feed")] = FakeResponse(400, json_data={"error": "Move param"})
    with pytest.raises(ApiError) as excinfo:
        client.get_json("/api/feed")
    assert excinfo.value.status == 400
    assert str(excinfo.value) == "Move param"
    assert excinfo.value.payload == {"error": "Move param"}


def test_get_json_success_false_is_an_error(client, backend):
    backend.routes[("GET", "/api/feed")] = FakeResponse(200, json_data={"success": False, "error": "Refize"})
    with pytest.raises(ApiError) as excinfo:
        client.get_json("/api/feed")
    assert str(excinfo.value) == "Refize"


def test_get_json_non_json_raises(client, backend):
    backend.routes[("GET", "/api/feed")] = FakeResponse(200, text="<html>not json</html>")
    with pytest.raises(ApiError):
        client.get_json("/api/feed")


def test_get_json_login_redirect_clears_session_but_keeps_outbox(client, store, backend):
    do_login(client)
    store.put_snapshot("public/feed", "feed", {"ads": []})
    store.put_snapshot("private/wallet/balance", "wallet", {"balance": 5})
    store.enqueue("POST", "/cart/add/a1", op_id="op_keep_me_01")
    backend.routes[("GET", "/api/notifications")] = FakeResponse(
        302, headers={"Location": "/auth/login?next=/api/notifications"},
    )
    with pytest.raises(AuthRequired):
        client.get_json("/api/notifications", cache_key="private/notifications", kind="notifications")
    assert store.load_session() is None
    assert client.has_local_session() is False
    # Outbox survives a session loss so the same user can replay after login.
    assert store.outbox_counts()["pending"] == 1
    assert store.get_snapshot("private/wallet/balance") is not None


def test_get_json_network_failure_falls_back_to_cache(client, store, backend):
    store.put_snapshot("public/feed", "feed", {"ads": [{"ad_id": "cached"}]})
    backend.offline = True
    res = client.get_json("/api/feed", cache_key="public/feed", kind="feed")
    assert res["from_cache"] is True
    assert client.online is False


def test_get_html_and_login_redirect(client, store, backend):
    backend.routes[("GET", "/konferans/")] = FakeResponse(200, text="<html>ok</html>")
    assert client.get_html("/konferans/") == "<html>ok</html>"

    do_login(client)
    # requests follows the redirect, so get_html sees a 200 login page whose
    # final URL is /auth/login.
    backend.routes[("GET", "/mennenm/my-trips")] = FakeResponse(
        200, text=LOGIN_HTML, final_url="http://testserver/auth/login?next=/mennenm/my-trips",
    )
    with pytest.raises(AuthRequired):
        client.get_html("/mennenm/my-trips")
    assert store.load_session() is None


def test_get_html_http_error_raises_api_error(client, backend):
    do_login(client)
    backend.routes[("GET", "/mennenm/my-trips")] = FakeResponse(500, text="<html>boom</html>")
    with pytest.raises(ApiError) as excinfo:
        client.get_html("/mennenm/my-trips")
    assert excinfo.value.status == 500


# ---------------------------------------------------------------- mutations
def test_offline_queueable_mutation_is_stored_with_op_id(client, store, backend, session):
    client.offline_override = True
    res = client.mutate(
        "POST", "/cart/add/ad_1",
        body={"quantity": 2}, body_kind="form", description="Ajoute: Test",
    )
    assert res["queued"] is True
    assert res["offline"] is True
    assert res["pending"] == 1
    item = store.list_outbox()[0]
    assert item["method"] == "POST"
    assert item["path"] == "/cart/add/ad_1"
    assert item["body"] == {"quantity": 2}
    assert item["body_kind"] == "form"
    assert item["description"] == "Ajoute: Test"
    assert item["headers"]["X-Requested-With"] == "XMLHttpRequest"
    assert item["op_id"] == res["op_id"]
    # No HTTP request was attempted while offline.
    assert session.backend.log == []


def test_offline_live_only_mutations_raise_and_never_queue(client, store, backend):
    client.offline_override = True
    live_only = [
        ("POST", "/wallet/withdraw", {"amount": 100}),
        ("POST", "/gkach/transfer", {"to": "bob", "amount": 1}),
        ("POST", "/checkout/pay/1", {}),
        ("POST", "/api/ads/ad1/buy", {}),
        ("POST", "/api/wifi/renew/3", {}),
        ("POST", "/auth/login", {"identifier": "a", "password": "b"}),
        ("POST", "/auth/otp/send", {}),
        ("POST", "/admin/users/1/ban", {}),
        ("POST", "/api/feed", {}),
        ("DELETE", "/api/notifications/1", None),
        ("POST", "/api/notifications/5/mark-read", None),
    ]
    for method, path, body in live_only:
        with pytest.raises(LiveConnectionRequired):
            client.mutate(method, path, body=body, body_kind="json")
    assert store.outbox_counts()["total"] == 0
    assert backend.log == []


def test_live_only_mutation_rejects_when_online_flag_false(client, store):
    client.online = False
    with pytest.raises(LiveConnectionRequired):
        client.mutate("POST", "/wallet/withdraw", body={"amount": 1})
    assert store.pending_count() == 0


def test_live_only_network_failure_raises_live_required_and_no_queue(client, store, backend):
    backend.offline = True
    with pytest.raises(LiveConnectionRequired):
        client.mutate("POST", "/wallet/withdraw", body={"amount": 10})
    assert store.outbox_counts()["total"] == 0


def test_live_only_mutation_succeeds_online_without_op_header(client, backend):
    do_login(client)
    backend.routes[("POST", "/wallet/withdraw")] = json_route({"success": True, "balance": 50})
    res = client.mutate("POST", "/wallet/withdraw", body={"amount": 10})
    assert res["queued"] is False
    assert res["status"] == 200
    assert res["data"]["balance"] == 50
    posts = backend.calls("POST", "/wallet/withdraw")
    assert len(posts) == 1
    assert "X-G2Y-Offline-Op" not in posts[0]["headers"]
    assert "X-Requested-With" not in posts[0]["headers"]
    assert posts[0]["headers"]["X-CSRFToken"]


def test_live_only_business_error_raises_api_error(client, backend):
    do_login(client)
    backend.routes[("POST", "/wallet/withdraw")] = FakeResponse(
        400, json_data={"success": False, "error": "Balans ensifizan"},
    )
    with pytest.raises(ApiError) as excinfo:
        client.mutate("POST", "/wallet/withdraw", body={"amount": 99999})
    assert str(excinfo.value) == "Balans ensifizan"
    assert excinfo.value.status == 400


def test_queueable_mutation_online_is_not_queued(client, store, backend):
    do_login(client)
    res = client.mutate("POST", "/cart/add/ad_1", body={"quantity": 1}, body_kind="form")
    assert res["queued"] is False
    assert res["status"] == 200
    assert res["data"]["success"] is True
    assert res["op_id"]
    assert store.outbox_counts()["total"] == 0
    post = backend.calls("POST", "/cart/add/ad_1")[0]
    assert post["headers"]["X-G2Y-Offline-Op"] == res["op_id"]
    assert post["headers"]["X-Requested-With"] == "XMLHttpRequest"
    assert res["op_id"] in backend.ledger


def test_queueable_mutation_ambiguous_failure_queues_same_op_id_and_replays_once(
    client, store, engine, backend,
):
    do_login(client)
    backend.drop_next_cart_response = True
    res = client.mutate(
        "POST", "/cart/add/ad_1", body={"quantity": 1}, body_kind="form",
        description="Ajoute nan panier",
    )
    assert res["queued"] is True
    assert backend.cart_add_calls == 1
    item = store.list_outbox()[0]
    # Same op id as the request that actually reached (and committed on) the server.
    assert item["op_id"] == res["op_id"]
    assert item["op_id"] in backend.ledger
    assert item["body_kind"] == "form"

    client.offline_override = False
    stats = engine.replay_outbox()
    assert stats["processed"] == 1
    assert stats["remaining"] == 0
    # Idempotent replay: the server reports a duplicate and never adds twice.
    assert backend.cart_add_calls == 1
    assert store.list_outbox() == []
    log = store.list_sync_log()
    assert log[0]["op_id"] == item["op_id"]
    assert log[0]["message"] == "replay"


def test_queueable_mutation_allowed_methods_only(client, store):
    with pytest.raises(ValueError):
        client.mutate("GET", "/cart/add/a1")
    with pytest.raises(ValueError):
        client.mutate("HEAD", "/cart/add/a1")


def test_queueable_csrf_rotation_retries_once(client, store, backend):
    do_login(client)
    backend.reject_next_csrf = True
    res = client.mutate("POST", "/cart/add/ad_9", body={"quantity": 1}, body_kind="form")
    assert res["queued"] is False
    assert res["data"]["success"] is True
    # One CSRF-refresh GET /auth/login after the 400, then a successful retry.
    login_gets = [c for c in backend.log if c["method"] == "GET" and c["path"] == "/auth/login"]
    assert len(login_gets) == 2
    assert backend.cart_add_calls == 1
    assert store.pending_count() == 0


def test_queueable_mutation_401_clears_session_and_does_not_queue(client, store, backend):
    do_login(client)
    backend.handle_override = None
    original = backend.handle

    def handle(method, path, **kwargs):
        if path.startswith("/cart/add/"):
            return FakeResponse(302, headers={"Location": "/auth/login"})
        return original(method, path, **kwargs)

    backend.handle = handle
    with pytest.raises(AuthRequired):
        client.mutate("POST", "/cart/add/ad_1", body={"quantity": 1}, body_kind="form")
    assert store.load_session() is None
    assert store.pending_count() == 0


def test_send_queued_attaches_csrf_op_and_body(client, store, backend):
    do_login(client)
    item = {
        "op_id": "op_send_queue_1",
        "method": "POST",
        "path": "/cart/add/ad_1",
        "headers": {"X-Requested-With": "XMLHttpRequest"},
        "body_kind": "form",
        "body": {"quantity": 3},
    }
    token = client.fetch_csrf()
    resp = client.send_queued(item, csrf_token=token)
    assert resp.status_code == 200
    post = backend.calls("POST", "/cart/add/ad_1")[0]
    assert post["headers"]["X-CSRFToken"] == token
    assert post["headers"]["X-G2Y-Offline-Op"] == "op_send_queue_1"
    assert post["data"] == {"quantity": 3}
    assert post["json"] is None


def test_send_queued_json_body_and_offline_guard(client, backend):
    item = {
        "op_id": "op_send_queue_2",
        "method": "POST",
        "path": "/api/ads/ad1/like",
        "headers": {},
        "body_kind": "json",
        "body": {"value": 1},
    }
    backend.routes[("POST", "/api/ads/ad1/like")] = json_route({"success": True})
    client.fetch_csrf()
    resp = client.send_queued(item)
    assert resp.status_code == 200
    post = backend.calls("POST", "/api/ads/ad1/like")[0]
    assert post["json"] == {"value": 1}

    client.offline_override = True
    with pytest.raises(OfflineError):
        client.send_queued(item)


# ------------------------------------------------------ account switching
def test_login_same_identifier_keeps_private_cache_and_outbox(client, store, backend):
    do_login(client, "alice", "secret")
    store.put_snapshot("private/wallet/balance", "wallet", {"balance": 7})
    store.put_snapshot("public/feed", "feed", {"ads": []})
    store.enqueue("POST", "/cart/add/a1", op_id="op_same_user_1")
    do_login(client, "alice", "secret")
    assert store.get_snapshot("private/wallet/balance") is not None
    assert store.get_snapshot("public/feed") is not None
    assert store.outbox_counts()["pending"] == 1
    client.offline_override = True
    assert client.get_json("/api/feed", cache_key="public/feed")["from_cache"] is True


def test_login_different_identifier_purges_previous_private_state_and_outbox(client, store, backend):
    do_login(client, "alice", "secret")
    store.put_snapshot("private/wallet/balance", "wallet", {"balance": 7})
    store.put_snapshot("public/feed", "feed", {"ads": [{"ad_id": "pub"}]})
    store.enqueue("POST", "/cart/add/a1", op_id="op_other_user")
    do_login(client, "bob", "hunter2")
    assert store.load_session()["user"]["identifier"] == "bob"
    assert store.get_snapshot("private/wallet/balance") is None
    assert store.get_snapshot("public/feed") is not None
    assert store.outbox_counts()["total"] == 0
    assert store.get_meta("last_user_identifier") == "bob"


# ------------------------------------------------------------------ rooms
def test_check_room_normalizes_caches_and_tracks_recent(client, store, backend):
    backend.routes[("GET", "/konferans/check_room/ABC12")] = json_route({"exists": True, "name": "Salle 1"})
    res = client.check_room(" abc12 ")
    assert res["code"] == "ABC12"
    assert res["result"]["exists"] is True
    assert res["from_cache"] is False
    snap = store.get_snapshot("public/konferans/room/ABC12")
    assert snap["kind"] == "konferans_room"
    assert store.get_meta("konferans_recent") == ["ABC12"]

    client.offline_override = True
    offline = client.check_room("ABC12")
    assert offline["from_cache"] is True
    assert offline["result"]["name"] == "Salle 1"

    with pytest.raises(NativeError):
        client.check_room("A")
    with pytest.raises(NativeError):
        client.check_room("bad code!")
    with pytest.raises(NativeError):
        client.check_room("")


def test_check_room_keeps_only_recent_eight(client, store, backend):
    for i in range(10):
        code = f"R{i:02d}"
        backend.routes[("GET", f"/konferans/check_room/{code}")] = json_route({"exists": True})
        client.check_room(code)
    recent = store.get_meta("konferans_recent")
    assert len(recent) == 8
    assert recent[0] == "R09"
    assert "R00" not in recent and "R01" not in recent


def test_url_building_and_custom_session_not_closed(config, store, backend):
    config2 = NativeConfig(server_url="http://testserver/", data_dir=config.data_dir)
    session = FakeSession(backend)
    client = G2YClient(config2, store, session=session)
    assert client._url("/health") == "http://testserver/health"
    assert client._url("health") == "http://testserver/health"
    assert client._url("https://other.test/x") == "https://other.test/x"
    client.close()
    assert session.closed is False  # injected sessions are owned by the caller
