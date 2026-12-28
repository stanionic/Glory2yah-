"""Focused regressions for small KONFERANS / WIFI audit fixes.

One module-scoped app (booting a Flask app is slow) covers:
  * the KONFERANS homepage no longer showcases expired or soft-deleted recordings;
  * two recordings uploaded in the same second get distinct filenames;
  * WIFI portal free_package_id rejects non-integer values (incl. bool) and
    voucher generation rejects a non-string label instead of crashing.
"""
import base64
import io
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'audit-micro-tests-secret')
os.environ.setdefault('WTF_CSRF_ENABLED', 'False')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db
from app.models.konferans import KonferansRecording, KonferansRoom
from app.models.user import User
from app.wifi import vendor_service as vs
from app.wifi import voucher_service as vsv
from app.wifi.models import GATEWAY_ENROLLED, WifiGateway, WifiPackage


@pytest.fixture(scope='module')
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = False
    yield a
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _user():
    u = User(whatsapp='+5094' + str(uuid.uuid4().int)[:7],
             pseudo='z' + uuid.uuid4().hex[:10], name='Audit User',
             auth_provider='whatsapp', is_active=True)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    return u


def _client(app, user_id):
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(user_id)
        s['_fresh'] = True
    return c


def test_konferans_home_hides_expired_and_deleted_recordings(app):
    suffix = uuid.uuid4().hex[:10]
    now = datetime.utcnow()
    with app.app_context():
        rows = {
            'active': KonferansRecording(
                room_id='room-' + suffix, filename='active_' + suffix + '.webm',
                file_path='static/recordings/active.webm', title='LIVE_' + suffix,
                expires_at=now + timedelta(days=2)),
            'expired': KonferansRecording(
                room_id='room-' + suffix, filename='expired_' + suffix + '.webm',
                file_path='static/recordings/expired.webm', title='EXPIRED_' + suffix,
                expires_at=now - timedelta(hours=1)),
            'deleted': KonferansRecording(
                room_id='room-' + suffix, filename='deleted_' + suffix + '.webm',
                file_path='static/recordings/deleted.webm', title='DELETED_' + suffix,
                expires_at=now + timedelta(days=2), deleted_at=now),
        }
        db.session.add_all(rows.values())
        db.session.commit()

    html = app.test_client().get('/konferans/').get_data(as_text=True)
    assert 'LIVE_' + suffix in html
    assert 'EXPIRED_' + suffix not in html
    assert 'DELETED_' + suffix not in html


def test_konferans_same_second_recording_uploads_do_not_overwrite(app, tmp_path, monkeypatch):
    with app.app_context():
        owner = _user()
        room = KonferansRoom(
            room_id='rec-' + uuid.uuid4().hex[:10],
            room_code=uuid.uuid4().hex[:8].upper(),
            room_name='Recording Room', creator_name='Audit User',
            user_id=owner.id, access_mode='open', is_active=True,
        )
        db.session.add(room)
        db.session.commit()
        owner_id, room_id = owner.id, room.room_id

    monkeypatch.chdir(tmp_path)
    c = _client(app, owner_id)
    filenames = []
    for _ in range(2):
        r = c.post(
            '/konferans/upload_recording/' + room_id,
            data={'recording': (io.BytesIO(b'fake-video-bytes'), 'clip.webm'),
                  'title': 'Clip'},
            content_type='multipart/form-data')
        assert r.status_code == 200, r.get_json()
        body = r.get_json()
        assert body['success'] is True
        filenames.append(body['filename'])
    assert len(set(filenames)) == 2
    for fn in filenames:
        assert (tmp_path / 'static' / 'recordings' / fn).is_file()

    with app.app_context():
        for rec in KonferansRecording.query.filter_by(room_id=room_id).all():
            db.session.delete(rec)
        db.session.commit()


def test_wifi_portal_free_package_and_voucher_label_validation(app):
    with app.app_context():
        owner = _user()
        vendor = vs.register_vendor(owner, 'Audit Shop')
        if vendor.status != 'active':
            vs.activate_vendor(vendor, actor_user_id=owner.id)
            db.session.commit()

        for bad in ('1', True, 1.5, [1], {'id': 1}):
            with pytest.raises(vsv.VoucherError):
                vsv.update_portal(vendor, {'free_package_id': bad}, actor_user_id=owner.id)
        db.session.rollback()

        free_pkg = vsv.create_package(
            vendor, {'name': 'Free Audit', 'price_gkach': 0, 'duration_minutes': 15},
            actor_user_id=owner.id)
        cfg = vsv.update_portal(
            vendor, {'free_access_enabled': True, 'free_package_id': free_pkg.id},
            actor_user_id=owner.id)
        assert cfg.free_package_id == free_pkg.id

        paid_pkg = vsv.create_package(
            vendor, {'name': 'Paid Audit', 'price_gkach': 50, 'duration_minutes': 60},
            actor_user_id=owner.id)
        gw = WifiGateway(
            vendor_id=vendor.id, gateway_uid='gw_' + uuid.uuid4().hex[:12],
            name='Audit GW', status=GATEWAY_ENROLLED,
            public_key=base64.b64encode(os.urandom(32)).decode(),
            enrolled_at=datetime.utcnow(),
        )
        db.session.add(gw)
        db.session.commit()

        with pytest.raises(vsv.VoucherError):
            vsv.generate_vouchers(vendor, paid_pkg, gw, 1, label={'not': 'a string'},
                                  actor_user_id=owner.id)
        db.session.rollback()
        batch, codes, _expires = vsv.generate_vouchers(
            vendor, paid_pkg, gw, 1, label='ok-label', actor_user_id=owner.id)
        assert batch and len(codes) == 1
