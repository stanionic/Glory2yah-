import pytest

from app import create_app, db
from app.models.otp import OtpCode
from app.models.user import User
from app.routes.auth import _login_rate_limit_key
from app.services import notification_service, otp_service
from app.utils.validators import ValidationError, validate_password


@pytest.fixture
def app():
    test_app = create_app('testing')
    yield test_app
    with test_app.app_context():
        db.session.remove()
        db.drop_all()


def test_registration_creates_active_account_without_phone_verification(app):
    client = app.test_client()

    response = client.post('/auth/register', data={
        'name': 'Test User',
        'pseudo': 'otp_test_user',
        'whatsapp': '+50942882076',
        'password': 'pass-12345'  # new signups must satisfy the 8-char policy,
    })

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/')
    with app.app_context():
        user = User.query.filter_by(pseudo='otp_test_user').one()
        assert user.is_active is True
        assert user.phone_verified is False
        assert user.is_admin is False
        assert user.whatsapp == '+50942882076'
        assert OtpCode.query.filter_by(user_id=user.id).count() == 0
        user_id = user.id

    with client.session_transaction() as session:
        assert session['_user_id'].split('.')[0] == str(user_id)      # '<id>.<revocable session id>'


def test_newly_registered_user_can_log_out_and_log_back_in(app):
    client = app.test_client()
    registration = client.post('/auth/register', data={
        'name': 'New Login User',
        'pseudo': 'new_login_user',
        'whatsapp': '+50940000016',
        'password': 'pass-12345',
    })
    assert registration.status_code == 302
    assert registration.headers['Location'].endswith('/')

    client.get('/auth/logout')
    login = client.post('/auth/login', data={
        'identifier': 'new_login_user',
        'password': 'pass-12345',
    })
    assert login.status_code == 302
    assert login.headers['Location'].endswith('/')
    with app.app_context():
        user = User.query.filter_by(pseudo='new_login_user').one()
        assert user.is_active is True


def test_legacy_pending_registration_can_retry_without_phone_verification(app):
    client = app.test_client()
    with app.app_context():
        pending = User(
            pseudo='legacy_pending',
            name='Legacy Pending',
            whatsapp='+50942882077',
            is_active=False,
            phone_verified=False,
        )
        pending.set_password('old-password')
        db.session.add(pending)
        db.session.commit()
        otp_service.issue(
            pending.whatsapp, user_id=pending.id,
            purpose=OtpCode.PURPOSE_REGISTER,
        )

    response = client.post('/auth/register', data={
        'name': 'Legacy Pending',
        'pseudo': 'legacy_pending',
        'whatsapp': '+50942882077',
        'password': 'pass-12345'  # new signups must satisfy the 8-char policy,
    })
    assert response.status_code == 302
    assert response.headers['Location'].endswith('/')

    with app.app_context():
        user = User.query.filter_by(pseudo='legacy_pending').one()
        assert user.is_active is True
        assert user.phone_verified is False
        assert user.is_admin is False


def test_active_non_admin_can_log_in(app):
    client = app.test_client()
    with app.app_context():
        user = User(
            pseudo='public_login',
            name='Public Login',
            whatsapp='+50940000011',
            is_active=True,
            phone_verified=True,
        )
        user.set_password('pass123')
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    response = client.post('/auth/login', data={
        'identifier': 'public_login',
        'password': 'pass123',
    })
    assert response.status_code == 302
    with client.session_transaction() as session:
        assert session['_user_id'].split('.')[0] == str(user_id)      # '<id>.<revocable session id>'


def test_logout_clears_remember_cookie_without_deleting_account(app):
    client = app.test_client()
    with app.app_context():
        user = User(
            pseudo='logout_relogin', name='Logout Relogin',
            whatsapp='+50940000014', is_active=True,
        )
        user.set_password('pass123')
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    login_response = client.post('/auth/login', data={
        'identifier': 'logout_relogin',
        'password': 'pass123',
    })
    assert login_response.status_code == 302
    assert 'glory2yah_remember=' in login_response.headers.get('Set-Cookie', '')

    logout_response = client.get('/auth/logout')
    assert logout_response.status_code == 302
    assert 'glory2yah_remember=' in logout_response.headers.get('Set-Cookie', '')
    assert 'Expires=Thu, 01 Jan 1970' in logout_response.headers.get('Set-Cookie', '')
    assert client.get('/auth/profile').status_code == 302

    relogin_response = client.post('/auth/login', data={
        'identifier': 'logout_relogin',
        'password': 'pass123',
    })
    assert relogin_response.status_code == 302
    with client.session_transaction() as session:
        assert session['_user_id'].split('.')[0] == str(user_id)      # '<id>.<revocable session id>'
    with app.app_context():
        assert db.session.get(User, user_id) is not None


def test_password_validation_matches_current_policy():
    # Policy: 8+ chars, or a non-trivial 6-digit PIN. Short/alpha 5-6 char values are rejected.
    for weak in ('abcde', 'abcdef', 'pass123'):
        with pytest.raises(ValidationError):
            validate_password(weak)
    assert validate_password('pass-12345') is True
    assert validate_password('492817') is True
    with pytest.raises(ValidationError):
        validate_password('123456')


def test_registration_rejects_pseudo_with_conflicting_case(app):
    client = app.test_client()
    with app.app_context():
        user = User(
            pseudo='Hello', name='Hello', whatsapp='+50940000012',
            is_active=True,
        )
        user.set_password('pass123')
        db.session.add(user)
        db.session.commit()

    response = client.post('/auth/register', data={
        'name': 'Second User',
        'pseudo': 'hello',
        'whatsapp': '+50940000013',
        'password': 'pass123',
    })
    assert response.status_code == 302
    with app.app_context():
        assert User.query.filter(db.func.lower(User.pseudo) == 'hello').count() == 1


def test_existing_phone_redirects_to_login_with_phone_prefilled(app):
    client = app.test_client()
    with app.app_context():
        user = User(
            pseudo='existing_account', name='Existing Account',
            whatsapp='+50940000015', is_active=True,
        )
        user.set_password('pass123')
        db.session.add(user)
        db.session.commit()

    response = client.post('/auth/register', data={
        'name': 'New Name',
        'pseudo': 'new_pseudo',
        'whatsapp': '+50940000015',
        'password': 'pass-12345',
    })
    assert response.status_code == 302
    assert response.headers['Location'].endswith(
        '/auth/login?last_identifier=%2B50940000015'
    )

    login_page = client.get(response.headers['Location'])
    assert b'value="+50940000015"' in login_page.data


def test_login_rate_limit_key_normalizes_pseudo_case_and_phone_formatting():
    assert _login_rate_limit_key('Hello_User') == 'hello_user'
    assert _login_rate_limit_key(' +509 (4288) 2076 ') == '+50942882076'


def test_pending_signup_can_log_in_without_otp_but_blocked_user_cannot(app):
    client = app.test_client()
    with app.app_context():
        pending = User(
            pseudo='pending_login',
            name='Pending Login',
            whatsapp='+50940000006',
            is_active=False,
            phone_verified=False,
        )
        pending.set_password('pass123')
        blocked = User(
            pseudo='blocked_login',
            name='Blocked Login',
            whatsapp='+50940000007',
            is_active=False,
            phone_verified=True,
        )
        blocked.set_password('pass123')
        db.session.add_all([pending, blocked])
        db.session.commit()
        otp_service.issue(pending.whatsapp, user_id=pending.id)

    response = client.post('/auth/login', data={
        'identifier': 'pending_login',
        'password': 'pass123',
    })
    assert response.status_code == 302
    assert response.headers['Location'].endswith('/')
    with app.app_context():
        user = User.query.filter_by(pseudo='pending_login').one()
        assert user.is_active is True
        assert user.phone_verified is False

    blocked_client = app.test_client()
    response = blocked_client.post('/auth/login', data={
        'identifier': 'blocked_login',
        'password': 'pass123',
    })
    assert response.status_code == 302
    assert response.headers['Location'].startswith('/auth/login')
    with blocked_client.session_transaction() as session:
        assert '_user_id' not in session


def test_phone_normalization_matches_user_format_and_keeps_legacy_lookup(app):
    assert otp_service.normalize_phone('+509 4288-2076') == '+50942882076'
    assert otp_service.phone_variants('+50942882076') == (
        '+50942882076', '50942882076'
    )
    with app.app_context():
        otp, code = otp_service.issue('+50942882076')
        otp.phone = '50942882076'
        db.session.commit()
        assert OtpCode.pending_for('+50942882076') is otp
        assert otp_service.verify('+50942882076', code)[0] == otp_service.OK


def test_send_code_uses_digits_for_whatsapp_provider(app, monkeypatch):
    provider_args = {}

    def fake_send(message, phone, allow_callmebot=False):
        provider_args['phone'] = phone
        provider_args['allow_callmebot'] = allow_callmebot
        return 'test'

    monkeypatch.setattr('app.services.notification_service._send_whatsapp_alert', fake_send)
    with app.app_context():
        otp, delivered_via = otp_service.issue_and_send('+50940000001')
        assert delivered_via == 'test'
        assert otp.phone == '+50940000001'
        assert provider_args['phone'] == '50940000001'
        assert provider_args['allow_callmebot'] is False


def test_send_code_skips_callmebot_for_admin_number_too(app, monkeypatch):
    provider_args = {}

    def fake_send(message, phone, allow_callmebot=False):
        provider_args['phone'] = phone
        provider_args['allow_callmebot'] = allow_callmebot
        return 'ultramsg'

    monkeypatch.setattr('app.services.notification_service._send_whatsapp_alert', fake_send)
    with app.app_context():
        otp, delivered_via = otp_service.issue_and_send('+50942882076')
        assert delivered_via == 'ultramsg'
        assert provider_args == {
            'phone': '50942882076',
            'allow_callmebot': False,
        }


def test_admin_alerts_explicitly_allow_callmebot(monkeypatch):
    sent = {}

    def fake_send(message, phone=None, allow_callmebot=False):
        sent['allow_callmebot'] = allow_callmebot

    class ImmediateThread:
        def __init__(self, target, args=(), kwargs=None, daemon=None):
            self.target = target
            self.args = args
            self.kwargs = kwargs or {}

        def start(self):
            self.target(*self.args, **self.kwargs)

    monkeypatch.setattr(notification_service, '_alerts_enabled', lambda: True)
    monkeypatch.setattr(notification_service, '_send_whatsapp_alert', fake_send)
    monkeypatch.setattr(notification_service.threading, 'Thread', ImmediateThread)

    notification_service.alert_admin('Admin panel notification')

    assert sent['allow_callmebot'] is True


def test_dev_fallback_requires_debug_and_nonproduction_environment(app, monkeypatch):
    monkeypatch.delenv('RENDER', raising=False)
    monkeypatch.delenv('RENDER_SERVICE_ID', raising=False)
    monkeypatch.delenv('RENDER_EXTERNAL_URL', raising=False)
    monkeypatch.delenv('FLASK_ENV', raising=False)
    monkeypatch.delenv('PORT', raising=False)
    monkeypatch.setattr('app.services.notification_service._send_whatsapp_alert',
                        lambda message, phone, allow_callmebot=False: None)

    with app.app_context():
        app.config['DEBUG'] = True
        monkeypatch.setenv('FLASK_ENV', 'production')
        otp, delivered_via = otp_service.issue_and_send('+50942882076')
        assert delivered_via is None
        assert not hasattr(otp, 'dev_code')

        monkeypatch.delenv('FLASK_ENV')
        otp, delivered_via = otp_service.issue_and_send('+50942882076')
        assert delivered_via == 'dev_fallback'
        assert len(otp.dev_code) == 6

        app.config['DEBUG'] = False
        otp, delivered_via = otp_service.issue_and_send('+50942882077')
        assert delivered_via is None
        assert not hasattr(otp, 'dev_code')
