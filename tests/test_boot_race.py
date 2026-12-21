"""First boot on an empty DB: concurrent workers race on CREATE TABLE ('already exists')."""
import os
import sys

import pytest
from sqlalchemy.exc import OperationalError

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'boot-race-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db


def _flaky_create_all(message, real):
    state = {'calls': 0}

    def wrapper(*a, **k):
        state['calls'] += 1
        if state['calls'] == 1:
            raise OperationalError('CREATE TABLE x', {}, Exception(message))
        return real(*a, **k)
    wrapper.state = state
    return wrapper


def test_boot_survives_already_exists_race(monkeypatch):
    wrapper = _flaky_create_all('table user_gkach already exists', db.create_all)
    monkeypatch.setattr(db, 'create_all', wrapper)
    app = create_app('testing')            # must not raise
    assert wrapper.state['calls'] >= 2     # retried
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_boot_still_fails_on_other_database_errors(monkeypatch):
    wrapper = _flaky_create_all('disk I/O error', db.create_all)
    monkeypatch.setattr(db, 'create_all', wrapper)
    with pytest.raises(OperationalError):
        create_app('testing')
