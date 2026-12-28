"""Offline-first PWA: service worker, injected sync layer, idempotent replay."""
import os
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'offline-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = False
    a.config['TESTING'] = True
    prev = limiter.enabled
    limiter.enabled = False

    calls = []

    @a.route('/_offline_test_op', methods=['POST'])
    def _offline_test_op():
        from flask import jsonify
        calls.append(1)
        return jsonify({'success': True, 'count': len(calls)})

    a._offline_test_calls = calls
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


def test_service_worker_is_offline_first_v5(app):
    c = app.test_client()
    r = c.get('/sw.js')
    assert r.status_code == 200
    js = r.get_data(as_text=True)
    assert 'glory2yahpub-v5' in js
    assert '/static/js/g2y-offline.js' in js
    assert '/static/js/install.js?v=5' in js
    assert 'isApiGet' in js and 'API_CACHE' in js
    assert "addEventListener('sync'" in js
    # Live Socket.IO transport must never be cached.
    assert "'/socket.io'" in js
    # Scripts/CSS are network-first so a deploy is not hidden by a stale cache.
    assert 'networkFirstWithCache(request, STATIC_CACHE, true)' in js


def test_offline_layer_script_served_and_injected_on_pages(app):
    c = app.test_client()
    script = c.get('/static/js/g2y-offline.js')
    assert script.status_code == 200
    body = script.get_data(as_text=True)
    assert 'G2YOffline' in body
    assert 'X-G2Y-Offline-Op' in body
    assert 'indexedDB' in body
    assert 'X-G2Y-Offline-Replay' in body

    page = c.get('/pwa/offline')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert '/static/js/g2y-offline.js' in html
    assert 'Marketplace' in html and '/konferans/' in html and '/wifi/' in html
    csp = page.headers.get('Content-Security-Policy', '')
    assert "script-src 'self'" in csp


def test_offline_operation_table_exists(app):
    from sqlalchemy import inspect
    with app.app_context():
        tables = inspect(db.engine).get_table_names()
    assert 'g2y_offline_operations' in tables


def test_replayed_operation_executes_once_with_same_response(app):
    c = app.test_client()
    op = 'op_' + uuid.uuid4().hex
    r1 = c.post('/_offline_test_op', json={'x': 1}, headers={'X-G2Y-Offline-Op': op})
    r2 = c.post('/_offline_test_op', json={'x': 1}, headers={'X-G2Y-Offline-Op': op})
    assert r1.status_code == 200 and r1.get_json() == {'success': True, 'count': 1}
    assert r2.status_code == 200 and r2.get_json() == {'success': True, 'count': 1}
    assert r2.headers.get('X-G2Y-Offline-Replay') == 'duplicate'
    assert len(app._offline_test_calls) == 1

    # A different operation id is a genuine new action.
    r3 = c.post('/_offline_test_op', json={'x': 2}, headers={'X-G2Y-Offline-Op': 'op_' + uuid.uuid4().hex})
    assert r3.get_json() == {'success': True, 'count': 2}
    assert len(app._offline_test_calls) == 2


def test_malformed_operation_id_is_ignored_for_dedup(app):
    c = app.test_client()
    r1 = c.post('/_offline_test_op', headers={'X-G2Y-Offline-Op': 'bad id!'})
    r2 = c.post('/_offline_test_op', headers={'X-G2Y-Offline-Op': 'bad id!'})
    assert r1.get_json()['count'] == 1
    assert r2.get_json()['count'] == 2
