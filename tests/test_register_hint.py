"""The signup hint must match the real password policy (8+ chars or non-trivial 6-digit PIN)."""
import os
import sys

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'hint-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db
from app.utils.validators import ValidationError, validate_password


def test_register_page_does_not_advertise_rejected_passwords():
    app = create_app('testing')
    try:
        html = app.test_client().get('/auth/register').data.decode()
        assert 'egzanp: pass123' not in html and 'egzanp: 123456)' not in html
        assert 'omwen 8 karakt' in html.lower()
        assert 'pw.length < 6' not in html
    finally:
        with app.app_context():
            db.session.remove()
            db.drop_all()


def test_old_hint_examples_really_are_rejected_by_the_server():
    for bad in ('pass123', '123456'):
        try:
            validate_password(bad)
        except ValidationError:
            continue
        raise AssertionError(bad + ' should be rejected')
    assert validate_password('Mango2026') is True
