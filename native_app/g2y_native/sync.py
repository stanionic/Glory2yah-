"""Connectivity monitor + outbox replay + snapshot refresh engine.

Designed to run from a background thread.  It never touches Kivy widgets;
the UI polls :meth:`SyncEngine.status` and re-renders when ``data_version``
changes.
"""
from __future__ import annotations

import threading
import time

import requests

from .api import (
    _looks_like_csrf_error,
    _resp_text,
    _safe_json,
    is_login_response,
)
from .errors import ApiError, AuthRequired, OfflineError
from .parsers import parse_konferans_showcase, parse_mennen_trips

# name, path, params (dict or callable(config)), cache_key, kind
PUBLIC_TASKS = (
    {
        "name": "feed",
        "path": "/api/feed",
        "params": lambda cfg: {"page": 1, "per_page": cfg.page_size},
        "cache_key": "public/feed",
        "kind": "feed",
    },
    {
        "name": "mache",
        "path": "/mache/api/products",
        "params": lambda cfg: {
            "page": 1,
            "per_page": min(40, cfg.page_size * 2),
            "category": "all",
            "sort": "recent",
        },
        "cache_key": "public/mache/all/recent",
        "kind": "mache",
    },
)

PRIVATE_TASKS = (
    {
        "name": "wallet_balance",
        "path": "/api/gkach/balance",
        "params": None,
        "cache_key": "private/wallet/balance",
        "kind": "wallet",
    },
    {
        "name": "wallet_summary",
        "path": "/gkach/api/summary",
        "params": None,
        "cache_key": "private/wallet/summary",
        "kind": "wallet",
    },
    {
        "name": "notifications",
        "path": "/api/notifications",
        "params": lambda cfg: {"page": 1, "per_page": 20},
        "cache_key": "private/notifications",
        "kind": "notifications",
    },
    {
        "name": "cart_count",
        "path": "/cart/api/count",
        "params": None,
        "cache_key": "private/cart/count",
        "kind": "cart",
    },
    {
        "name": "wifi_purchases",
        "path": "/wifi/customer/purchases",
        "params": None,
        "cache_key": "private/wifi/purchases",
        "kind": "wifi",
    },
)


def _params(spec, config):
    raw = spec.get("params")
    return raw(config) if callable(raw) else raw


def _message_from_payload(payload, fallback):
    if isinstance(payload, dict):
        for key in ("error", "message", "msg", "detail"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:300]
    return fallback


class SyncEngine:
    """Replays the outbox and refreshes every cached screen snapshot."""

    def __init__(self, client, store, config=None):
        self.client = client
        self.store = store
        self.config = config or client.config
        self._state_lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self.online = None
        self.syncing = False
        self.last_sync = None
        self.last_probe = None
        self.last_error = None
        self.needs_login = False
        self.last_sync_stats = {}
        self._last_replay_attempt = 0.0

    # ---------------------------------------------------------------- state
    def notify_logged_in(self):
        with self._state_lock:
            self.needs_login = False
            self.last_error = None

    def status(self):
        with self._state_lock:
            online = self.online
            syncing = self.syncing
            last_sync = self.last_sync
            last_probe = self.last_probe
            last_error = self.last_error
            needs_login = self.needs_login
            last_stats = dict(self.last_sync_stats)
        counts = self.store.outbox_counts()
        return {
            "online": online,
            "syncing": syncing,
            "last_sync": last_sync,
            "last_probe": last_probe,
            "last_error": last_error,
            "needs_login": bool(needs_login),
            "pending": int(counts.get("pending", 0)),
            "failed": int(counts.get("failed", 0)),
            "total_queued": int(counts.get("total", 0)),
            "has_session": bool(self.client.has_local_session()),
            "user": self.client.local_user(),
            "data_version": self.store.data_version(),
            "last_stats": last_stats,
        }

    def check_connection(self, timeout=None):
        ok = bool(self.client.probe(timeout=timeout))
        with self._state_lock:
            previous = self.online
            self.online = ok
            self.last_probe = time.time()
            self._came_online = bool(ok and previous is not True)
        return ok

    # --------------------------------------------------------------- replay
    def replay_outbox(self, csrf_token=None):
        """Replay pending operations in order with the server ledger id."""
        stats = {
            "processed": 0,
            "failed": 0,
            "needs_login": False,
            "remaining": 0,
            "messages": [],
        }
        items = self.store.list_outbox(statuses=("pending",))
        if not items:
            stats["remaining"] = int(self.store.outbox_counts().get("pending", 0))
            return stats
        if not self.client.has_local_session():
            stats["needs_login"] = True
            stats["remaining"] = len(items)
            return stats

        token = csrf_token
        if not token:
            try:
                token = self.client.fetch_csrf(force=True)
            except OfflineError as exc:
                self.client.online = False
                stats["messages"].append(str(exc))
                stats["remaining"] = int(self.store.outbox_counts().get("pending", 0))
                return stats
            except ApiError as exc:
                stats["messages"].append(str(exc))
                stats["remaining"] = int(self.store.outbox_counts().get("pending", 0))
                return stats

        needs_login = False
        for item in items:
            if not self.store.mark_sending(item["id"]):
                continue
            try:
                resp = self.client.send_queued(item, csrf_token=token)
                status = getattr(resp, "status_code", 0)
                if status in (400, 419) and _looks_like_csrf_error(resp):
                    # Token rotated/expired mid-replay: refresh once and retry.
                    token = self.client.fetch_csrf(force=True)
                    resp = self.client.send_queued(item, csrf_token=token)
            except AuthRequired:
                self.store.mark_pending(item["id"], "Sesyon an ekspire - konekte ankò.")
                self.client._handle_auth_lost()
                needs_login = True
                break
            except OfflineError:
                self.client.online = False
                self.store.mark_pending(item["id"], "Pa gen koneksyon.")
                break
            except (ApiError, requests.RequestException) as exc:
                self.store.mark_pending(item["id"], str(exc) or "Erè rezo.")
                break

            status = getattr(resp, "status_code", 0)
            payload = _safe_json(resp)
            text = _resp_text(resp)
            headers = getattr(resp, "headers", {}) or {}

            if is_login_response(resp):
                self.store.mark_pending(item["id"], "Sesyon an ekspire - konekte ankò.")
                self.client._handle_auth_lost()
                needs_login = True
                break

            if 200 <= status < 300:
                if isinstance(payload, dict) and payload.get("success") is False:
                    msg = _message_from_payload(
                        payload, "Sèvè a refize aksyon an."
                    )
                    self.store.mark_failed(item["id"], msg, status, text)
                    stats["failed"] += 1
                    stats["messages"].append(msg)
                    continue
                replayed = (
                    headers.get("X-G2Y-Offline-Replay") == "duplicate"
                    or headers.get("x-g2y-offline-replay") == "duplicate"
                )
                self.store.complete_item(
                    item["id"], status, text, message="replay" if replayed else ""
                )
                stats["processed"] += 1
                continue

            if status in (401, 403):
                msg = _message_from_payload(payload, f"Aksè refize ({status}).")
                self.store.mark_failed(item["id"], msg, status, text)
                stats["failed"] += 1
                stats["messages"].append(msg)
                continue

            if status in (408, 425, 429) or status >= 500:
                self.store.mark_pending(item["id"], f"Sèvè a pa disponib ({status}).")
                break

            # Any other 4xx is a permanent validation/business refusal.
            msg = _message_from_payload(
                payload, f"Sèvè a refize aksyon an ({status})."
            )
            self.store.mark_failed(item["id"], msg, status, text)
            stats["failed"] += 1
            stats["messages"].append(msg)

        stats["needs_login"] = needs_login
        stats["remaining"] = int(self.store.outbox_counts().get("pending", 0))
        with self._state_lock:
            self.needs_login = needs_login
        return stats

    # ------------------------------------------------------------- refreshes
    def _fetch_json_spec(self, spec):
        try:
            res = self.client.get_json(
                spec["path"],
                params=_params(spec, self.config),
                cache_key=spec["cache_key"],
                kind=spec["kind"],
            )
        except AuthRequired as exc:
            return "auth", str(exc)
        except OfflineError as exc:
            return "offline", str(exc)
        except ApiError as exc:
            if exc.status == 401:
                return "auth", str(exc)
            if exc.status in (403, 404):
                return "skipped", str(exc)
            return "error", str(exc)
        if res.get("from_cache"):
            # A refresh must never report a cached fallback as fresh data.
            return "offline", "cache"
        return "ok", spec["name"]

    def refresh_public(self):
        stats = {
            "refreshed": 0,
            "errors": [],
            "skipped": [],
            "needs_login": False,
            "offline": False,
        }
        for spec in PUBLIC_TASKS:
            outcome, detail = self._fetch_json_spec(spec)
            if outcome == "ok":
                stats["refreshed"] += 1
            elif outcome == "offline":
                stats["offline"] = True
                return stats
            elif outcome == "skipped":
                stats["skipped"].append(spec["name"])
            else:
                stats["errors"].append(f"{spec['name']}: {detail}")

        # Konferans is a server-rendered page: cache the parsed media showcase.
        try:
            html = self.client.get_html("/konferans/")
            media = parse_konferans_showcase(html)
            self.store.put_snapshot(
                "public/konferans/showcase",
                "konferans",
                {"media": media, "count": len(media)},
            )
            stats["refreshed"] += 1
        except AuthRequired:
            pass  # public page should never require auth
        except OfflineError as exc:
            stats["offline"] = True
            stats["errors"].append(f"konferans: {exc}")
        except ApiError as exc:
            stats["errors"].append(f"konferans: {exc}")
        return stats

    def _refresh_wifi_vendor(self, stats):
        try:
            dash = self.client.get_json(
                "/wifi/vendor/dashboard",
                cache_key="private/wifi/vendor/dashboard",
                kind="wifi_vendor",
            )
            pkgs = self.client.get_json(
                "/wifi/vendor/packages",
                cache_key="private/wifi/vendor/packages",
                kind="wifi_vendor",
            )
        except AuthRequired:
            stats["needs_login"] = True
            return
        except OfflineError:
            stats["offline"] = True
            return
        except ApiError as exc:
            if exc.status in (403, 404):
                # Not a Wi-Fi vendor (or vendor access revoked): never show
                # stale vendor data.
                for key in (
                    "private/wifi/vendor",
                    "private/wifi/vendor/dashboard",
                    "private/wifi/vendor/packages",
                ):
                    self.store.delete_snapshot(key)
                stats["skipped"].append("wifi_vendor")
                return
            stats["errors"].append(f"wifi_vendor: {exc}")
            return
        if dash.get("from_cache") or pkgs.get("from_cache"):
            stats["offline"] = True
            return
        packages = []
        if isinstance(pkgs.get("data"), dict):
            packages = pkgs["data"].get("packages") or []
        self.store.put_snapshot(
            "private/wifi/vendor",
            "wifi_vendor",
            {"dashboard": dash.get("data") or {}, "packages": packages},
        )
        stats["refreshed"] += 1

    def _refresh_mennen(self, stats):
        try:
            html = self.client.get_html("/mennenm/my-trips")
            trips = parse_mennen_trips(html)
            self.store.put_snapshot(
                "private/mennen/trips",
                "mennen",
                {"trips": trips, "count": len(trips)},
            )
            stats["refreshed"] += 1
        except AuthRequired:
            stats["needs_login"] = True
        except OfflineError:
            stats["offline"] = True
        except ApiError as exc:
            if exc.status in (403, 404):
                stats["skipped"].append("mennen")
            else:
                stats["errors"].append(f"mennen: {exc}")

    def refresh_private(self, only=None):
        """Refresh user-scoped snapshots.  ``only`` limits to task names."""
        stats = {
            "refreshed": 0,
            "errors": [],
            "skipped": [],
            "needs_login": False,
            "offline": False,
        }
        if not self.client.has_local_session():
            stats["skipped"].append("no_session")
            return stats
        only_set = set(only) if only is not None else None

        for spec in PRIVATE_TASKS:
            if only_set is not None and spec["name"] not in only_set:
                continue
            outcome, detail = self._fetch_json_spec(spec)
            if outcome == "ok":
                stats["refreshed"] += 1
            elif outcome == "auth":
                stats["needs_login"] = True
                return stats
            elif outcome == "offline":
                stats["offline"] = True
                return stats
            elif outcome == "skipped":
                stats["skipped"].append(spec["name"])
            else:
                stats["errors"].append(f"{spec['name']}: {detail}")

        if only_set is None or "wifi_vendor" in only_set:
            self._refresh_wifi_vendor(stats)
            if stats["needs_login"] or stats["offline"]:
                return stats
        if only_set is None or "mennen" in only_set:
            self._refresh_mennen(stats)
        return stats

    # ----------------------------------------------------------------- sync
    def sync_now(self, probe=True):
        """Probe, replay the outbox, then refresh snapshots (non-reentrant)."""
        if not self._sync_lock.acquire(blocking=False):
            out = self.status()
            out["busy"] = True
            return out
        result = {
            "online": False,
            "busy": False,
            "processed": 0,
            "failed": 0,
            "refreshed_public": 0,
            "refreshed_private": 0,
            "needs_login": False,
            "errors": [],
        }
        try:
            with self._state_lock:
                self.syncing = True
                self.last_error = None
            if probe:
                online = self.check_connection()
            else:
                online = self.online is True
            result["online"] = bool(online)
            if not online:
                with self._state_lock:
                    self.last_error = "Pa gen koneksyon."
                    self.last_sync_stats = dict(result)
                return result

            with self._state_lock:
                self.online = True
                self._last_replay_attempt = time.time()

            replay = self.replay_outbox()
            result["processed"] = int(replay.get("processed", 0))
            result["failed"] = int(replay.get("failed", 0))
            result["errors"].extend(replay.get("messages") or [])
            needs_login = bool(replay.get("needs_login"))

            pub = self.refresh_public()
            result["refreshed_public"] = int(pub.get("refreshed", 0))
            result["errors"].extend(pub.get("errors") or [])
            if pub.get("offline"):
                result["online"] = False

            if result["online"] and not needs_login and self.client.has_local_session():
                # A full private refresh after replay also pulls the new cart
                # count/notifications that queued actions may have changed.
                priv = self.refresh_private(only=None)
                result["refreshed_private"] = int(priv.get("refreshed", 0))
                result["errors"].extend(priv.get("errors") or [])
                needs_login = needs_login or bool(priv.get("needs_login"))
                if priv.get("offline"):
                    result["online"] = False

            result["needs_login"] = needs_login
            with self._state_lock:
                self.needs_login = needs_login
                self.last_sync = time.time()
                self.last_error = result["errors"][0] if result["errors"] else None
                if not result["online"]:
                    self.online = False
                self.last_sync_stats = dict(result)
            return result
        finally:
            with self._state_lock:
                self.syncing = False
            self._sync_lock.release()

    def tick(self):
        """Periodic worker step: probe and sync when due/just reconnected."""
        now = time.time()
        with self._state_lock:
            previous = self.online
        online = self.check_connection()
        if not online:
            return self.status()
        with self._state_lock:
            came_online = previous is not True
            last_sync = self.last_sync
            last_replay = self._last_replay_attempt
        pending = self.store.pending_count()
        retry_gap = min(self.config.sync_interval, 5.0)
        due = (
            came_online
            or last_sync is None
            or (now - last_sync) >= self.config.sync_interval
            or (pending > 0 and (now - last_replay) >= retry_gap)
        )
        if due:
            self.sync_now(probe=False)
        return self.status()
