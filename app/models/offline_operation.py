"""Idempotency ledger for offline-queued mutations replayed by the PWA.

When the browser is offline, g2y-offline.js stores same-origin mutating
requests in IndexedDB and replays them when connectivity returns. Every
replayed request carries an ``X-G2Y-Offline-Op`` header (a random operation
id). The first successful execution is recorded here; a duplicate replay of
the same operation id receives the stored response instead of being executed
twice (e.g. two cart lines, two paid subscriptions, two room creations).
"""
from datetime import datetime

from app import db


class OfflineOperation(db.Model):
    __tablename__ = 'g2y_offline_operations'

    id = db.Column(db.Integer, primary_key=True)
    op_id = db.Column(db.String(72), unique=True, nullable=False, index=True)
    user_id = db.Column(db.String(64), nullable=True)
    method = db.Column(db.String(10), nullable=False, default='POST')
    path = db.Column(db.String(512), nullable=False, default='')
    status_code = db.Column(db.Integer, nullable=False, default=200)
    content_type = db.Column(db.String(160), nullable=False, default='application/json')
    response_body = db.Column(db.Text, nullable=False, default='')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
