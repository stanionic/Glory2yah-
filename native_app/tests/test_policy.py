import pytest

from g2y_native.policy import (
    OP_ID_RE,
    is_never_cache_get,
    is_never_queue,
    is_queueable_mutation,
    make_op_id,
    path_only,
    requires_live_connection,
)


@pytest.mark.parametrize("method,path", [
    ("POST", "/cart/add/ad_123"),
    ("POST", "/cart/update/42"),
    ("POST", "/cart/remove/42"),
    ("POST", "/api/notifications/5/read"),
    ("POST", "/api/notifications/read-all"),
    ("POST", "/api/ads/ad-1/like"),
    ("POST", "/cart/add/ad_123?next=/mache"),
])
def test_allowlisted_safe_mutations_are_queueable(method, path):
    assert is_queueable_mutation(method, path) is True
    assert requires_live_connection(method, path) is False


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/feed"),
    ("POST", "/mache/api/products"),
    ("POST", "/cart/add/"),
    ("POST", "/cart/add/abc/extra"),
    ("POST", "/cart/update/abc"),
    ("POST", "/cart/remove/1/checkout"),
    ("POST", "/api/notifications/5/delete"),
    ("PUT", "/cart/update/42"),
    ("DELETE", "/cart/remove/42"),
    ("POST", "/api/ads/ad1/like/extra"),
])
def test_non_allowlisted_mutations_are_live_only(method, path):
    assert is_queueable_mutation(method, path) is False
    assert requires_live_connection(method, path) is True


@pytest.mark.parametrize("path", [
    "/auth/login",
    "/auth/otp/send",
    "/auth/verify",
    "/auth/session",
    "/auth/logout",
    "/admin/users",
    "/admin",
    "/api/auth/login",
    "/wallet/withdraw",
    "/gkach/transfer",
    "/gkach/pay",
    "/checkout/pay/1",
    "/api/wallet/checkout",
    "/api/ads/ad1/buy",
    "/api/ads/ad1/purchase",
    "/api/wifi/renew/5",
    "/api/subscribe",
    "/api/tip/1",
    "/api/donate",
    "/api/otp/check",
    "/api/verify-phone",
    "/api/session/refresh",
    "/socket.io/emit",
    "/pwa/api/sync",
    "/callmebot/send",
])
def test_sensitive_routes_are_never_queued(path):
    assert is_never_queue("POST", path) is True
    assert is_queueable_mutation("POST", path) is False
    assert requires_live_connection("POST", path) is True


def test_money_segment_wins_over_allowlist_pattern():
    # A money segment anywhere in the path always wins over allow-list rules,
    # even when the route shape itself looks allow-listed.
    assert is_never_queue("POST", "/cart/add/checkout") is True
    assert is_queueable_mutation("POST", "/cart/add/checkout") is False
    assert is_queueable_mutation("POST", "/api/ads/pay/like") is False
    assert is_queueable_mutation("POST", "/api/ads/checkout/like") is False
    assert is_queueable_mutation("POST", "/api/ads/ad_1/like") is True


def test_safe_methods_never_require_live_connection():
    for method in ("GET", "HEAD", "OPTIONS"):
        assert is_never_queue(method, "/wallet/withdraw") is False
        assert requires_live_connection(method, "/wallet/withdraw") is False
        assert is_queueable_mutation(method, "/cart/add/a1") is False


@pytest.mark.parametrize("path", [
    "/auth/login",
    "/admin/dashboard",
    "/sw.js",
    "/checkout",
    "/socket.io/?EIO=4",
    "/pwa/api/offline",
])
def test_sensitive_get_paths_are_never_cached(path):
    assert is_never_cache_get(path) is True


@pytest.mark.parametrize("path", [
    "/api/feed",
    "/mache/api/products?page=1",
    "/konferans/check_room/ABC",
    "/cart/api/count",
    "/wifi/customer/purchases",
])
def test_normal_get_paths_are_cacheable(path):
    assert is_never_cache_get(path) is False


def test_path_only_normalizes_queries_fragments_and_slashes():
    assert path_only("/cart/add/a1?x=1#frag") == "/cart/add/a1"
    assert path_only("cart/add/a1") == "/cart/add/a1"
    assert path_only("  /api/feed?page=2  ") == "/api/feed"
    assert path_only("https://example.test/api/feed?page=1") == "/api/feed"


def test_operation_ids_match_server_regex_and_are_unique():
    ids = {make_op_id() for _ in range(20)}
    assert len(ids) == 20
    for op_id in ids:
        assert OP_ID_RE.match(op_id)
        assert op_id.startswith("op_")
