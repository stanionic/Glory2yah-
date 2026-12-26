/*
 * Glory2YahPub — Offline-First Sync Layer
 * ----------------------------------------
 * Injected on every HTML page (see app/__init__.py -> register_error_handlers),
 * together with the service worker (`/sw.js`) which caches the app shell,
 * module pages and GET responses.
 *
 * What this file does:
 *   1. Keeps a last-known copy of same-origin GET API responses in IndexedDB,
 *      so module data (marketplace listings, cart, konferans lobby/room info,
 *      WiFi zone data, …) can still be read when the network is gone.
 *   2. When a mutating request (POST/PUT/PATCH/DELETE) fails because the device
 *      is offline, it is stored in an IndexedDB queue and a 202 "queued"
 *      response is returned to the caller, so module UIs keep working.
 *      Offline-safe HTML form POSTs are queued the same way.
 *   3. When the internet comes back (`online` event, polling, or the service
 *      worker's Background Sync wake-up), queued operations are replayed in
 *      order with the current CSRF token and a unique X-G2Y-Offline-Op header
 *      (server-side idempotency ledger prevents double execution), then the
 *      page refreshes with the updated server data.
 *   4. Shows a status pill: offline + pending count, syncing, or "updated".
 *
 * Money movements (payments, renewals, transfers, withdrawals, auth/OTP) are
 * never queued automatically — they require a live connection so a stale
 * balance can never be charged twice.
 */
(function () {
  'use strict';
  if (window.__g2yOfflineLoaded) return;
  window.__g2yOfflineLoaded = true;

  var DB_NAME = 'g2y_offline_db';
  var DB_VER = 1;
  var QUEUE_STORE = 'queue';
  var GET_STORE = 'get_cache';
  var OP_HEADER = 'X-G2Y-Offline-Op';
  var MAX_CACHE_ENTRIES = 80;
  var MAX_CACHE_BYTES = 400 * 1024;

  var origFetch = window.fetch ? window.fetch.bind(window) : null;
  if (!origFetch) return;

  // In-memory fallback if IndexedDB is unavailable (private mode, old browser).
  var memQueue = [];
  var memQueueSeq = 1;
  var memGetCache = new Map();
  var dbPromise = null;

  function isOffline() {
    return window.__g2yForceOffline === true || navigator.onLine === false;
  }

  // ───────────────────────── IndexedDB helpers ─────────────────────────
  function openDB() {
    if (dbPromise) return dbPromise;
    dbPromise = new Promise(function (resolve, reject) {
      if (!('indexedDB' in window)) return reject(new Error('no indexedDB'));
      var req;
      try { req = window.indexedDB.open(DB_NAME, DB_VER); } catch (e) { return reject(e); }
      req.onupgradeneeded = function () {
        var db = req.result;
        if (!db.objectStoreNames.contains(QUEUE_STORE)) {
          db.createObjectStore(QUEUE_STORE, { keyPath: 'id', autoIncrement: true });
        }
        if (!db.objectStoreNames.contains(GET_STORE)) {
          db.createObjectStore(GET_STORE, { keyPath: 'url' });
        }
      };
      req.onsuccess = function () { resolve(req.result); };
      req.onerror = function () { reject(req.error || new Error('idb open failed')); };
    }).catch(function (err) { dbPromise = null; throw err; });
    return dbPromise;
  }

  function idbRequest(storeName, mode, fn) {
    return openDB().then(function (db) {
      return new Promise(function (resolve, reject) {
        var tx = db.transaction(storeName, mode);
        var store = tx.objectStore(storeName);
        var result;
        try { result = fn(store); } catch (e) { reject(e); return; }
        tx.oncomplete = function () { resolve(result && 'result' in result ? result.result : result); };
        tx.onerror = function () { reject(tx.error || new Error('idb tx error')); };
        tx.onabort = function () { reject(tx.error || new Error('idb tx aborted')); };
      });
    });
  }

  function queueAll() {
    return idbRequest(QUEUE_STORE, 'readonly', function (s) { return s.getAll(); })
      .then(function (rows) { return (rows || []).sort(function (a, b) { return a.id - b.id; }); })
      .catch(function () { return memQueue.slice().sort(function (a, b) { return a.id - b.id; }); });
  }

  function queuePut(item) {
    return idbRequest(QUEUE_STORE, 'readwrite', function (s) { return s.add(item); })
      .then(function (id) { item.id = id; return item; })
      .catch(function () {
        item.id = memQueueSeq++;
        item.opId = item.opId || makeOpId();
        memQueue.push(item);
        return item;
      });
  }

  function queueDelete(id) {
    return idbRequest(QUEUE_STORE, 'readwrite', function (s) { return s.delete(id); })
      .catch(function () {
        memQueue = memQueue.filter(function (it) { return it.id !== id; });
      });
  }

  function cacheGet(url) {
    return idbRequest(GET_STORE, 'readonly', function (s) { return s.get(url); })
      .then(function (row) { return row || memGetCache.get(url) || null; })
      .catch(function () { return memGetCache.get(url) || null; });
  }

  function cachePut(row) {
    memGetCache.set(row.url, row);
    return idbRequest(GET_STORE, 'readwrite', function (s) { return s.put(row); })
      .catch(function () { return null; });
  }

  function cachePrune() {
    return idbRequest(GET_STORE, 'readonly', function (s) { return s.getAll(); })
      .then(function (rows) {
        rows = rows || [];
        if (rows.length <= MAX_CACHE_ENTRIES) return null;
        rows.sort(function (a, b) { return (a.ts || 0) - (b.ts || 0); });
        var drop = rows.slice(0, rows.length - MAX_CACHE_ENTRIES).map(function (r) { return r.url; });
        return idbRequest(GET_STORE, 'readwrite', function (s) {
          drop.forEach(function (u) { s.delete(u); });
        });
      })
      .catch(function () { return null; });
  }

  // ───────────────────────── Path policy ─────────────────────────
  function isNeverCacheGet(path) {
    return path.indexOf('/socket.io') === 0 ||
      path.indexOf('/auth/') === 0 ||
      path.indexOf('/admin') === 0 ||
      path.indexOf('/pwa/api') === 0 ||
      path === '/sw.js';
  }

  // Sensitive or non-idempotent mutations that must never be queued blind:
  // money movements, auth/OTP, session, admin.
  var MONEY_RE = /(^|\/)(pay|payment|payments|checkout|withdraw|withdrawals|transfer|transfers|renew|renewal|purchase|buy|subscribe|send|tip|donate)(\/|$)/i;
  function isNeverQueuePath(path) {
    if (MONEY_RE.test(path)) return true;
    return path.indexOf('/auth/') === 0 ||
      path.indexOf('/admin') === 0 ||
      path.indexOf('/socket.io') === 0 ||
      path.indexOf('/callmebot') === 0 ||
      path.indexOf('/otp') !== -1 ||
      path.indexOf('/verify') !== -1 ||
      path.indexOf('/session') !== -1;
  }

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta && meta.content ? meta.content : '';
  }

  function makeOpId() {
    var rand = '';
    try {
      var buf = new Uint8Array(9);
      (window.crypto || window.msCrypto).getRandomValues(buf);
      rand = Array.prototype.map.call(buf, function (b) { return ('0' + b.toString(16)).slice(-2); }).join('');
    } catch (e) {
      rand = Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
    }
    return 'op_' + Date.now().toString(36) + '_' + rand;
  }

  function jsonResponse(obj, status, extra) {
    var headers = new Headers({ 'Content-Type': 'application/json; charset=utf-8' });
    if (extra) Object.keys(extra).forEach(function (k) { headers.set(k, extra[k]); });
    return new Response(JSON.stringify(obj), { status: status || 200, headers: headers });
  }

  // ───────────────────────── GET snapshot cache ─────────────────────────
  function rememberGet(url, response) {
    try {
      if (!response || !response.ok) return;
      if (isNeverCacheGet(new URL(url).pathname)) return;
      var ct = response.headers.get('Content-Type') || '';
      if (!/json|text|javascript/i.test(ct)) return;
      if (response.headers.get('Set-Cookie')) return;
      var cc = (response.headers.get('Cache-Control') || '').toLowerCase();
      if (cc.indexOf('no-store') !== -1) return;
      response.clone().text().then(function (body) {
        if (typeof body !== 'string' || body.length > MAX_CACHE_BYTES) return;
        return cachePut({
          url: url,
          body: body,
          status: response.status || 200,
          contentType: ct || 'application/json',
          ts: Date.now()
        }).then(cachePrune);
      }).catch(function () {});
    } catch (e) { /* never break fetch */ }
  }

  function cachedResponse(row) {
    return new Response(row.body, {
      status: row.status || 200,
      headers: {
        'Content-Type': row.contentType || 'application/json',
        'X-G2Y-Offline-Cache': '1'
      }
    });
  }

  function getCached(url) {
    return cacheGet(url).then(function (row) { return row ? cachedResponse(row) : null; });
  }

  // ───────────────────────── Body serialization ─────────────────────────
  function readBodySpec(input, init) {
    var initBody = init && 'body' in init ? init.body : undefined;
    if (initBody === undefined && input && typeof Request !== 'undefined' && input instanceof Request) {
      if (input.method === 'GET' || input.method === 'HEAD') return Promise.resolve({ bodyType: 'none' });
      return input.clone().text().then(function (t) { return { bodyType: 'text', body: t }; })
        .catch(function () { return { bodyType: 'none' }; });
    }
    if (initBody === undefined || initBody === null) return Promise.resolve({ bodyType: 'none' });
    if (typeof initBody === 'string') return Promise.resolve({ bodyType: 'text', body: initBody });
    if (typeof URLSearchParams !== 'undefined' && initBody instanceof URLSearchParams) {
      return Promise.resolve({ bodyType: 'text', body: initBody.toString(), urlencoded: true });
    }
    if (typeof FormData !== 'undefined' && initBody instanceof FormData) {
      var entries = [];
      initBody.forEach(function (value, key) {
        if (typeof value === 'string') entries.push({ name: key, value: value });
        else entries.push({ name: key, blob: value, filename: value && value.name ? value.name : undefined });
      });
      return Promise.resolve({ bodyType: 'formdata', entries: entries });
    }
    if (typeof Blob !== 'undefined' && initBody instanceof Blob) {
      return initBody.text().then(function (t) { return { bodyType: 'text', body: t }; });
    }
    try {
      return Promise.resolve({ bodyType: 'text', body: JSON.stringify(initBody) });
    } catch (e) {
      return Promise.resolve({ bodyType: 'none' });
    }
  }

  function headersToList(headers) {
    var list = [];
    try {
      new Headers(headers || {}).forEach(function (value, key) { list.push([key, value]); });
    } catch (e) { /* ignore */ }
    return list;
  }

  function buildReplayBody(item) {
    if (!item || item.bodyType === 'none') return undefined;
    if (item.bodyType === 'formdata') {
      var fd = new FormData();
      (item.entries || []).forEach(function (entry) {
        try {
          if (entry.blob) {
            if (entry.filename) fd.append(entry.name, entry.blob, entry.filename);
            else fd.append(entry.name, entry.blob);
          } else {
            fd.append(entry.name, entry.value == null ? '' : String(entry.value));
          }
        } catch (e) { /* skip bad field */ }
      });
      return fd;
    }
    return item.body == null ? '' : item.body;
  }

  // ───────────────────────── Queueing ─────────────────────────
  function enqueueRequest(input, init, url, method) {
    return readBodySpec(input, init).then(function (spec) {
      var headers = headersToList((init && init.headers) || (input && input.headers) || {});
      // Ensure urlencoded bodies advertise the right content type.
      if (spec.urlencoded && !headers.some(function (h) { return h[0].toLowerCase() === 'content-type'; })) {
        headers.push(['Content-Type', 'application/x-www-form-urlencoded;charset=UTF-8']);
      }
      return queuePut({
        opId: makeOpId(),
        method: method,
        url: url.href,
        headers: headers,
        bodyType: spec.bodyType,
        body: spec.body,
        entries: spec.entries,
        ts: Date.now(),
        label: method + ' ' + url.pathname
      });
    }).then(function (item) {
      notifyQueue(item);
      return jsonResponse({
        success: true,
        queued: true,
        offline: true,
        pending: true,
        message: 'Sove offline — ap voye lè entènèt retounen.'
      }, 202, { 'X-G2Y-Queued': '1' });
    }).catch(function () {
      return jsonResponse({
        success: false, offline: true,
        error: 'Ou offline e aksyon an pa t ka sove sou aparèy la.'
      }, 503, { 'X-G2Y-Offline': '1' });
    });
  }

  function notifyQueue(item) {
    updateBar();
    try { window.dispatchEvent(new CustomEvent('g2y:offline-queued', { detail: item })); } catch (e) {}
    registerBackgroundSync();
    showToastMessage('Sove offline — ap voye lè entènèt retounen.', 'info');
  }

  function enqueueForm(url, formData) {
    var entries = [];
    formData.forEach(function (value, key) {
      if (typeof value === 'string') entries.push({ name: key, value: value });
      else entries.push({ name: key, blob: value, filename: value && value.name ? value.name : undefined });
    });
    return queuePut({
      opId: makeOpId(),
      method: 'POST',
      url: url.href,
      headers: [['Content-Type', 'multipart/form-data']],
      bodyType: 'formdata',
      entries: entries,
      ts: Date.now(),
      label: 'POST ' + url.pathname
    }).then(function (item) {
      notifyQueue(item);
      return item;
    });
  }

  function registerBackgroundSync() {
    try {
      if (navigator.serviceWorker && navigator.serviceWorker.ready) {
        navigator.serviceWorker.ready.then(function (reg) {
          if (reg.sync && reg.sync.register) reg.sync.register('g2y-offline-sync').catch(function () {});
          if (navigator.serviceWorker.controller) {
            navigator.serviceWorker.controller.postMessage({ type: 'G2Y_OFFLINE_QUEUED' });
          }
        }).catch(function () {});
      }
    } catch (e) {}
  }

  // ───────────────────────── Replay when online ─────────────────────────
  var flushing = false;
  var flushAgain = false;

  function flush(opts) {
    opts = opts || {};
    if (flushing) { flushAgain = true; return Promise.resolve({ skipped: true, busy: true }); }
    if (isOffline()) { updateBar(); return Promise.resolve({ skipped: true, offline: true }); }
    flushing = true;
    var synced = 0, discarded = 0, stopped = false;
    var errors = [];

    return queueAll().then(function (items) {
      if (!items.length) return null;
      setSyncing(true);
      var chain = Promise.resolve();
      items.forEach(function (item) {
        chain = chain.then(function () {
          if (stopped) return null;
          var headers = new Headers();
          (item.headers || []).forEach(function (pair) {
            try {
              var k = pair[0], v = pair[1];
              if (String(k).toLowerCase() === 'content-type' && item.bodyType === 'formdata') return;
              if (String(k).toLowerCase() === 'content-length') return;
              headers.set(k, v);
            } catch (e) {}
          });
          var fresh = csrfToken();
          if (fresh) headers.set('X-CSRFToken', fresh);
          headers.set(OP_HEADER, item.opId || makeOpId());
          headers.set('X-G2Y-Offline-Replay', '1');
          var reqInit = {
            method: item.method || 'POST',
            headers: headers,
            credentials: 'same-origin',
            cache: 'no-store'
          };
          var body = buildReplayBody(item);
          if (body !== undefined) reqInit.body = body;
          return origFetch(item.url, reqInit).then(function (resp) {
            if (resp.ok) {
              return queueDelete(item.id).then(function () {
                synced++;
                try { window.dispatchEvent(new CustomEvent('g2y:offline-item-synced', { detail: { item: item, status: resp.status } })); } catch (e) {}
              });
            }
            if (resp.status >= 500 || resp.status === 401 || resp.status === 403 ||
                resp.status === 408 || resp.status === 419 || resp.status === 429) {
              // Retry later once session/network is healthy again.
              stopped = true;
              errors.push({ url: item.url, status: resp.status });
              return null;
            }
            // Permanent validation error: drop so it doesn't block the queue forever.
            return queueDelete(item.id).then(function () {
              discarded++;
              errors.push({ url: item.url, status: resp.status });
            });
          }).catch(function () {
            // Network dropped again mid-sync: stop and keep the rest for later.
            stopped = true;
          });
        });
      });
      return chain;
    }).then(function () {
      flushing = false;
      setSyncing(false);
      var again = flushAgain;
      flushAgain = false;
      return queueAll().then(function (rest) {
        lastPending = rest.length;
        updateBar();
        if (synced > 0) {
          try {
            window.dispatchEvent(new CustomEvent('g2y:offline-synced', {
              detail: { synced: synced, discarded: discarded, remaining: rest.length, errors: errors }
            }));
          } catch (e) {}
          showToastMessage(synced + ' aksyon voye epi mizajou fèt ✓', 'success');
          if (opts.reload !== false) scheduleRefresh();
        } else if (discarded > 0) {
          showToastMessage(discarded + ' aksyon pa t ka aksepte pa sèvè a.', 'error');
        }
        if (again && !isOffline()) { setTimeout(function () { flush(opts); }, 250); }
        return { synced: synced, discarded: discarded, remaining: rest.length, errors: errors };
      });
    }).catch(function (err) {
      flushing = false;
      setSyncing(false);
      updateBar();
      return { synced: synced, discarded: discarded, error: String(err) };
    });
  }

  var refreshTimer = null;
  function scheduleRefresh() {
    if (refreshTimer) clearTimeout(refreshTimer);
    refreshTimer = setTimeout(function () {
      if (isOffline() || window.__g2yNoAutoReload) return;
      // Never reload an active conference room (would drop the call); listeners
      // can refresh in place via the g2y:offline-refresh event instead.
      if (location.pathname.indexOf('/konferans/room/') === 0) {
        try { window.dispatchEvent(new CustomEvent('g2y:offline-refresh')); } catch (e) {}
        return;
      }
      if (document.visibilityState === 'hidden') { window.__g2yRefreshPending = true; return; }
      location.reload();
    }, 900);
  }

  document.addEventListener('visibilitychange', function () {
    if (!document.hidden && !isOffline()) {
      if (window.__g2yRefreshPending) { window.__g2yRefreshPending = false; try { location.reload(); return; } catch (e) {} }
      queueAll().then(function (rows) { if (rows.length) flush(); });
    }
  });

  // ───────────────────────── Patched fetch ─────────────────────────
  // Capture the CSRF-guard-wrapped fetch installed in <head> so queued calls
  // still go through it (and we add a fresh token on replay below).
  origFetch = window.fetch.bind(window);

  window.fetch = function (input, init) {
    init = init || {};
    var req;
    try {
      req = (typeof Request !== 'undefined' && input instanceof Request) ? input : null;
      var rawUrl = req ? req.url : String(input);
      var url = new URL(rawUrl, location.href);
      var method = String(init.method || (req && req.method) || 'GET').toUpperCase();

      if (url.origin !== location.origin) return origFetch(input, init);
      if (url.pathname.indexOf('/socket.io') === 0) return origFetch(input, init);

      // ── GET: network first, IndexedDB snapshot fallback ──
      if (method === 'GET' || method === 'HEAD') {
        if (isNeverCacheGet(url.pathname)) return origFetch(input, init);
        if (isOffline()) {
          return cacheGet(url.href).then(function (row) {
            if (row) return cachedResponse(row);
            return origFetch(input, init).then(function (resp) {
              if (resp && resp.ok) rememberGet(url.href, resp.clone());
              return resp;
            }).catch(function () {
              return jsonResponse({ success: false, offline: true, error: 'Ou offline e done sa yo poko sove sou aparèy la.' }, 503, { 'X-G2Y-Offline': '1' });
            });
          });
        }
        return origFetch(input, init).then(function (resp) {
          if (resp && resp.ok) rememberGet(url.href, resp.clone());
          else if (resp && resp.status >= 500) {
            return cacheGet(url.href).then(function (row) { return row ? cachedResponse(row) : resp; });
          }
          return resp;
        }).catch(function () {
          return cacheGet(url.href).then(function (row) {
            if (row) return cachedResponse(row);
            return jsonResponse({ success: false, offline: true, error: 'Pa gen koneksyon.' }, 503, { 'X-G2Y-Offline': '1' });
          });
        });
      }

      // ── Mutations ──
      if (isNeverQueuePath(url.pathname)) return origFetch(input, init);

      if (isOffline()) {
        return enqueueRequest(input, init, url, method);
      }
      return origFetch(input, init).then(function (resp) {
        // A dead server/proxy answers 502/503/504 instead of rejecting the
        // promise; treat that as offline so the action is queued, not lost.
        if (resp && (resp.status === 502 || resp.status === 503 || resp.status === 504)) {
          return enqueueRequest(input, init, url, method);
        }
        return resp;
      }).catch(function (err) {
        if (init && init.signal && init.signal.aborted) throw err;
        return enqueueRequest(input, init, url, method);
      });
    } catch (e) {
      return origFetch(input, init);
    }
  };

  // ───────────────────────── Offline-safe HTML form POSTs ─────────────────────────
  document.addEventListener('submit', function (ev) {
    var form = ev.target;
    if (!form || !form.tagName || form.tagName !== 'FORM') return;
    var method = String(form.getAttribute('method') || 'GET').toUpperCase();
    if (method !== 'POST') return;
    var action;
    try { action = new URL(form.getAttribute('action') || location.href, location.href); } catch (e) { return; }
    if (action.origin !== location.origin) return;
    if (!isOffline()) return;

    ev.preventDefault();
    if (isNeverQueuePath(action.pathname)) {
      showToastMessage('Aksyon sa a bezwen entènèt pou l fèt.', 'error');
      return;
    }
    var submitter = ev.submitter || null;
    var fd;
    try {
      if (submitter && submitter.name) {
        fd = new FormData(form, submitter);
      } else if (submitter && submitter.type === 'submit' && submitter.value) {
        fd = new FormData(form);
        fd.append(submitter.name || 'submit', submitter.value);
      } else {
        fd = new FormData(form);
      }
    } catch (e) {
      fd = new FormData(form);
    }
    enqueueForm(action, fd).then(function () {
      var buttons = form.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]');
      buttons.forEach(function (b) { b.disabled = true; });
      try { window.dispatchEvent(new CustomEvent('g2y:offline-form-queued', { detail: { action: action.pathname } })); } catch (e) {}
    }).catch(function () {
      showToastMessage('Pa t ka sove fòm nan offline.', 'error');
    });
  }, true);

  // ───────────────────────── Status pill + toasts ─────────────────────────
  var bar = null, barText = null, barBtn = null, toastBox = null;
  var lastPending = 0;
  var syncing = false;
  var lastSyncedAt = 0;
  var barHideTimer = null;

  function ensureUI() {
    if (bar) return;
    if (!document.body) {
      document.addEventListener('DOMContentLoaded', ensureUI, { once: true });
      return;
    }
    var style = document.createElement('style');
    style.textContent = '' +
      '#g2yOfflineBar{position:fixed;left:50%;transform:translateX(-50%);bottom:88px;z-index:2147483000;display:none;align-items:center;gap:10px;' +
      'background:#111827;color:#fff;border-radius:999px;padding:8px 14px;font:600 13px/1.2 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;' +
      'box-shadow:0 8px 24px rgba(0,0,0,.35);max-width:calc(100vw - 24px);border:1px solid rgba(255,255,255,.15)}' +
      '#g2yOfflineBar.show{display:flex}' +
      '#g2yOfflineBar .dot{width:9px;height:9px;border-radius:50%;background:#f59e0b;flex:0 0 auto}' +
      '#g2yOfflineBar.offline .dot{background:#ef4444}#g2yOfflineBar.synced .dot{background:#22c55e}' +
      '#g2yOfflineBar.syncing .dot{background:#3b82f6;animation:g2yPulse 1s infinite alternate}' +
      '#g2yOfflineBar button{display:none;background:#fff;color:#111827;border:0;border-radius:999px;padding:5px 10px;font:700 12px system-ui,sans-serif;cursor:pointer}' +
      '#g2yOfflineBar button.show{display:inline-block}' +
      '@keyframes g2yPulse{from{opacity:.35}to{opacity:1}}' +
      '#g2yOfflineToasts{position:fixed;left:50%;transform:translateX(-50%);bottom:140px;z-index:2147483001;display:flex;flex-direction:column;gap:8px;align-items:center;pointer-events:none}' +
      '#g2yOfflineToasts .toast{background:#111827;color:#fff;padding:9px 14px;border-radius:10px;font:500 13px system-ui,sans-serif;box-shadow:0 6px 18px rgba(0,0,0,.3);max-width:90vw;text-align:center}' +
      '#g2yOfflineToasts .toast.error{background:#b91c1c}#g2yOfflineToasts .toast.success{background:#15803d}';
    (document.head || document.documentElement).appendChild(style);

    bar = document.createElement('div');
    bar.id = 'g2yOfflineBar';
    bar.setAttribute('role', 'status');
    bar.setAttribute('aria-live', 'polite');
    bar.innerHTML = '<span class="dot"></span><span id="g2yOfflineText"></span><button type="button" id="g2yOfflineSyncBtn">Sync kounye a</button>';
    document.body.appendChild(bar);
    barText = bar.querySelector('#g2yOfflineText');
    barBtn = bar.querySelector('#g2yOfflineSyncBtn');
    barBtn.addEventListener('click', function () { flush({ reload: true }); });

    toastBox = document.createElement('div');
    toastBox.id = 'g2yOfflineToasts';
    document.body.appendChild(toastBox);
  }

  function updateBar() {
    ensureUI();
    if (!bar) return;
    queueAll().then(function (rows) {
      lastPending = rows.length;
      if (barHideTimer) { clearTimeout(barHideTimer); barHideTimer = null; }
      bar.classList.remove('offline', 'syncing', 'synced');
      if (syncing) {
        bar.classList.add('show', 'syncing');
        barText.textContent = 'Ap synchroniser aksyon yo…';
        barBtn.classList.remove('show');
      } else if (isOffline()) {
        bar.classList.add('show', 'offline');
        barText.textContent = 'Ou offline' + (lastPending ? ' — ' + lastPending + ' aksyon an atant' : ' — ap eseye rekonekte…');
        barBtn.classList.remove('show');
      } else if (lastPending > 0) {
        bar.classList.add('show', 'syncing');
        barText.textContent = lastPending + ' aksyon an atant — ap voye yo…';
        barBtn.classList.add('show');
      } else if (lastSyncedAt && Date.now() - lastSyncedAt < 6000) {
        bar.classList.add('show', 'synced');
        barText.textContent = 'Mizajou fèt ✓';
        barBtn.classList.remove('show');
        barHideTimer = setTimeout(function () { if (!isOffline()) bar.classList.remove('show'); }, 5000);
      } else {
        bar.classList.remove('show');
        barBtn.classList.remove('show');
      }
    });
  }

  function setSyncing(v) {
    syncing = !!v;
    if (!v && lastSyncedAt === 0) lastSyncedAt = 0;
    updateBar();
  }

  function showToastMessage(text, kind) {
    ensureUI();
    if (!toastBox || !text) return;
    var el = document.createElement('div');
    el.className = 'toast ' + (kind || 'info');
    el.textContent = text;
    toastBox.appendChild(el);
    setTimeout(function () { try { el.remove(); } catch (e) {} }, 3800);
  }

  // ───────────────────────── Lifecycle events ─────────────────────────
  window.addEventListener('online', function () {
    updateBar();
    // Give the interface a moment to settle, then replay the queue and refresh.
    setTimeout(function () { flush({ reload: true }); }, 350);
  });
  window.addEventListener('offline', function () {
    updateBar();
    showToastMessage('Ou offline — modil yo ap kontinye mache ak done ki sove yo.', 'info');
  });

  if (navigator.serviceWorker && navigator.serviceWorker.addEventListener) {
    navigator.serviceWorker.addEventListener('message', function (ev) {
      if (!ev.data) return;
      if (ev.data.type === 'G2Y_SYNC_OFFLINE' || ev.data.type === 'G2Y_SW_ACTIVATED') {
        updateBar();
        if (ev.data.type === 'G2Y_SYNC_OFFLINE') flush({ reload: true });
      }
    });
  }

  // Safety net: some browsers/proxies do not fire `online` reliably; poll gently.
  setInterval(function () {
    if (isOffline()) { updateBar(); return; }
    queueAll().then(function (rows) {
      if (rows.length && !flushing && !syncing) flush({ reload: true });
    });
  }, 12000);

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', updateBar, { once: true });
  } else {
    updateBar();
  }

  // Mark sync-success time when a flush succeeded with synced > 0.
  window.addEventListener('g2y:offline-synced', function () {
    lastSyncedAt = Date.now();
    updateBar();
  });

  // Public API (used by modules/tests/QA).
  window.G2YOffline = {
    isOffline: isOffline,
    pendingCount: function () { return queueAll().then(function (r) { return r.length; }); },
    flush: flush,
    enqueueForm: enqueueForm,
    refreshStatus: updateBar,
    simulateOffline: function (flag) {
      window.__g2yForceOffline = !!flag;
      try {
        window.dispatchEvent(new Event(flag ? 'offline' : 'online'));
      } catch (e) {
        if (flag) updateBar(); else flush({ reload: true });
      }
      if (!flag) setTimeout(function () { flush({ reload: true }); }, 100);
    }
  };
})();
