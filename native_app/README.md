# Glory2Yah Native (Kivy) — Hybrid Offline-First Client

The native app is a **Kivy client for the existing Flask server**. It does not
replace Flask and never touches the Flask instance database:

| Layer | Role |
| --- | --- |
| **Flask** (`app/`, `static/`, templates) | Source of truth: auth/OTP, CSRF, database, business rules, wallet/ledger, idempotent replay ledger (`X-G2Y-Offline-Op`), REST + HTML endpoints. |
| **Kivy** (`native_app/`) | Native UI that opens offline, renders device-cached snapshots, queues a small allow-list of safe actions, and syncs through the same Flask endpoints when online. |

## Quick start (desktop)

From the repository root:

```powershell
.venv\Scripts\python.exe -m pip install -r native_app\requirements-native.txt
.venv\Scripts\python.exe native_app\main.py
```

On Windows the entry point selects Kivy's bundled ANGLE backend
(`KIVY_GL_BACKEND=angle_sdl2`) unless you set another one. If the default data
directory is not writable, set `G2Y_NATIVE_DATA_DIR` to a folder.

The app uses only core Kivy widgets (no KivyMD dependency) and displays the
interface in Haitian Creole like the web app.

## What works offline

Snapshots cached in the device SQLite store (`<data_dir>/native_offline.sqlite3`):

| Cache key | Source endpoint |
| --- | --- |
| `public/feed` | `GET /api/feed` |
| `public/mache/all/recent` | `GET /mache/api/products` |
| `public/konferans/showcase` | `GET /konferans/` (parsed media tiles) |
| `public/konferans/room/<CODE>` | `GET /konferans/check_room/<CODE>` |
| `private/wallet/balance` | `GET /api/gkach/balance` |
| `private/wallet/summary` | `GET /gkach/api/summary` |
| `private/notifications` | `GET /api/notifications` |
| `private/cart/count` | `GET /cart/api/count` |
| `private/wifi/purchases` | `GET /wifi/customer/purchases` |
| `private/wifi/vendor` | `GET /wifi/vendor/dashboard` + `/wifi/vendor/packages` (403/404 → skipped and stale data removed) |
| `private/mennen/trips` | `GET /mennenm/my-trips` (parsed trip cards) |

Screens: Connexion (Login), Akèy (Feed), Mache (Marketplace + cart), Bous
(Wallet), Konferans (room verify + media showcase), Plis (More/account),
Wi-Fi Zone, Mennen M, Notifications, Ke offline (Outbox).

## Offline write policy (outbox)

Only these **POST** endpoints may be queued while offline (mirrors and is
stricter than `static/js/g2y-offline.js`):

- `POST /cart/add/<ad_id>`
- `POST /cart/update/<item>`
- `POST /cart/remove/<item>`
- `POST /api/notifications/<id>/read`
- `POST /api/notifications/read-all`
- `POST /api/ads/<ad_id>/like`

Rules:

- Queued actions are stored in the device SQLite outbox with a stable
  `X-G2Y-Offline-Op` idempotency id and replayed **in order** with a fresh
  CSRF token. The Flask ledger deduplicates retries (`X-G2Y-Offline-Replay:
  duplicate`), including the ambiguous case where the server committed but the
  response never arrived.
- Transient responses (`408`, `425`, `429`, `5xx`, network loss) keep the item
  `pending` and stop the replay so later actions never overtake it.
- Business refusals (`success: false`, `4xx` other than auth) mark the item
  `failed`; they are never retried automatically (the user can retry or
  discard from Ke offline).
- Session loss (`401` or redirect to `/auth/login`) clears the session and
  keeps the outbox for the same user's next login.
- **Never queued, never cached as private GET:** login/OTP/verification,
  session, admin, `/socket.io`, `/pwa/api`, and every money movement
  (pay, payment, checkout, withdraw, transfer, renew, purchase, buy,
  subscribe, send, tip, donate). Offline attempts raise
  `LiveConnectionRequired`; on network failure they fail instead of queuing.
- **Passwords and OTP codes are never stored.** Only the Flask session cookie
  and non-secret display label are kept in the device store.
- Logout clears session, private snapshots, and the whole outbox (public
  cache stays). Logging in as a different identifier also purges the previous
  account's private snapshots and outbox; the same identifier keeps its
  pending actions.

## Connectivity and sync engine

`SyncEngine` runs from a daemon thread (`probe_interval`, default 8 s):

1. `GET /health` probe.
2. On offline → online transition, when `sync_interval` elapsed (default 20 s),
   or when pending outbox items exist after the retry gap: replay outbox,
   refresh public snapshots, then refresh private snapshots if a local session
   exists.
3. UI polls `engine.status()` every 0.6 s and re-renders the current screen
   when `data_version` changes. Manual **Sync** button and `on_resume` trigger
   an immediate sync.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `G2Y_NATIVE_SERVER_URL` (or `G2Y_SERVER_URL`) | `https://www.glory2yah.net` | Flask backend origin (HTTPS) |
| `G2Y_NATIVE_DATA_DIR` | Platform app-data folder (on Android: app private files dir) | Device-local SQLite store |
| `G2Y_NATIVE_TIMEOUT` | `12` | HTTP timeout (s) |
| `G2Y_NATIVE_PROBE_TIMEOUT` | `5` | `/health` probe timeout (s) |
| `G2Y_NATIVE_PROBE_INTERVAL` | `8` | Worker probe period (s) |
| `G2Y_NATIVE_SYNC_INTERVAL` | `20` | Full snapshot refresh period (s) |
| `G2Y_NATIVE_PAGE_SIZE` | `20` | Feed/notifications page size (5–50) |
| `G2Y_NATIVE_HEADLESS` | unset | Set to run without starting the worker (used by tests) |

The device database (`native_offline.sqlite3`, WAL mode, best-effort `0600`
permissions) is owned by the Kivy app only. It is unrelated to
`instance/glory2yahpub_dev.db`.

## Android build (Buildozer)

`native_app/buildozer.spec` packages `main.py` + `g2y_native/` with core Kivy,
requests and certifi, and INTERNET/ACCESS_NETWORK_STATE permissions. Build on
Linux/WSL (or a Buildozer container) with Android SDK/NDK installed:

```bash
cd native_app
pip install buildozer cython
buildozer -v android debug
# APK is produced in native_app/bin/
```

The default server is the production HTTPS site, so a stock build talks to
`https://www.glory2yah.net`. For a self-hosted server, set
`G2Y_NATIVE_SERVER_URL` in the launch environment.

Build artefacts (`.buildozer/`, `bin/`, `*.apk`, `*.aab`) and device data are
ignored by git.

## Tests

All tests use an in-memory Flask look-alike backend and never touch the
network, production data, or send real OTP/WhatsApp messages.

```powershell
# Core client tests (policy, parsers, store, API, sync engine)
.venv\Scripts\python.exe -X utf8 -m pytest native_app\tests --ignore=native_app\tests\test_ui_smoke.py -q

# Headless Kivy UI tests (builds every screen + per-page interactions)
$env:KIVY_NO_ARGS='1'; $env:KIVY_WINDOW='sdl2'; $env:KIVY_GL_BACKEND='mock'; $env:G2Y_NATIVE_HEADLESS='1'
.venv\Scripts\python.exe -X utf8 -m pytest native_app\tests\test_ui_smoke.py -q
```

Run the full native suite at once with:

```powershell
$env:KIVY_NO_ARGS='1'; $env:KIVY_WINDOW='sdl2'; $env:KIVY_GL_BACKEND='mock'; $env:G2Y_NATIVE_HEADLESS='1'
.venv\Scripts\python.exe -X utf8 -m pytest native_app\tests -q
```
