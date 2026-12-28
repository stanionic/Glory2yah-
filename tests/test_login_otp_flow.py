"""Passwordless 6-digit OTP login + recovery UX regression tests.

No real WhatsApp gateway is ever contacted: ``_send_whatsapp_alert`` is patched
for every test in this module.
"""
import pytest

from app import create_app, db, limiter
from app.models.otp import OtpCode
from app.models.user import User
from app.services import notification_service, otp_service


@pytest.fixture()
def app():
    test_app = create_app('testing')
    test_app.config['WTF_CSRF_ENABLED'] = False
    previous = limiter.enabled
    limiter.enabled = False
    yield test_app
    limiter.enabled = previous
    with test_app.app_context():
        db.session.remove()
        db.drop_all()


def _create_user(pseudo, whatsapp, *, active=True):
    user = User(
        pseudo=pseudo,
        name=pseudo,
        whatsapp=whatsapp,
        is_active=active,
        phone_verified=True,
    )
    user.set_password('OldPass#2026')
    db.session.add(user)
    db.session.commit()
    return user


def test_login_otp_request_and_verify_logs_user_in(app, monkeypatch):
    monkeypatch.setattr(otp_service, 'generate_code', lambda: '654321')
    sent = []

    def fake_send(message, phone):
        sent.append((message, phone))
        return 'ultramsg'

    monkeypatch.setattr(notification_service, '_send_whatsapp_alert', fake_send)

    with app.app_context():
        user = _create_user('otp_login_user', '+50940000111')
        user_id = user.id

    client = app.test_client()
    response = client.post(
        '/auth/login/otp/request', data={'identifier': 'otp_login_user'}
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['ok'] is True
    assert payload['delivered'] == 'ultramsg'
    assert len(sent) == 1
    assert '654321' in sent[0][0]
    assert sent[0][1] == '50940000111'

    with app.app_context():
        otp = OtpCode.query.filter_by(
            user_id=user_id, purpose=OtpCode.PURPOSE_LOGIN
        ).one()
        assert otp.code_hash != '654321'
        assert otp.delivery_provider == 'ultramsg'

    wrong = client.post('/auth/login/otp/verify', data={'code': '000000'})
    assert wrong.status_code == 200
    wrong_payload = wrong.get_json()
    assert wrong_payload['ok'] is False
    assert wrong_payload['status'] == otp_service.WRONG
    assert wrong_payload['attempts_left'] == otp_service.MAX_ATTEMPTS - 1

    verified = client.post('/auth/login/otp/verify', data={'code': '654321'})
    assert verified.status_code == 200
    ok_payload = verified.get_json()
    assert ok_payload['ok'] is True

    with client.session_transaction() as session:
        stored_uid = session.get('_user_id') or ''
        assert stored_uid == str(user_id) or stored_uid.startswith(f'{user_id}.')
        assert 'pending_login_otp_uid' not in session

    profile = client.get('/auth/profile')
    assert profile.status_code == 200


def test_login_otp_refuses_inactive_and_unknown_accounts(app, monkeypatch):
    monkeypatch.setattr(notification_service, '_send_whatsapp_alert', lambda *a: 'ultramsg')
    with app.app_context():
        _create_user('blocked_otp_user', '+50940000112', active=False)

    client = app.test_client()
    blocked = client.post(
        '/auth/login/otp/request', data={'identifier': 'blocked_otp_user'}
    )
    assert blocked.status_code == 200
    assert blocked.get_json()['ok'] is False
    assert blocked.get_json()['status'] == 'not_found'

    unknown = client.post(
        '/auth/login/otp/request', data={'identifier': 'nobody_here_xyz'}
    )
    assert unknown.status_code == 200
    assert unknown.get_json()['ok'] is False
    assert unknown.get_json()['status'] == 'not_found'

    with app.app_context():
        assert OtpCode.query.count() == 0


def test_undelivered_login_otp_does_not_start_cooldown_and_can_retry(app, monkeypatch):
    monkeypatch.setattr(otp_service, 'generate_code', lambda: '777777')
    # Simulate production (debug off): no dev fallback may mask a failed send.
    monkeypatch.setattr(otp_service, 'dev_fallback_allowed', lambda: False)
    provider = {'value': None}

    def fake_send(message, phone):
        return provider['value']

    monkeypatch.setattr(notification_service, '_send_whatsapp_alert', fake_send)

    with app.app_context():
        user = _create_user('retry_otp_user', '+50940000113')
        whatsapp = user.whatsapp

    client = app.test_client()
    failed = client.post(
        '/auth/login/otp/request', data={'identifier': 'retry_otp_user'}
    )
    assert failed.status_code == 200
    failed_payload = failed.get_json()
    assert failed_payload['ok'] is False
    assert failed_payload['status'] == 'undelivered'

    with app.app_context():
        otp = OtpCode.query.filter_by(
            phone=whatsapp, purpose=OtpCode.PURPOSE_LOGIN
        ).one()
        assert otp.delivery_provider is None
        assert otp.is_usable is False
        assert otp_service.resend_wait(whatsapp, OtpCode.PURPOSE_LOGIN) == 0

    # Provider is back: the very next request must succeed without waiting 45s.
    provider['value'] = 'ultramsg'
    retried = client.post(
        '/auth/login/otp/request', data={'identifier': 'retry_otp_user'}
    )
    assert retried.status_code == 200
    assert retried.get_json()['ok'] is True

    verified = client.post('/auth/login/otp/verify', data={'code': '777777'})
    assert verified.status_code == 200
    assert verified.get_json()['ok'] is True


def test_login_page_opens_otp_panel_from_query_and_forgot_page_links_to_it(app, monkeypatch):
    client = app.test_client()
    default_page = client.get('/auth/login')
    assert default_page.status_code == 200
    assert b'data-auto-open="0"' in default_page.data

    otp_page = client.get('/auth/login?otp=1')
    assert otp_page.status_code == 200
    assert b'data-auto-open="1"' in otp_page.data
    assert b'loginOtpPanel' in otp_page.data

    forgot = client.get('/auth/forgot-password')
    assert forgot.status_code == 200
    assert b'/auth/login?otp=1' in forgot.data
    # The reset step is only shown once a code was actually requested/sent.
    assert b'value="reset_password"' not in forgot.data

    monkeypatch.setattr(otp_service, 'generate_code', lambda: '123456')

    def fake_send_with_provider(otp, code):
        otp.delivery_provider = 'test'
        db.session.commit()
        return 'test'

    monkeypatch.setattr(otp_service, 'send_code', fake_send_with_provider)

    import uuid
    pseudo = 'forgot_' + uuid.uuid4().hex[:8]
    with app.app_context():
        _create_user(pseudo, '+5094' + str(uuid.uuid4().int)[:7])

    sent = client.post(
        '/auth/forgot-password', data={
            'action': 'send_code', 'identifier': pseudo,
        }
    )
    assert sent.status_code == 200
    assert b'value="reset_password"' in sent.data
