"""Scheduled Wi-Fi jobs: refunds, trial warnings, and bounded retention.

The jobs must never delete money records nor an event whose business effect
has not been applied yet.
"""
import os
import sys
import uuid
from datetime import timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'uwz-tests-secret')
os.environ.setdefault('WTF_CSRF_ENABLED', 'False')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p_ in (ROOT, os.path.join(ROOT, 'tests')):
    if p_ not in sys.path:
        sys.path.insert(0, p_)

from app import create_app, db
from app.wifi import jobs
from app.wifi import purchase_service as psv
from app.wifi import subscription_service as ss
from app.wifi import vendor_service as vs
from app.wifi.models import (WifiGatewayEnrollment, WifiGatewayNonce, WifiOfflineEvent,
                             WifiSyncLog, WifiUsageRecord)
from test_wifi_offline_e2e import World


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = False
    yield a
    with a.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def world(app, tmp_path):
    return World(app, tmp_path)


def test_pruning_drops_only_old_processed_bookkeeping(app, world):
    now = vs.utcnow()
    old = now - timedelta(days=400)
    with app.app_context():
        gid, vid = world.gid, world.vid
        db.session.add_all([
            WifiGatewayNonce(gateway_id=gid, nonce='old-nonce', created_at=old),
            WifiGatewayNonce(gateway_id=gid, nonce='new-nonce', created_at=now),
            WifiOfflineEvent(vendor_id=vid, gateway_id=gid, event_id=str(uuid.uuid4()), seq=1,
                             event_type='session.started', payload='{}',
                             created_at=old, processed_at=old),
            WifiOfflineEvent(vendor_id=vid, gateway_id=gid, event_id=str(uuid.uuid4()), seq=2,
                             event_type='usage.recorded', payload='{}',
                             created_at=old, processed_at=None),
            WifiSyncLog(vendor_id=vid, gateway_id=gid, received=1, created_at=old),
            WifiUsageRecord(vendor_id=vid, gateway_id=gid, event_id=str(uuid.uuid4()),
                            source='free', ref='free:1', bytes_down=1, bytes_up=1,
                            period_end=old, created_at=old),
            WifiGatewayEnrollment(vendor_id=vid, token_hash='0' * 64, name='Old token',
                                  expires_at=old + timedelta(minutes=15), created_at=old),
        ])
        db.session.commit()

    report = None
    with app.app_context():
        report = jobs.run_all(now)
    assert report['purged_nonces'] == 1
    assert report['purged_offline_events'] == 1
    assert report['purged_sync_logs'] == 1
    assert report['purged_usage'] == 1
    assert report['purged_enrollments'] == 1
    with app.app_context():
        assert [n.nonce for n in WifiGatewayNonce.query] == ['new-nonce']
        # The unprocessed event may still need its business effect: keep it.
        assert WifiOfflineEvent.query.one().processed_at is None
        assert WifiSyncLog.query.count() == 0
        assert WifiUsageRecord.query.count() == 0
        # The fixture's own recent enrollment stays; only the old token is gone.
        assert WifiGatewayEnrollment.query.filter_by(token_hash='0' * 64).count() == 0


def test_money_jobs_run_first_and_their_failure_does_not_stop_pruning(app, monkeypatch):
    seen = {}

    def boom(now=None):
        seen['refund'] = True
        raise RuntimeError('wallet backend down')

    monkeypatch.setattr(psv, 'refund_expired_purchases', boom)
    monkeypatch.setattr(ss, 'send_trial_warnings', lambda now=None: seen.setdefault('warn', 2))
    with app.app_context():
        report = jobs.run_all()
    assert seen.get('refund') is True and seen.get('warn') == 2
    assert 'RuntimeError' in report['refunded_purchases_error']
    assert report['trial_warnings'] == 2
    assert isinstance(report['purged_nonces'], int)          # pruning still happened
