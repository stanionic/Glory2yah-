"""Last-click attribution for per-AD purchase rewards.

When a logged-in visitor opens an ad through a sharer's referral link, we store
(visitor, ad) -> sharer for a limited time. At checkout the delivery service
reads this row to queue the sharer's purchase reward. The row is overwritten by
a newer referral link for the same ad and expires after
``GKACH_AD_REFERRAL_TTL_DAYS``.
"""
from app import db
from app.models.base import BaseModel


class AdAttribution(BaseModel):
    __tablename__ = 'ad_attributions'

    visitor_whatsapp = db.Column(db.String(20), nullable=False, index=True)
    ad_id = db.Column(db.String(36), nullable=False, index=True)
    referrer_whatsapp = db.Column(db.String(20), nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=True, index=True)

    __table_args__ = (
        db.UniqueConstraint('visitor_whatsapp', 'ad_id', name='_ad_attribution_uc'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'visitor_whatsapp': self.visitor_whatsapp,
            'ad_id': self.ad_id,
            'referrer_whatsapp': self.referrer_whatsapp,
            'expires_at': self.expires_at.isoformat() if self.expires_at else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }

    def __repr__(self):
        return f'<AdAttribution {self.visitor_whatsapp} -> {self.referrer_whatsapp} ad={self.ad_id}>'
