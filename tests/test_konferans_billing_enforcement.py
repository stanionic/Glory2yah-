"""The 45-free-minutes rule is enforced by the SERVER, not by a browser heartbeat."""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'konf-billing-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db
from app.models.konferans import KonferansRoom, KonferansSubscription
from app.models.user import User
import konferans.routes as kr


@pytest.fixture()
def app():
    a = create_app('testing')
    yield a
    kr.active_rooms.clear()
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _room(minutes_ago, subscribed=False):
    u = User(whatsapp='+5094' + str(uuid.uuid4().int)[:7], pseudo='o' + uuid.uuid4().hex[:10], name='O',
             auth_provider='whatsapp', is_active=True)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    if subscribed:
        now = datetime.utcnow()
        db.session.add(KonferansSubscription(user_id=u.id, status='ACTIVE', monthly_price_gkach=500,
                                             trial_start=now, trial_end=now,
                                             subscription_start=now, expiration=now + timedelta(days=20)))
    rid = 'room-' + uuid.uuid4().hex[:12]
    db.session.add(KonferansRoom(room_id=rid, room_code=uuid.uuid4().hex[:8], room_name='Culte',
                                 creator_name='O', user_id=u.id, creator_whatsapp=u.whatsapp,
                                 started_at=datetime.utcnow() - timedelta(minutes=minutes_ago), free_minutes=45))
    db.session.commit()
    kr.active_rooms[rid] = {'participants': [], 'is_recording': True, 'billing_locked': False}  # stale: never pinged
    return rid


def test_lock_is_recomputed_from_the_db_not_from_a_stale_cache(app):
    with app.app_context():
        overdue = _room(60)
        assert kr._billing_locked_for(overdue) is True          # past 45 min, no plan, owner never pinged
        assert kr.active_rooms[overdue]['billing_locked'] is True
        assert kr._billing_locked_for(_room(10)) is False        # still inside the free window
        assert kr._billing_locked_for(_room(300, subscribed=True)) is False   # entitled owner


def test_server_watcher_locks_overdue_rooms_without_any_client_ping(app, monkeypatch):
    stops = []
    monkeypatch.setattr(kr, '_stop_stream_session', lambda room_id, reason='manual': stops.append((room_id, reason)))
    with app.app_context():
        overdue, fresh, paid = _room(60), _room(10), _room(300, subscribed=True)
        assert kr.enforce_billing_once() == 1
        assert kr.active_rooms[overdue]['billing_locked'] is True
        assert kr.active_rooms[overdue]['is_recording'] is False      # recording stopped by the server
        assert stops == [(overdue, 'billing')]                         # relay torn down
        assert kr.active_rooms[fresh]['billing_locked'] is False
        assert kr.active_rooms[paid]['billing_locked'] is False
        assert kr.enforce_billing_once() == 1 and stops == [(overdue, 'billing')]   # no repeated teardown


def test_watcher_is_not_started_under_testing(app):
    assert kr.start_billing_watcher(app) is False
