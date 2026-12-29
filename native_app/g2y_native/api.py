"""HTTP client for the Glory2Yah native app.

Reuses the existing Flask session auth and CSRF protection:
* GET JSON endpoints are cached as device snapshots and served when offline.
* Queue-able mutations are stored in the local outbox when the network fails
  and replayed with ``X-G2Y-Offline-Op`` (server idempotency ledger).
* Login/OTP, money movements and every non-allow-listed mutation require a
  live connection and raise :class:`LiveConnectionRequired` offline.
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlencode

import requests
from requests.cookies import create_cookie

from .errors import (
    ApiError,
    AuthError,
    AuthRequired,
    LiveConnectionRequired,
    NativeError,
    OfflineError,
)
from .parsers import extract_csrf_token
from .policy import (
    is_never_cache_get,
    is_queueable_mutation,
    make_op_id,
    path_only,
)

CSRF_HEADER = "X-CSRFToken"
OP_HEADER = "X-G2Y-Offline-Op"
AJAX_HEADER = ("X-Requested-With", "XMLHttpRequest")
CSRF_TTL = 1500.0  # 25 minutes; refreshed on 400/419 or forced replay
ROOM_CODE_RE = re.compile(r"^[A-Z0-9_-]{2,32}$")


def _safe_json(resp):
    try:
        return resp.json()
    except Exception:
        return None


def _resp_text(resp):
    try:
        return resp.text or ""
    except Exception:
        return ""


def _error_message(resp, payload=None):
    if isinstance(payload, dict):
        for key in ("error", "message", "msg", "detail"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:300]
    text = _resp_text(resp).strip()
    if text and not text.lstrip().startswith("<"):
        return text[:300]
    return f"Erè sèvè ({getattr(resp, 'status_code', '?')})"


def _looks_like_csrf_error(resp):
    if getattr(resp, "status_code", 0) == 419:
        return True
    text = _resp_text(resp).lower()
    return "csrf" in text


def is_login_redirect(resp):
    status = getattr(resp, "status_code", 0)
    if status not in (301, 302, 303, 307, 308):
        return False
    location = (getattr(resp, "headers", {}) or {}).get("Location", "") or ""
    return "/auth/login" in location


def is_login_response(resp):
    return getattr(resp, "status_code", 0) == 401 or is_login_redirect(resp)


def _final_url(resp):
    url = getattr(resp, "url", "") or ""
    if not url and getattr(resp, "history", None):
        url = getattr(resp.history[-1], "url", "") or ""
    headers = getattr(resp, "headers", {}) or {}
    if not url and headers.get("Location"):
        url = headers["Location"]
    return str(url)


class G2YClient:
    """Session-aware API client with snapshot caching and offline outbox."""

    def __init__(self, config, store, session=None):
        self.config = config
        self.store = store
        self.http = session if session is not None else requests.Session()
        self._owns_session = session is None
        try:
            self.http.headers.update({
                "User-Agent": "Glory2YahNative/1.0 (Kivy)",
                "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            })
        except Exception:
            pass
        self.offline_override = False
        self.online = None
        self._csrf_token = None
        self._csrf_at = 0.0
        self._session_user = {}
        self._load_cookies()

    # ------------------------------------------------------------- plumbing
    def _url(self, path):
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return self.config.server_url.rstrip("/") + "/" + path.lstrip("/")

    def _send(self, method, path, *, params=None, json_body=None, json=None,
              data=None, headers=None, timeout=None, allow_redirects=True):
        if self.offline_override:
            raise OfflineError("Aparèy la offline.")
        body_json = json_body if json_body is not None else json
        try:
            return self.http.request(
                method.upper(),
                self._url(path),
                params=params,
                json=body_json,
                data=data,
                headers=headers,
                timeout=timeout or self.config.timeout,
                allow_redirects=allow_redirects,
            )
        except requests.RequestException as exc:
            self.online = False
            raise OfflineError("Pa gen koneksyon ak sèvè a.") from exc

    def close(self):
        if self._owns_session:
            try:
                self.http.close()
            except Exception:
                pass

    # -------------------------------------------------------------- cookies
    def _load_cookies(self):
        record = self.store.load_session()
        self._session_user = {}
        if not record:
            return
        now = time.time()
        for raw in record.get("cookies") or []:
            if not isinstance(raw, dict) or not raw.get("name"):
                continue
            expires = raw.get("expires")
            if expires is not None:
                try:
                    expires = int(expires)
                except (TypeError, ValueError):
                    expires = None
            if expires is not None and expires < now:
                continue
            try:
                cookie = create_cookie(
                    name=str(raw["name"]),
                    value=str(raw.get("value", "")),
                    domain=str(raw.get("domain") or ""),
                    path=str(raw.get("path") or "/"),
                    secure=bool(raw.get("secure")),
                    expires=expires,
                )
                self.http.cookies.set_cookie(cookie)
            except Exception:
                continue
        self._session_user = dict(record.get("user") or {})

    def _dump_cookies(self):
        out = []
        try:
            jar = list(self.http.cookies)
        except Exception:
            jar = []
        for cookie in jar:
            out.append({
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain or "",
                "path": cookie.path or "/",
                "secure": bool(cookie.secure),
                "expires": cookie.expires,
            })
        return out

    def _clear_http_cookies(self):
        try:
            self.http.cookies.clear()
        except Exception:
            pass
        self._session_user = {}

    def _maybe_persist(self, resp):
        """Refresh stored cookies when the server rotates them."""
        headers = getattr(resp, "headers", None) or {}
        if "Set-Cookie" not in headers and "set-cookie" not in headers:
            return
        if self.store.load_session() is None:
            return
        self._persist_session()

    def _persist_session(self, user=None):
        cookies = self._dump_cookies()
        if not cookies:
            return
        existing = self.store.load_session() or {}
        chosen_user = user if user is not None else (
            self._session_user or existing.get("user") or {}
        )
        self.store.save_session(cookies, user=chosen_user)
        self._session_user = dict(chosen_user or {})

    def has_local_session(self):
        try:
            return len(list(self.http.cookies)) > 0 and self.store.load_session() is not None
        except Exception:
            return False

    def local_user(self):
        record = self.store.load_session() or {}
        return dict(record.get("user") or self._session_user or {})

    def _handle_auth_lost(self):
        self._clear_http_cookies()
        self.store.clear_session()
        self._csrf_token = None
        self._csrf_at = 0.0

    def set_online(self, value):
        self.online = None if value is None else bool(value)

    # ----------------------------------------------------------- connectivity
    def probe(self, timeout=None):
        """Cheap /health probe used to detect connectivity transitions."""
        if self.offline_override:
            self.online = False
            return False
        try:
            resp = self.http.get(
                self._url("/health"),
                headers={"Accept": "application/json"},
                timeout=timeout or self.config.probe_timeout,
            )
            ok = getattr(resp, "status_code", 0) == 200
            if ok:
                data = _safe_json(resp)
                if isinstance(data, dict) and "status" in data:
                    ok = data.get("status") == "healthy"
        except requests.RequestException:
            ok = False
        except Exception:
            ok = False
        self.online = ok
        return ok

    # ------------------------------------------------------------------ CSRF
    def fetch_csrf(self, force=False):
        if (
            not force
            and self._csrf_token
            and (time.monotonic() - self._csrf_at) < CSRF_TTL
        ):
            return self._csrf_token
        resp = self._send(
            "GET", "/auth/login",
            headers={"Accept": "text/html,application/xhtml+xml"},
            allow_redirects=True,
        )
        self._maybe_persist(resp)
        token = extract_csrf_token(_resp_text(resp))
        if not token:
            home = self._send(
                "GET", "/",
                headers={"Accept": "text/html,application/xhtml+xml"},
                allow_redirects=True,
            )
            token = extract_csrf_token(_resp_text(home))
        if not token:
            raise ApiError(
                "Token sekirite pa jwenn nan sèvè a.",
                status=getattr(resp, "status_code", None),
            )
        self._csrf_token = token
        self._csrf_at = time.monotonic()
        return token

    # ------------------------------------------------------------------ auth
    def _verify_session(self):
        resp = self._send(
            "GET", "/cart/api/count",
            headers={"Accept": "application/json"},
            allow_redirects=False,
        )
        if getattr(resp, "status_code", 0) == 200:
            data = _safe_json(resp)
            return isinstance(data, dict) and "count" in data
        return False

    def login(self, identifier, password):
        """Authenticate online against /auth/login. Never queues or caches."""
        identifier = (identifier or "").strip()
        if not identifier or not password:
            raise AuthError("Antre idantifyan ak modpas ou.")
        if self.offline_override:
            raise OfflineError("Koneksyon entènèt obligatwa pou konekte.")
        self._clear_http_cookies()
        self._session_user = {}
        self._csrf_token = None
        self._csrf_at = 0.0

        token = self.fetch_csrf(force=True)
        form = {
            "csrf_token": token,
            "identifier": identifier,
            "password": password,
        }
        resp = self._send(
            "POST", "/auth/login",
            data=form,
            headers={"Accept": "text/html"},
            allow_redirects=False,
        )
        if getattr(resp, "status_code", 0) in (400, 419) and _looks_like_csrf_error(resp):
            token = self.fetch_csrf(force=True)
            form["csrf_token"] = token
            resp = self._send(
                "POST", "/auth/login",
                data=form,
                headers={"Accept": "text/html"},
                allow_redirects=False,
            )
        status = getattr(resp, "status_code", 0)
        if is_login_redirect(resp):
            self._clear_http_cookies()
            raise AuthError("Idantifyan oswa modpas pa kòrèk.")
        if status >= 400:
            self._clear_http_cookies()
            raise AuthError(_error_message(resp))
        if status not in (301, 302, 303, 307, 308):
            self._clear_http_cookies()
            raise AuthError("Koneksyon an pa abouti. Eseye ankò.")
        try:
            verified = self._verify_session()
        except OfflineError:
            self._clear_http_cookies()
            raise
        if not verified:
            self._clear_http_cookies()
            raise AuthError("Koneksyon an pa abouti. Eseye ankò.")

        previous = self.store.get_meta("last_user_identifier")
        if previous and previous != identifier:
            # Never let the previous account's offline cache/outbox leak into
            # the newly authenticated account.
            self.store.clear_private_state(purge_outbox=True)
        self.store.set_meta("last_user_identifier", identifier)
        user = {"identifier": identifier, "label": identifier}
        self._session_user = user
        self._persist_session(user=user)
        self.online = True
        return user

    def logout(self):
        """Explicit local sign-out; best-effort server revocation if online."""
        if (
            self.has_local_session()
            and not self.offline_override
            and self.online is not False
        ):
            try:
                self.http.get(
                    self._url("/auth/logout"),
                    headers={"Accept": "text/html"},
                    timeout=min(5.0, self.config.timeout),
                    allow_redirects=False,
                )
            except requests.RequestException:
                self.online = False
            except Exception:
                pass
        self._clear_http_cookies()
        self._csrf_token = None
        self._csrf_at = 0.0
        self.store.logout_clear()

    # -------------------------------------------------------------- GET cache
    def _from_cache(self, cache_key, required=True):
        snap = self.store.get_snapshot(cache_key)
        if snap is None:
            if required:
                raise OfflineError(
                    "Ou offline e pa gen done ki sove pou pati sa a."
                )
            return None
        return {
            "data": snap["payload"],
            "from_cache": True,
            "fetched_at": snap["fetched_at"],
            "cache_key": cache_key,
        }

    def get_json(self, path, params=None, *, cache_key=None, kind="generic",
                 allow_stale=True, timeout=None):
        """Online GET with JSON snapshot caching and offline fallback."""
        p = path_only(path)
        cacheable = not is_never_cache_get(p)
        if cache_key is None:
            suffix = ""
            if params:
                suffix = "?" + urlencode(sorted(params.items()))
            cache_key = "get:" + p + suffix

        if self.offline_override:
            if cacheable and allow_stale:
                return self._from_cache(cache_key)
            raise OfflineError("Aparèy la offline.")

        try:
            resp = self._send(
                "GET", path,
                params=params,
                headers={"Accept": "application/json"},
                timeout=timeout,
                allow_redirects=False,
            )
        except OfflineError:
            if cacheable and allow_stale:
                return self._from_cache(cache_key)
            raise

        self._maybe_persist(resp)
        if is_login_response(resp):
            self._handle_auth_lost()
            raise AuthRequired("Sesyon an ekspire. Tanpri konekte ankò.")
        status = getattr(resp, "status_code", 0)
        if status in (301, 302, 303, 307, 308):
            # Unexpected redirect (not the login page): do not cache it.
            if cacheable and allow_stale:
                cached = self._from_cache(cache_key, required=False)
                if cached is not None:
                    return cached
            raise ApiError("Redireksyon sèvè a pa sipòte.", status=status)
        if status >= 400:
            payload = _safe_json(resp)
            if cacheable and allow_stale and status in (502, 503, 504):
                cached = self._from_cache(cache_key, required=False)
                if cached is not None:
                    return cached
            raise ApiError(_error_message(resp, payload), status=status, payload=payload)
        data = _safe_json(resp)
        if data is None:
            raise ApiError("Repons sèvè a pa JSON.", status=status)
        if isinstance(data, dict) and data.get("success") is False:
            raise ApiError(_error_message(resp, data), status=status, payload=data)
        if cacheable:
            self.store.put_snapshot(cache_key, kind, data)
        return {
            "data": data,
            "from_cache": False,
            "fetched_at": time.time(),
            "cache_key": cache_key,
        }

    def get_html(self, path, params=None, timeout=None):
        """Fetch a server-rendered page (used only by the sync engine)."""
        resp = self._send(
            "GET", path,
            params=params,
            headers={"Accept": "text/html,application/xhtml+xml"},
            timeout=timeout,
            allow_redirects=True,
        )
        self._maybe_persist(resp)
        if is_login_response(resp) or "/auth/login" in _final_url(resp):
            self._handle_auth_lost()
            raise AuthRequired("Sesyon an ekspire. Tanpri konekte ankò.")
        status = getattr(resp, "status_code", 0)
        if status >= 400:
            raise ApiError(_error_message(resp), status=status)
        return _resp_text(resp)

    # -------------------------------------------------------------- mutations
    def _mutate_live(self, method, path, body, body_kind, headers, op_id=None,
                     attempt=0):
        token = self.fetch_csrf(force=(attempt > 0))
        send_headers = {"Accept": "application/json"}
        send_headers.update(headers or {})
        send_headers[CSRF_HEADER] = token
        if op_id:
            send_headers[OP_HEADER] = op_id
        kwargs = {}
        if body_kind == "json":
            kwargs["json"] = body if body is not None else {}
        elif body_kind == "form":
            kwargs["data"] = body if body is not None else {}
        elif body_kind != "none":
            raise NativeError("body_kind pa valab.")

        resp = self._send(
            method, path,
            headers=send_headers,
            allow_redirects=False,
            **kwargs,
        )
        self._maybe_persist(resp)
        if is_login_response(resp):
            self._handle_auth_lost()
            raise AuthRequired("Sesyon an ekspire. Tanpri konekte ankò.")
        if (
            attempt == 0
            and getattr(resp, "status_code", 0) in (400, 419)
            and _looks_like_csrf_error(resp)
        ):
            self._csrf_token = None
            self._csrf_at = 0.0
            return self._mutate_live(
                method, path, body, body_kind, headers, op_id=op_id, attempt=1
            )
        status = getattr(resp, "status_code", 0)
        payload = _safe_json(resp)
        if status >= 400:
            raise ApiError(_error_message(resp, payload), status=status, payload=payload)
        if isinstance(payload, dict) and payload.get("success") is False:
            raise ApiError(_error_message(resp, payload), status=status, payload=payload)
        return {
            "queued": False,
            "offline": False,
            "status": status,
            "data": payload if payload is not None else {},
            "op_id": op_id,
        }

    def _queue_item(self, method, path, body, body_kind, headers, description,
                    op_id):
        queued_headers = dict(headers or {})
        queued_headers.setdefault(AJAX_HEADER[0], AJAX_HEADER[1])
        item = self.store.enqueue(
            method, path,
            body=body,
            body_kind=body_kind,
            headers=queued_headers,
            description=description,
            op_id=op_id,
        )
        return {
            "queued": True,
            "offline": True,
            "op_id": item["op_id"],
            "outbox_id": item["id"],
            "pending": self.store.pending_count(),
            "data": {
                "queued": True,
                "offline": True,
                "message": "Sove offline - ap voye lè entènèt retounen.",
            },
        }

    def mutate(self, method, path, body=None, *, body_kind="json",
               headers=None, description="", allow_queue=True):
        """Send a mutation live, or queue it if (and only if) it is safe.

        Returns a dict with ``queued`` True/False.  Live-only calls raise
        :class:`LiveConnectionRequired` when offline and never touch the outbox.
        """
        method = (method or "").upper()
        if method not in ("POST", "PUT", "PATCH", "DELETE"):
            raise ValueError("mutate() only accepts POST/PUT/PATCH/DELETE")
        p = path_only(path)
        headers = dict(headers or {})

        if not is_queueable_mutation(method, p):
            if self.offline_override or self.online is False:
                raise LiveConnectionRequired(
                    "Aksyon sa a mande koneksyon entènèt epi li pa ka sove offline."
                )
            try:
                return self._mutate_live(
                    method, path, body, body_kind, headers, op_id=None
                )
            except AuthRequired:
                raise
            except OfflineError as exc:
                raise LiveConnectionRequired(
                    "Aksyon sa a mande koneksyon entènèt epi li pa ka sove offline."
                ) from exc

        # Queue-able mutation: attach AJAX so Flask returns JSON (cart add) and
        # a stable operation id so a retry after an ambiguous failure is
        # deduplicated by the server-side ledger.
        headers.setdefault(AJAX_HEADER[0], AJAX_HEADER[1])
        op_id = make_op_id()
        if self.offline_override or self.online is False:
            if not allow_queue:
                raise OfflineError("Ou offline.")
            return self._queue_item(
                method, path, body, body_kind, headers, description, op_id
            )
        try:
            result = self._mutate_live(
                method, path, body, body_kind, headers, op_id=op_id
            )
            self.online = True
            return result
        except OfflineError:
            if not allow_queue:
                raise
            return self._queue_item(
                method, path, body, body_kind, headers, description, op_id
            )

    def send_queued(self, item, csrf_token=None):
        """Send one stored outbox item with its idempotency id (no queueing)."""
        if self.offline_override:
            raise OfflineError("Aparèy la offline.")
        token = csrf_token or self.fetch_csrf()
        headers = dict(item.get("headers") or {})
        headers.setdefault(AJAX_HEADER[0], AJAX_HEADER[1])
        headers[CSRF_HEADER] = token
        headers[OP_HEADER] = item["op_id"]
        kwargs = {}
        kind = item.get("body_kind") or "none"
        if kind == "json":
            kwargs["json"] = item.get("body") if item.get("body") is not None else {}
        elif kind == "form":
            kwargs["data"] = item.get("body") if item.get("body") is not None else {}
        resp = self._send(
            item["method"], item["path"],
            headers=headers,
            allow_redirects=False,
            **kwargs,
        )
        self._maybe_persist(resp)
        return resp

    # -------------------------------------------------------------- helpers
    def check_room(self, code):
        """Check a Konferans room code (JSON, snapshot-cached per code)."""
        room_code = (code or "").strip().upper()
        if not ROOM_CODE_RE.match(room_code):
            raise NativeError("Antre yon kòd sal ki valab (2 a 32 karaktè).")
        cache_key = f"public/konferans/room/{room_code}"
        res = self.get_json(
            f"/konferans/check_room/{room_code}",
            cache_key=cache_key,
            kind="konferans_room",
        )
        recent = self.store.get_meta("konferans_recent") or []
        if not isinstance(recent, list):
            recent = []
        recent = [room_code] + [c for c in recent if c != room_code]
        self.store.set_meta("konferans_recent", recent[:8])
        return {
            "code": room_code,
            "result": res["data"],
            "from_cache": res["from_cache"],
            "fetched_at": res["fetched_at"],
        }
