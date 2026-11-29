"""Per-AD reward ledger.

One row per rewarded event on a single ad:

  * ``click``    – a unique logged-in visitor opened the sharer's ad link.
  * ``share``    – the sharer shared the ad (own action).
  * ``reshare``  – a visitor shared the sharer's link onward (viral reward).
  * ``purchase`` – the ad was bought through the sharer's link.

``event_key`` is unique and is the idempotency guard (a clicker can only be
counted once per ad/sharer, a share once per platform/day, a purchase once per
delivery line). ``status`` is ``paid`` for click/share events and
``pending``/``paid``/``cancelled`` for purchase events, which are credited only
when the delivery is completed.
"""
from app import db
from app.models.base import BaseModel


class AdRewardEvent(BaseModel):
    __tablename__ = 'ad_reward_events'

    ad_id = db.Column(db.String(36), nullable=False, index=True)
    referrer_whatsapp = db.Column(db.String(20), nullable=False, index=True)
    actor_whatsapp = db.Column(db.String(20), nullable=True, index=True)

    event_type = db.Column(db.String(20), nullable=False, index=True)
    event_key = db.Column(db.String(160), nullable=False, unique=True, index=True)
    amount = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default='paid', index=True)

    delivery_id = db.Column(db.String(36), nullable=True, index=True)
    clicker_ip = db.Column(db.String(45), nullable=True, index=True)
    clicker_device = db.Column(db.String(64), nullable=True, index=True)
    meta_data = db.Column(db.Text, nullable=True)

    __table_args__ = (
        db.UniqueConstraint('event_key', name='_ad_reward_event_key_uc'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'ad_id': self.ad_id,
            'referrer_whatsapp': self.referrer_whatsapp,
            'actor_whatsapp': self.actor_whatsapp,
            'event_type': self.event_type,
            'event_key': self.event_key,
            'amount': self.amount,
            'status': self.status,
            'delivery_id': self.delivery_id,
            'clicker_ip': self.clicker_ip,
            'clicker_device': self.clicker_device,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }

    def __repr__(self):
        return f'<AdRewardEvent {self.event_type} ad={self.ad_id} ref={self.referrer_whatsapp} {self.amount}>'
