"""Gkach transfers must conserve value: debited == credited (receiver + commission)."""
import os
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'gkach-transfer-tests-secret')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.gkach_transaction import GkachTransaction
from app.services.gkach_service import GkachService
from app.utils.validators import ValidationError


@pytest.fixture()
def app():
    a = create_app('testing')
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _wa():
    return '+5094' + str(uuid.uuid4().int)[:7]


def _funded(amount):
    wa = _wa()
    GkachService.add_balance(wa, amount, 'seed', 'credit')
    return wa


def _bal(wa):
    return GkachService.get_balance(wa)


def test_plain_transfer_conserves_value(app):
    with app.app_context():
        a, b = _funded(100), _wa()
        GkachService.transfer(a, b, 40, 'gift')
        assert (_bal(a), _bal(b)) == (60, 40)


def test_commission_is_credited_to_platform_and_value_is_conserved(app, monkeypatch):
    platform = _wa()
    monkeypatch.setenv('PLATFORM_GKACH_WHATSAPP', platform)
    with app.app_context():
        a, b = _funded(1000), _wa()
        GkachService.transfer(a, b, 100, 'sale', commission_rate=0.10)
        assert _bal(a) == 900
        assert _bal(b) == 90
        assert _bal(platform) == 10
        assert _bal(a) + _bal(b) + _bal(platform) == 1000


def test_commission_without_platform_account_rolls_back_everything(app, monkeypatch):
    monkeypatch.delenv('PLATFORM_GKACH_WHATSAPP', raising=False)
    app.config['ADMIN_WHATSAPP'] = None
    with app.app_context():
        a, b = _funded(500), _wa()
        before = GkachTransaction.query.count()
        with pytest.raises(ValidationError):
            GkachService.transfer(a, b, 100, 'sale', commission_rate=0.10)
        assert _bal(a) == 500          # sender not debited
        assert _bal(b) == 0            # receiver not credited
        assert GkachTransaction.query.count() == before


def test_insufficient_balance_changes_nothing(app):
    with app.app_context():
        a, b = _funded(10), _wa()
        with pytest.raises(ValidationError):
            GkachService.transfer(a, b, 50, 'too much')
        assert (_bal(a), _bal(b)) == (10, 0)


def test_cannot_transfer_to_self(app):
    with app.app_context():
        a = _funded(10)
        with pytest.raises(ValidationError):
            GkachService.transfer(a, a, 5)
        assert _bal(a) == 10
