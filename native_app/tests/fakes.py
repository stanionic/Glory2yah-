"""In-memory Flask look-alike backend and fake requests session for tests.

No real network is ever touched.  The backend mimics the parts of the Flask
server the native client relies on: session-cookie auth, Flask-WTF CSRF checks,
the ``X-G2Y-Offline-Op`` replay ledger and JSON/HTML endpoints.
"""
import json
from urllib.parse import urlparse

import requests
from requests.cookies import RequestsCookieJar, create_cookie


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=None, headers=None,
                 final_url=None):
        self.status_code = status_code
        self.headers = dict(headers or {})
        self._json = json_data
        self._text = text
        self.url = final_url or ""
        self.history = []

    def json(self):
        if self._json is None:
            raise ValueError("no json in response")
        return self._json

    @property
    def text(self):
        if self._text is not None:
            return self._text
        if self._json is not None:
            return json.dumps(self._json)
        return ""


def json_route(data=None, status=200, headers=None):
    payload = data if data is not None else {"success": True}

    def handler(backend, ctx):
        return FakeResponse(status, json_data=payload, headers=headers)

    return handler


def text_route(text, status=200, headers=None):
    def handler(backend, ctx):
        return FakeResponse(status, text=text, headers=headers)

    return handler


class FakeBackend:
    def __init__(self):
        self.offline = False
        self.healthy = True
        self.users = {"alice": "secret", "bob": "hunter2"}
        self.session_id = "sess-alice"
        self.valid_csrf = set()
        self._csrf_seq = 0
        self.cart_count = 0
        self.cart_add_calls = 0
        self.ledger = {}
        self.log = []
        self.routes = {}
        self.reject_next_csrf = False
        self.drop_next_cart_response = False
        self.csrf_in_hidden_input = False
        self.logout_clears_cookie = True

    # ------------------------------------------------------------ helpers
    def _issue_csrf(self):
        self._csrf_seq += 1
        token = f"csrf-{self._csrf_seq}"
        self.valid_csrf.add(token)
        return token

    def _rotate_csrf(self):
        self.valid_csrf.clear()
        return self._issue_csrf()

    def _has_session(self, headers):
        cookie = (headers or {}).get("Cookie", "")
        parts = [p.strip() for p in cookie.split(";")]
        return f"session={self.session_id}" in parts

    def _csrf_ok(self, headers, form):
        header_token = (headers or {}).get("X-CSRFToken")
        if header_token and header_token in self.valid_csrf:
            return True
        form_token = (form or {}).get("csrf_token") if isinstance(form, dict) else None
        return bool(form_token and form_token in self.valid_csrf)

    def _login_page(self):
        token = self._issue_csrf()
        if self.csrf_in_hidden_input:
            html = (
                "<html><body><form method='post'>"
                f"<input type='hidden' name='csrf_token' value='{token}'>"
                "</form></body></html>"
            )
        else:
            html = (
                "<html><head>"
                f'<meta name="csrf-token" content="{token}">'
                "</head><body>login</body></html>"
            )
        return FakeResponse(200, text=html, headers={"Content-Type": "text/html"})

    # -------------------------------------------------------------- handle
    def handle(self, method, path, params=None, json_body=None, data=None,
               headers=None):
        headers = headers or {}
        data = data if isinstance(data, dict) else {}
        self.log.append({
            "method": method,
            "path": path,
            "params": params,
            "json": json_body,
            "data": data,
            "headers": dict(headers),
        })
        if self.offline:
            raise requests.ConnectionError("backend offline")

        # Explicit test routes win over the built-in Flask look-alike routes.
        explicit = self.routes.get((method, path))
        if explicit is not None:
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                if self.reject_next_csrf:
                    self.reject_next_csrf = False
                    self._rotate_csrf()
                    return FakeResponse(400, text="CSRF token expired")
                if not self._csrf_ok(headers, data):
                    return FakeResponse(
                        400, text="CSRF token missing or incorrect",
                        headers={"Content-Type": "text/html"},
                    )
            return self._invoke(explicit, path, params, json_body, data, headers)

        if method == "GET" and path == "/health":
            if self.healthy:
                return FakeResponse(200, json_data={
                    "status": "healthy", "database": True,
                })
            return FakeResponse(503, json_data={"status": "unhealthy"})

        if method == "GET" and path in ("/auth/login", "/"):
            return self._login_page()

        if method == "POST" and path == "/auth/login":
            return self._handle_login(data)

        if method == "GET" and path == "/auth/logout":
            return FakeResponse(302, headers={"Location": "/auth/login"})

        if method == "GET" and path == "/cart/api/count":
            if not self._has_session(headers):
                return FakeResponse(302, headers={"Location": "/auth/login"})
            return FakeResponse(200, json_data={"count": self.cart_count})

        if method == "POST" and path.startswith("/cart/add/"):
            return self._handle_cart_add(path, json_body, data, headers)

        if method in ("POST", "PUT", "PATCH", "DELETE"):
            if self.reject_next_csrf:
                self.reject_next_csrf = False
                self._rotate_csrf()
                return FakeResponse(400, text="CSRF token expired")
            if not self._csrf_ok(headers, data):
                return FakeResponse(
                    400, text="CSRF token missing or incorrect",
                    headers={"Content-Type": "text/html"},
                )

        return FakeResponse(404, json_data={"error": "not found"})

    def _invoke(self, handler, path, params, json_body, data, headers):
        if callable(handler):
            return handler(self, {
                "params": params or {},
                "json": json_body,
                "data": data,
                "headers": headers,
                "path": path,
            })
        return handler

    def _handle_login(self, data):
        if self.reject_next_csrf:
            self.reject_next_csrf = False
            self._rotate_csrf()
            return FakeResponse(400, text="CSRF token expired",
                                headers={"Content-Type": "text/html"})
        if not self._csrf_ok({}, data):
            return FakeResponse(
                400, text="CSRF token missing or incorrect",
                headers={"Content-Type": "text/html"},
            )
        identifier = data.get("identifier")
        password = data.get("password")
        if identifier in self.users and self.users[identifier] == password:
            self.session_id = f"sess-{identifier}"
            return FakeResponse(
                302,
                headers={
                    "Location": "/",
                    "Set-Cookie": f"session={self.session_id}; Path=/; HttpOnly",
                },
            )
        return FakeResponse(302, headers={"Location": "/auth/login?error=1"})

    def _handle_cart_add(self, path, json_body, data, headers):
        if not self._has_session(headers):
            return FakeResponse(302, headers={"Location": "/auth/login"})
        if self.reject_next_csrf:
            self.reject_next_csrf = False
            self._rotate_csrf()
            return FakeResponse(400, json_data={"error": "CSRF token expired"})
        if not self._csrf_ok(headers, data):
            return FakeResponse(
                400, text="CSRF token missing or incorrect",
                headers={"Content-Type": "text/html"},
            )
        op_id = headers.get("X-G2Y-Offline-Op")
        if op_id and op_id in self.ledger:
            original = self.ledger[op_id]
            replay_headers = dict(original.headers)
            replay_headers["X-G2Y-Offline-Replay"] = "duplicate"
            return FakeResponse(
                original.status_code,
                json_data=original._json,
                headers=replay_headers,
            )
        self.cart_add_calls += 1
        self.cart_count += 1
        body = json_body if json_body is not None else data
        quantity = 1
        if isinstance(body, dict):
            try:
                quantity = int(body.get("quantity", 1) or 1)
            except (TypeError, ValueError):
                quantity = 1
        resp = FakeResponse(200, json_data={
            "success": True,
            "count": self.cart_count,
            "path": path,
            "quantity": quantity,
        })
        if op_id:
            self.ledger[op_id] = resp
        if self.drop_next_cart_response:
            self.drop_next_cart_response = False
            raise requests.ConnectionError("connection reset after commit")
        return resp

    # ---------------------------------------------------------------- utils
    def calls(self, method=None, path=None):
        out = []
        for entry in self.log:
            if method is not None and entry["method"] != method:
                continue
            if path is not None and entry["path"] != path:
                continue
            out.append(entry)
        return out


class FakeSession:
    """Minimal ``requests.Session`` stand-in used by ``G2YClient``."""

    def __init__(self, backend):
        self.backend = backend
        self.cookies = RequestsCookieJar()
        self.headers = {}
        self.closed = False

    def request(self, method, url, params=None, json=None, data=None,
                headers=None, timeout=None, allow_redirects=True, **kwargs):
        method = (method or "GET").upper()
        parsed = urlparse(url)
        path = parsed.path or "/"
        send_headers = dict(self.headers)
        send_headers.update(headers or {})
        cookie_header = "; ".join(
            f"{c.name}={c.value}" for c in self.cookies
        )
        if cookie_header:
            send_headers.setdefault("Cookie", cookie_header)
        resp = self.backend.handle(
            method, path,
            params=params, json_body=json, data=data, headers=send_headers,
        )
        if not resp.url:
            resp.url = url
        set_cookie = resp.headers.get("Set-Cookie")
        if set_cookie:
            pair = set_cookie.split(";", 1)[0]
            name, _, value = pair.partition("=")
            cookie = create_cookie(
                name.strip(), value.strip(),
                domain=parsed.hostname or "testserver", path="/",
            )
            self.cookies.set_cookie(cookie)
        if method == "GET" and path == "/auth/logout" and self.backend.logout_clears_cookie:
            self.cookies.clear()
        return resp

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def close(self):
        self.closed = True
