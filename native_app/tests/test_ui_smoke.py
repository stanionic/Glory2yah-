"""Headless Kivy smoke tests for the native app shell and screens."""
import os
import sys
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
NATIVE_DIR = TESTS_DIR.parent
_TMP_DATA = Path(os.environ.get("TEMP", str(Path.home()))) / "opencode" / "g2y_native_ui_tests"

os.environ.setdefault("KIVY_NO_ARGS", "1")
os.environ.setdefault("KIVY_NO_CONSOLELOG", "1")
os.environ.setdefault("KIVY_WINDOW", "sdl2")
os.environ.setdefault("KIVY_GL_BACKEND", "mock")
os.environ["G2Y_NATIVE_HEADLESS"] = "1"
os.environ["G2Y_NATIVE_DATA_DIR"] = str(_TMP_DATA)

for path in (str(NATIVE_DIR), str(TESTS_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

import pytest  # noqa: E402
from kivy.clock import Clock  # noqa: E402

from fakes import FakeBackend, FakeResponse, FakeSession  # noqa: E402
from g2y_native import ui  # noqa: E402
from g2y_native.api import G2YClient  # noqa: E402
from g2y_native.config import NativeConfig  # noqa: E402
from g2y_native.store import LocalStore  # noqa: E402
from g2y_native.sync import SyncEngine  # noqa: E402


def pump(condition, timeout=6.0):
    """Flush Kivy's Clock until the background thread callback settles."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        Clock.tick()
        if condition():
            return True
        time.sleep(0.02)
    Clock.tick()
    return bool(condition())


class HeadlessApp(ui.G2YNativeApp):
    """Build the real Root against an injected, network-free client."""

    def __init__(self, backend, data_dir, **kwargs):
        super().__init__(**kwargs)
        self._test_backend = backend
        self._test_data_dir = data_dir

    def build(self):
        self.config = NativeConfig(
            server_url="http://testserver",
            data_dir=self._test_data_dir,
            timeout=0.5,
            probe_timeout=0.3,
            probe_interval=0.2,
            sync_interval=0.5,
            page_size=20,
        )
        self.store = LocalStore(self.config.db_path)
        self.client = G2YClient(self.config, self.store, session=FakeSession(self._test_backend))
        self.engine = SyncEngine(self.client, self.store, self.config)
        self.root_widget = ui.Root(self)
        return self.root_widget


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path


def make_app(data_dir, backend=None):
    backend = backend or FakeBackend()
    app = HeadlessApp(backend, data_dir)
    root = app.build()
    return app, root, backend


def test_builds_all_screens_and_renders_cached_snapshots(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        names = [screen.name for screen in root.sm.screens]
        assert names == [
            "login", "feed", "mache", "wallet", "konferans", "more",
            "wifi", "mennen", "notifications", "outbox",
        ]
        assert root.sm.current == "login"
        assert root.topbar.height == 0
        assert root.nav.height == 0

        app.store.put_snapshot("public/feed", "feed", {
            "ads": [{"ad_id": "a1", "title": "Test Ad", "description": "Hello offline",
                     "price_gkach": 500, "category": "electronics", "ad_type": "sell"}],
        })
        app.store.put_snapshot("public/mache/all/recent", "mache", {
            "products": [{"ad_id": "p1", "title": "Test Product", "description": "Desc",
                          "price_gkach": 250, "category": "home", "ad_type": "sell"}],
        })
        app.store.put_snapshot("private/wallet/balance", "wallet", {"balance": 1500})
        app.store.put_snapshot("private/wallet/summary", "wallet", {
            "total_clicks": 4, "reward_earnings": 100,
        })
        app.store.put_snapshot("private/notifications", "notifications", {
            "items": [{"id": 3, "title": "Bonjou", "message": "Mesaj", "is_read": False}],
            "unread_count": 1,
        })
        app.store.put_snapshot("private/mennen/trips", "mennen", {
            "trips": [{"trip_id": 5, "route": "Pòtoprens → Okay",
                       "meta": "Jodi a", "price": "1,000 Gk", "status": "open"}],
            "count": 1,
        })
        app.store.put_snapshot("private/wifi/purchases", "wifi", {
            "purchases": [{"package": "Pake 1h", "amount_gkach": 50, "status": "aktif"}],
        })
        app.store.put_snapshot("private/wifi/vendor", "wifi_vendor", {
            "dashboard": {"vendor": {"business_name": "WiFi Kafe", "status": "aktif"},
                          "access": {"state": "open"}},
            "packages": [{"name": "Pake 1h", "price_gkach": 50, "duration_minutes": 60}],
        })
        app.store.put_snapshot("public/konferans/showcase", "konferans", {
            "media": [{"type": "video", "title": "Live", "room": "K1"}],
            "count": 1,
        })
        app.store.set_meta("konferans_recent", ["ROOM1"])
        app.store.put_snapshot("public/konferans/room/ROOM1", "konferans_room", {
            "exists": True, "access_mode": "public", "schedule_status": "live",
        })
        app.store.put_snapshot("private/cart/count", "cart", {"count": 2})

        for name, screen_name in (
            ("feed", "feed"), ("mache", "mache"), ("wallet", "wallet"),
            ("konferans", "konferans"), ("more", "more"), ("wifi", "wifi"),
            ("mennen", "mennen"), ("notifications", "notifications"),
            ("outbox", "outbox"),
        ):
            root.open_screen(name)
            root.poll(0)
            assert root.sm.current == screen_name
            assert root.topbar.height > 0
            assert root.nav.height > 0
            screen = root.sm.get_screen(screen_name)
            if screen_name == "konferans":
                assert len(screen.showcase_grid.children) > 0
            elif screen_name == "more":
                assert "Konekte" in screen.user_label.text or "Pa konekte" in screen.user_label.text
            else:
                assert len(screen.grid.children) > 0, name

        feed = root.sm.get_screen("feed")
        assert "1 pòs" in feed.info.text
        mache = root.sm.get_screen("mache")
        assert "1 pwodui" in mache.info.text
        assert "panier: 2" in mache.info.text
        wallet = root.sm.get_screen("wallet")
        assert len(wallet.grid.children) == 3  # balance, summary, safety note
        konferans = root.sm.get_screen("konferans")
        assert len(konferans.recent_grid.children) == 1
        assert len(konferans.showcase_grid.children) == 1
        more = root.sm.get_screen("more")
        assert more.user_label.text == "Pa konekte"
        assert "Sèvè: http://testserver" in more.sync_label.text
        wifi = root.sm.get_screen("wifi")
        assert any("achte:" in w for w in [wifi.info.text])
        mennen = root.sm.get_screen("mennen")
        assert "1 vwayaj" in mennen.info.text
        notifications = root.sm.get_screen("notifications")
        assert "1 pa li" in notifications.info.text
        outbox = root.sm.get_screen("outbox")
        assert "0 an atant" in outbox.info.text
    finally:
        app.on_stop()


def test_status_updates_and_expired_session_returns_to_login(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        root.open_screen("feed")
        assert root.sm.current == "feed"
        app.engine.online = True
        root.poll(0)
        assert root.topbar.status_label.text == "Anliy"

        app.engine.online = False
        root.poll(0)
        assert root.topbar.status_label.text == "Offline"

        app.engine.online = None
        app.engine.syncing = True
        root.poll(0)
        assert root.topbar.status_label.text == "Ap senkronize..."

        app.engine.syncing = False
        app.store.enqueue("POST", "/cart/add/a1", op_id="op_status_ui1")
        root.poll(0)
        assert root.topbar.status_label.text.endswith("• 1")

        app.engine.needs_login = True
        root.poll(0)
        assert root.sm.current == "login"
        assert root.topbar.height == 0
        assert root.nav.height == 0

        app.engine.needs_login = False
        root.open_screen("feed")
        assert root.sm.current == "feed"
    finally:
        app.on_stop()


def test_login_form_validation_and_offline_cart_queue(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        login = root.sm.get_screen("login")
        login._submit()
        assert login.error.text == "Antre idantifyan ak modpas ou."
        assert login.password.text == ""

        # Offline cart add from the Mache screen is queued, never sent.
        app.client.offline_override = True
        root.open_screen("mache")
        root.sm.get_screen("mache")._add({"ad_id": "ad_9", "title": "Rad"})
        assert pump(lambda: app.store.pending_count() == 1)
        assert pump(lambda: "Sove offline" in root.toast._label.text)
        item = app.store.list_outbox()[0]
        assert item["path"] == "/cart/add/ad_9"
        assert item["body"] == {"quantity": 1}
        assert item["headers"]["X-Requested-With"] == "XMLHttpRequest"
        assert backend.log == []

        # The outbox screen shows the queued action.
        root.open_screen("outbox")
        root.poll(0)
        outbox = root.sm.get_screen("outbox")
        assert "1 an atant" in outbox.info.text
        assert len(outbox.grid.children) == 1

        # Discard clears it again.
        root.discard_outbox(item["id"])
        assert app.store.pending_count() == 0
    finally:
        app.on_stop()


def test_logout_offline_returns_to_login_and_clears_private_state(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        app.store.put_snapshot("public/feed", "feed", {"ads": []})
        app.store.put_snapshot("private/wallet/balance", "wallet", {"balance": 10})
        app.store.save_session(
            [{"name": "session", "value": "sess-alice", "domain": "testserver"}],
            user={"identifier": "alice", "label": "alice"},
        )
        app.store.enqueue("POST", "/cart/add/a1", op_id="op_logout_ui9")
        app.client.offline_override = True
        # Reload cookies from the freshly saved session so the app sees a user.
        app.client._load_cookies()
        assert app.client.has_local_session() is True

        root.sm.current = "more"
        root.logout_async()
        assert pump(lambda: root.sm.current == "login")
        assert app.store.load_session() is None
        assert app.store.get_snapshot("private/wallet/balance") is None
        assert app.store.get_snapshot("public/feed") is not None
        assert app.store.pending_count() == 0
        assert root.topbar.height == 0
    finally:
        app.on_stop()


def test_manual_sync_offline_reports_without_crashing(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        backend.offline = True
        app.client.offline_override = True
        root.open_screen("feed")
        root.trigger_sync()
        assert pump(lambda: root._sync_thread is not None and not root._sync_thread.is_alive())
        assert pump(lambda: root.toast._label.text.startswith("Toujou offline"))
        assert app.engine.last_sync is None
    finally:
        app.on_stop()


# --------------------------------------------------- per-page interactions
def seed_public_routes(backend):
    from fakes import json_route
    backend.routes[("GET", "/api/feed")] = json_route({
        "success": True,
        "ads": [{"ad_id": "a1", "title": "Ad", "description": "Desc",
                 "price_gkach": 100, "ad_type": "sell"}],
        "page": 1,
    })
    backend.routes[("GET", "/mache/api/products")] = json_route({
        "success": True,
        "products": [{"ad_id": "p1", "title": "Prod", "description": "Desc",
                      "price_gkach": 200, "ad_type": "sell"}],
        "has_more": False,
    })
    backend.routes[("GET", "/konferans/")] = FakeResponse(200, text=(
        '<div class="konf-scroll-item" data-type="video" data-title="Live" '
        'data-url="/m/live.m3u8" data-room="K1"></div>'
    ))


def test_login_page_online_flow_to_feed_and_sync(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        seed_public_routes(backend)
        login = root.sm.get_screen("login")
        login.identifier.text = "alice"
        login.password.text = "secret"
        login._submit()
        assert pump(lambda: root.sm.current == "feed")
        assert pump(lambda: app.engine.last_sync is not None)
        assert app.client.has_local_session() is True
        assert app.client.local_user()["identifier"] == "alice"
        assert login.password.text == ""  # password field cleared, never kept
        assert "Byenveni, alice" in root.toast._label.text
        assert app.store.get_snapshot("public/feed") is not None
        assert app.store.get_snapshot("public/mache/all/recent") is not None
        assert app.store.get_snapshot("public/konferans/showcase") is not None
        root.poll(0)
        assert root.topbar.status_label.text == "Anliy"
        feed = root.sm.get_screen("feed")
        assert "1 pòs" in feed.info.text
        assert len(feed.grid.children) == 1
    finally:
        app.on_stop()


def test_login_page_bad_credentials_shows_error(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        login = root.sm.get_screen("login")
        login.identifier.text = "alice"
        login.password.text = "wrong"
        login._submit()
        assert pump(lambda: login.button.text == "Konekte" and login.error.text != "")
        assert "kòrèk" in login.error.text
        assert root.sm.current == "login"
        assert login.password.text == ""
        assert app.store.load_session() is None
    finally:
        app.on_stop()


def test_mache_page_loads_online_then_adds_to_cart(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        seed_public_routes(backend)
        app.client.login("alice", "secret")
        app.engine.online = True
        root.open_screen("mache")
        mache = root.sm.get_screen("mache")
        # Empty cache triggers an online fetch for the default filter.
        assert pump(lambda: app.store.get_snapshot("public/mache/all/recent") is not None)
        Clock.tick()
        root.poll(0)
        assert "1 pwodui" in mache.info.text

        # Tap "add to cart" online: sent live, never queued.
        mache._add({"ad_id": "p1", "title": "Prod"})
        assert pump(lambda: "Ajoute nan panier" in root.toast._label.text)
        assert backend.cart_add_calls == 1
        assert app.store.outbox_counts()["total"] == 0
        # The follow-up private refresh pulls the cart count badge.
        assert pump(lambda: app.store.get_snapshot("private/cart/count") is not None)
        Clock.tick()
        root.poll(0)
        assert app.store.get_snapshot("private/cart/count")["payload"]["count"] == 1
        assert "panier: 1" in mache.info.text
    finally:
        app.on_stop()


def test_konferans_page_check_room_online_then_from_cache(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        from fakes import json_route
        backend.routes[("GET", "/konferans/check_room/AB12")] = json_route({
            "exists": True, "access_mode": "public", "schedule_status": "live",
        })
        root.sm.current = "konferans"
        konf = root.sm.get_screen("konferans")

        konf.code_input.text = ""
        konf._check()
        assert "Antre yon kòd sal" in root.toast._label.text

        konf.code_input.text = "ab12"
        konf._check()
        assert pump(lambda: "Sal AB12: egziste" in konf.result_label.text)
        assert "Aksè: public" in konf.result_label.text
        assert "soti nan cache" not in konf.result_label.text
        assert app.store.get_meta("konferans_recent") == ["AB12"]
        assert len(konf.recent_grid.children) == 1

        # Same room while offline is answered from the local snapshot.
        app.client.offline_override = True
        konf.code_input.text = "AB12"
        konf._check()
        assert pump(lambda: "(soti nan cache)" in konf.result_label.text)
        assert "egziste" in konf.result_label.text
    finally:
        app.on_stop()


def test_notifications_page_queues_mark_read_offline(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        app.client.offline_override = True
        app.store.put_snapshot("private/notifications", "notifications", {
            "items": [
                {"id": 3, "title": "Bonjou", "message": "Mesaj", "is_read": False},
                {"id": 4, "title": "Ansyen", "is_read": True},
            ],
            "unread_count": 1,
        })
        root.open_screen("notifications")
        notif = root.sm.get_screen("notifications")
        assert "2 afichaj" in notif.info.text
        assert len(notif.grid.children) == 2
        # First card (top of reversed grid) is the newest unread one.
        notif._mark_read(3)
        assert pump(lambda: app.store.pending_count() == 1)
        assert pump(lambda: "Ap make li lè ou online" in root.toast._label.text)
        item = app.store.list_outbox()[0]
        assert item["path"] == "/api/notifications/3/read"
        assert item["method"] == "POST"
        assert item["headers"]["X-Requested-With"] == "XMLHttpRequest"
        assert backend.log == []
    finally:
        app.on_stop()


def test_outbox_page_retry_and_discard(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        app.client.offline_override = True
        pending = app.store.enqueue(
            "POST", "/cart/add/a1", body={"quantity": 1}, body_kind="form",
            description="Ajoute nan panier: A", op_id="op_ui_outbox_1",
        )
        failed = app.store.enqueue(
            "POST", "/api/ads/a2/like", body_kind="none",
            description="Like A2", op_id="op_ui_outbox_2",
        )
        app.store.mark_failed(failed["id"], "Stock fini", 400, "err")
        root.open_screen("outbox")
        outbox = root.sm.get_screen("outbox")
        assert "1 an atant" in outbox.info.text
        assert "1 echwe" in outbox.info.text
        assert len(outbox.grid.children) == 2

        # Retrying a failed item makes it pending again and triggers a sync
        # attempt in the background (which stays offline here).
        root.retry_outbox(failed["id"])
        assert app.store.get_outbox_item(failed["id"])["status"] == "pending"
        assert app.store.pending_count() == 2
        assert pump(lambda: root._sync_thread is not None and not root._sync_thread.is_alive())
        assert app.engine.last_sync is None
        assert app.store.pending_count() == 2

        # Discarding removes the item and updates the screen.
        root.discard_outbox(pending["id"])
        assert app.store.get_outbox_item(pending["id"]) is None
        assert "Aksyon an efase" in root.toast._label.text
        root.poll(0)
        assert "1 an atant" in outbox.info.text
        assert len(outbox.grid.children) == 1
    finally:
        app.on_stop()


def test_wifi_mennen_wallet_pages_render_and_empty_states(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        # Empty states first.
        root.open_screen("wallet")
        wallet = root.sm.get_screen("wallet")
        assert len(wallet.grid.children) == 2  # balance card + safety note
        root.open_screen("wifi")
        wifi = root.sm.get_screen("wifi")
        assert "Pa gen done Wi-Fi sove" in wifi.info.text
        root.open_screen("mennen")
        mennen = root.sm.get_screen("mennen")
        assert "Pa gen done vwayaj sove" in mennen.info.text
        assert len(mennen.grid.children) == 2  # message + live-only note

        # Populated snapshots render on the same screens without refetching.
        app.store.put_snapshot("private/wallet/balance", "wallet", {"balance": 2500})
        app.store.put_snapshot("private/wallet/summary", "wallet", {
            "total_clicks": 3, "reward_earnings": 120, "sales_earnings": 0,
            "cashback_earnings": 10, "referral_earnings": 5,
        })
        app.store.put_snapshot("private/wifi/purchases", "wifi", {
            "purchases": [{"package": "Pake 1h", "amount_gkach": 50,
                           "status": "aktif", "duration_minutes": 60}],
        })
        app.store.put_snapshot("private/wifi/vendor", "wifi_vendor", {
            "dashboard": {"vendor": {"business_name": "WiFi Kafe", "status": "aktif"},
                          "access": {"state": "open"}},
            "packages": [{"name": "Pake 1h", "price_gkach": 50,
                          "duration_minutes": 60}],
        })
        app.store.put_snapshot("private/mennen/trips", "mennen", {
            "trips": [{"trip_id": 5, "route": "Pòtoprens Okay",
                       "meta": "Jodi a", "price": "1,000 Gk", "status": "negotiating"}],
            "count": 1,
        })
        root.poll(0)
        root.refresh_current_screen()  # mennen is current
        assert "1 vwayaj" in mennen.info.text
        assert len(mennen.grid.children) == 2  # trip card + note

        root.open_screen("wifi")
        root.poll(0)
        assert "achte:" in wifi.info.text and "vandè:" in wifi.info.text
        assert len(wifi.grid.children) >= 4  # 2 section titles + cards + note

        root.open_screen("wallet")
        root.poll(0)
        assert len(wallet.grid.children) == 3  # balance + summary + note
        texts = []

        def collect(widget):
            if hasattr(widget, "text"):
                texts.append(str(widget.text))
            for child in getattr(widget, "children", []):
                collect(child)

        collect(wallet)
        assert any("2,500 Gk" in t for t in texts)
        assert any("120 Gk" in t for t in texts)
        assert backend.log == []
    finally:
        app.on_stop()


def test_more_page_login_state_navigation_and_online_logout(data_dir):
    app, root, backend = make_app(data_dir)
    try:
        app.client.login("alice", "secret")
        app.engine.notify_logged_in()
        root.open_screen("more")
        more = root.sm.get_screen("more")
        root.poll(0)
        assert more.user_label.text == "Konekte kòm alice"
        assert "modpas ou pa sere" in more.account_sub.text
        assert "Sèvè: http://testserver" in more.sync_label.text

        # Every More menu target is reachable and returns cleanly to More.
        for target in ("wifi", "mennen", "notifications", "outbox"):
            root.open_screen(target)
            assert root.sm.current == target
            root.open_screen("more")
            assert root.sm.current == "more"

        # Online logout revokes the server session and clears private state.
        app.store.put_snapshot("private/wallet/balance", "wallet", {"balance": 9})
        app.store.put_snapshot("public/feed", "feed", {"ads": []})
        app.store.enqueue("POST", "/cart/add/a1", op_id="op_ui_logout_1")
        root.logout_async()
        assert pump(lambda: root.sm.current == "login")
        assert "Ou dekonekte" in root.toast._label.text
        assert app.store.load_session() is None
        assert app.store.get_snapshot("private/wallet/balance") is None
        assert app.store.get_snapshot("public/feed") is not None
        assert app.store.pending_count() == 0
        assert len(backend.calls("GET", "/auth/logout")) == 1
        assert root.topbar.height == 0

        root.open_screen("more")
        root.poll(0)
        assert more.user_label.text == "Pa konekte"
    finally:
        app.on_stop()
