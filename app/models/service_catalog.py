"""SÈVIS YO — admin-managed catalog for the public services menu.

Additive table ``service_items`` backing the "Sèvis yo" popup rendered in
``templates/base.html``. The 13 historical services are seeded idempotently at
startup so existing behaviour is preserved, and admins can create, read,
update, reorder, activate/deactivate and delete entries from the admin
dashboard (``/admin/services/``).

No existing table, module or route is modified by this model.
"""
from datetime import datetime

from app import db


class ServiceItem(db.Model):
    """One entry in the "Sèvis yo" menu (public service directory)."""

    __tablename__ = 'service_items'

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(64), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    icon = db.Column(db.String(16), nullable=False, default='🚀')
    href = db.Column(db.String(255), nullable=False)
    description = db.Column(db.String(255), nullable=False, default='')
    sort_order = db.Column(db.Integer, nullable=False, default=100)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )
    updated_by = db.Column(db.String(120), nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'key': self.key,
            'name': self.name,
            'icon': self.icon,
            'href': self.href,
            'description': self.description or '',
            'sort_order': int(self.sort_order or 0),
            'is_active': bool(self.is_active),
            'updated_by': self.updated_by or '',
        }

    def to_menu_item(self):
        """Shape consumed by the base.html services popup."""
        return {
            'href': self.href,
            'icon': self.icon or '🚀',
            'name': self.name,
            'desc': self.description or '',
        }

    def __repr__(self):
        return f'<ServiceItem {self.key}: {self.name} -> {self.href}>'
