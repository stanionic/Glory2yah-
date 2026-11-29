"""Per-AD reward engine (click / share / re-share / purchase).

A connected user can share a single ad with a signed referral link. The sharer
earns Gkach when that ad is:

  * clicked by a unique logged-in visitor (once per visitor per ad),
  * shared by the sharer (once per platform per day, capped),
  * shared onward by a visitor who arrived through the sharer's link
    (once per visitor/platform/day, capped),
  * bought through the link (fixed amount + percentage of the line total),
    credited only when the delivery is completed.

All credits go through ``GkachService.add_balance`` with a deterministic
``transaction_id`` and a unique ``event_key``, so retries and concurrent
requests cannot pay twice. Batch rewards (``track_batch_click``) are untouched.
"""
import uuid
from datetime import datetime, timedelta

from flask import current_app
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError

from app import db
from app.models.ad_attribution import AdAttribution
from app.models.ad_reward_event import AdRewardEvent
from app.models.gkach_transaction import GkachTransaction
from app.services.gkach_service import GkachService

_SALT = 'g2y-ad-referral-v1'
_TOKEN_TTL_CONFIG = 'GKACH_AD_REFERRAL_TTL_DAYS'


class AdRewardService:
    """Reward logic for a single shared ad."""

    # ------------------------------------------------------------------ config
    @staticmethod
    def _int_config(name, default):
        try:
            value = int(current_app.config.get(name, default) or 0)
        except (TypeError, ValueError):
            value = default
        return max(0, value)

    @staticmethod
    def _token_ttl_seconds():
        days = AdRewardService._int_config(_TOKEN_TTL_CONFIG, 30)
        return max(1, days) * 24 * 60 * 60

    @staticmethod
    def _today_start():
        now = datetime.utcnow()
        return now.replace(hour=0, minute=0, second=0, microsecond=0)

    # ------------------------------------------------------------------ tokens
    @staticmethod
    def _serializer():
        return URLSafeTimedSerializer(
            current_app.config['SECRET_KEY'],
            salt=_SALT,
        )

    @staticmethod
    def create_token(ad_id, user_id):
        """Signed, expiring token binding one ad to one sharer."""
        return AdRewardService._serializer().dumps({
            'ad_id': str(ad_id),
            'user_id': str(user_id),
        })

    @staticmethod
    def read_token(token, ad_id):
        """Return the sharer user id, or None for missing/forged/expired tokens."""
        if not token:
            return None
        try:
            payload = AdRewardService._serializer().loads(
                token, max_age=AdRewardService._token_ttl_seconds())
        except (BadSignature, SignatureExpired, TypeError, ValueError):
            return None
        if not isinstance(payload, dict) or payload.get('ad_id') != str(ad_id):
            return None
        return payload.get('user_id')

    @staticmethod
    def share_url(ad_id, user_id, external=True):
        from flask import url_for
        token = AdRewardService.create_token(ad_id, user_id)
        return url_for('main.view_ad', ad_id=ad_id, ref=token, _external=external)

    # ------------------------------------------------------------------ ledger
    @staticmethod
    def _txid(event_key):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f'g2y-ad-reward:{event_key}'))

    @staticmethod
    def _credit(referrer_whatsapp, amount, description, transaction_id):
        """Queue one wallet credit (no commit). Skips an already-written tx."""
        if amount <= 0:
            return None
        if GkachTransaction.query.filter_by(transaction_id=transaction_id).first():
            return None
        GkachService.add_balance(
            referrer_whatsapp,
            amount,
            description,
            'reward',
            _commit=False,
            transaction_id=transaction_id,
        )
        return transaction_id

    @staticmethod
    def _event_exists(event_key):
        return AdRewardEvent.query.filter_by(event_key=event_key).first() is not None

    # ------------------------------------------------------------ notifications
    @staticmethod
    def _ad_title(ad_id):
        try:
            from app.models.ad import Ad
            ad = Ad.query.filter_by(ad_id=ad_id).first()
            return (ad.title or '')[:120] if ad else ''
        except Exception:
            return ''

    @staticmethod
    def _actor_name(whatsapp):
        try:
            from app.models.user import User
            user = User.query.filter_by(whatsapp=whatsapp).first()
            if user:
                return user.pseudo or user.name or 'Yon moun'
        except Exception:
            pass
        return 'Yon moun'

    @staticmethod
    def _balance_or_none(whatsapp):
        try:
            return GkachService.get_balance(whatsapp)
        except Exception:
            return None

    @staticmethod
    def _notify(referrer_whatsapp, notification_type, context):
        """Best-effort real-time notification. Never breaks the reward."""
        try:
            from app.services.notification_hub import NotificationHub
            NotificationHub.create(
                recipient_whatsapp=referrer_whatsapp,
                notification_type=notification_type,
                context=context,
                entity_type='ad',
                entity_id=context.get('ad_id'),
                data=context,
                aggregate=False,
                commit=True,
            )
        except Exception:
            pass

    # ------------------------------------------------------------------- click
    @staticmethod
    def track_click(ad_id, referrer_whatsapp, clicker_whatsapp,
                    clicker_ip=None, clicker_device=None):
        """Pay the sharer once per unique (ad, sharer, clicker).

        Returns True when a new click was recorded, False for duplicates,
        self-clicks, blocked IPs, or the per-IP/per-device caps.
        """
        if not ad_id or not referrer_whatsapp or not clicker_whatsapp:
            return False

        referrer = str(referrer_whatsapp).strip()
        clicker = str(clicker_whatsapp).strip()
        if not referrer or not clicker or referrer == clicker:
            return False

        clicker_ip = GkachService._normalize_ip(clicker_ip) if clicker_ip else None
        if clicker_ip and GkachService._is_ip_blocked(clicker_ip):
            return False

        event_key = f'ad-click:{ad_id}:{referrer}:{clicker}'
        if AdRewardService._event_exists(event_key):
            return False

        max_ip = AdRewardService._int_config('GKACH_MAX_CLICKS_PER_IP', 3)
        if clicker_ip and max_ip > 0:
            ip_clicks = AdRewardEvent.query.filter_by(
                ad_id=ad_id,
                referrer_whatsapp=referrer,
                event_type='click',
                clicker_ip=clicker_ip,
            ).count()
            if ip_clicks >= max_ip:
                return False

        max_device = AdRewardService._int_config('GKACH_MAX_CLICKS_PER_DEVICE', 1)
        if clicker_device and max_device > 0:
            device_clicks = AdRewardEvent.query.filter_by(
                ad_id=ad_id,
                referrer_whatsapp=referrer,
                event_type='click',
                clicker_device=clicker_device,
            ).count()
            if device_clicks >= max_device:
                return False

        amount = AdRewardService._int_config('GKACH_AD_CLICK_REWARD', 1)
        db.session.add(AdRewardEvent(
            ad_id=ad_id,
            referrer_whatsapp=referrer,
            actor_whatsapp=clicker,
            event_type='click',
            event_key=event_key,
            amount=amount,
            status='paid',
            clicker_ip=clicker_ip,
            clicker_device=clicker_device,
        ))
        try:
            AdRewardService._credit(
                referrer,
                amount,
                f"Rekonpans pataj AD: +{amount} Gkach pou yon klik inik sou AD {ad_id}",
                AdRewardService._txid(event_key),
            )
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return False
        except Exception:
            db.session.rollback()
            raise

        if amount > 0:
            GkachService._invalidate_balance_cache(referrer)
            AdRewardService._notify(referrer, 'ad_reward_click', {
                'ad_id': ad_id,
                'title': AdRewardService._ad_title(ad_id),
                'amount': amount,
                'actor': AdRewardService._actor_name(clicker),
                'balance': AdRewardService._balance_or_none(referrer),
            })
        return True

    # ------------------------------------------------------------------- share
    @staticmethod
    def track_share(ad_id, sharer_whatsapp, platform='other',
                    source_referrer_whatsapp=None, actor_ip=None):
        """Pay for the sharer's own share and for an onward re-share.

        ``source_referrer_whatsapp`` is the owner of the link the visitor is on.
        When it differs from ``sharer_whatsapp``, that original sharer also gets
        a viral re-share reward.

        Returns a dict: ``own_rewarded``, ``reshare_rewarded``, ``amount``.
        """
        result = {'own_rewarded': False, 'reshare_rewarded': False, 'amount': 0}
        if not ad_id or not sharer_whatsapp:
            return result

        sharer = str(sharer_whatsapp).strip()
        if not sharer:
            return result

        source = str(source_referrer_whatsapp).strip() if source_referrer_whatsapp else None
        platform = (str(platform or 'other').strip().lower()[:20]) or 'other'
        if actor_ip and GkachService._is_ip_blocked(actor_ip):
            return result

        amount = AdRewardService._int_config('GKACH_AD_SHARE_REWARD', 1)
        if amount <= 0:
            return result

        today = datetime.utcnow().date().isoformat()
        own_rewarded = False
        reshare_rewarded = False

        # 1) The sharer's own share action (one reward per platform per day).
        max_own = AdRewardService._int_config('GKACH_AD_MAX_SHARES_PER_DAY', 3)
        own_key = f'ad-share:{ad_id}:{sharer}:{platform}:{today}'
        own_today = AdRewardEvent.query.filter(
            AdRewardEvent.ad_id == ad_id,
            AdRewardEvent.referrer_whatsapp == sharer,
            AdRewardEvent.event_type == 'share',
            AdRewardEvent.created_at >= AdRewardService._today_start(),
        ).count()
        if not AdRewardService._event_exists(own_key) and own_today < max_own:
            db.session.add(AdRewardEvent(
                ad_id=ad_id,
                referrer_whatsapp=sharer,
                actor_whatsapp=sharer,
                event_type='share',
                event_key=own_key,
                amount=amount,
                status='paid',
                clicker_ip=actor_ip,
            ))
            AdRewardService._credit(
                sharer,
                amount,
                f"Rekonpans pataj AD: +{amount} Gkach pou pataje AD {ad_id} sou {platform}",
                AdRewardService._txid(own_key),
            )
            own_rewarded = True

        # 2) Viral re-share: reward the original sharer of the link.
        if source and source != sharer:
            max_reshare = AdRewardService._int_config('GKACH_AD_MAX_RESHARES_PER_DAY', 10)
            reshare_key = f'ad-reshare:{ad_id}:{source}:{sharer}:{platform}:{today}'
            reshare_today = AdRewardEvent.query.filter(
                AdRewardEvent.ad_id == ad_id,
                AdRewardEvent.referrer_whatsapp == source,
                AdRewardEvent.event_type == 'reshare',
                AdRewardEvent.created_at >= AdRewardService._today_start(),
            ).count()
            if not AdRewardService._event_exists(reshare_key) and reshare_today < max_reshare:
                db.session.add(AdRewardEvent(
                    ad_id=ad_id,
                    referrer_whatsapp=source,
                    actor_whatsapp=sharer,
                    event_type='reshare',
                    event_key=reshare_key,
                    amount=amount,
                    status='paid',
                    clicker_ip=actor_ip,
                ))
                AdRewardService._credit(
                    source,
                    amount,
                    f"Rekonpans pataj AD: +{amount} Gkach paske yon moun pataje AD {ad_id} ou te pataje a",
                    AdRewardService._txid(reshare_key),
                )
                reshare_rewarded = True

        if not own_rewarded and not reshare_rewarded:
            return result

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            # A concurrent request already wrote one of these keys; report the
            # truthful outcome instead of claiming an uncommitted reward.
            return {'own_rewarded': False, 'reshare_rewarded': False, 'amount': 0}
        except Exception:
            db.session.rollback()
            raise

        if own_rewarded:
            GkachService._invalidate_balance_cache(sharer)
            AdRewardService._notify(sharer, 'ad_reward_share', {
                'ad_id': ad_id,
                'title': AdRewardService._ad_title(ad_id),
                'amount': amount,
                'platform': platform,
                'balance': AdRewardService._balance_or_none(sharer),
            })
        if reshare_rewarded:
            GkachService._invalidate_balance_cache(source)
            AdRewardService._notify(source, 'ad_reward_reshare', {
                'ad_id': ad_id,
                'title': AdRewardService._ad_title(ad_id),
                'amount': amount,
                'actor': AdRewardService._actor_name(sharer),
                'platform': platform,
                'balance': AdRewardService._balance_or_none(source),
            })

        result.update({
            'own_rewarded': own_rewarded,
            'reshare_rewarded': reshare_rewarded,
            'amount': amount if (own_rewarded or reshare_rewarded) else 0,
        })
        return result

    # -------------------------------------------------------------- attribution
    @staticmethod
    def set_attribution(ad_id, visitor_whatsapp, referrer_whatsapp, ttl_days=None):
        """Remember that ``visitor`` reached ``ad`` through ``referrer``."""
        if not ad_id or not visitor_whatsapp or not referrer_whatsapp:
            return None

        visitor = str(visitor_whatsapp).strip()
        referrer = str(referrer_whatsapp).strip()
        if not visitor or not referrer or visitor == referrer:
            return None

        ttl = ttl_days if ttl_days is not None else AdRewardService._int_config(
            _TOKEN_TTL_CONFIG, 30)
        expires_at = datetime.utcnow() + timedelta(days=max(1, ttl))

        row = AdAttribution.query.filter_by(
            visitor_whatsapp=visitor, ad_id=ad_id).first()
        if row:
            row.referrer_whatsapp = referrer
            row.expires_at = expires_at
        else:
            db.session.add(AdAttribution(
                visitor_whatsapp=visitor,
                ad_id=ad_id,
                referrer_whatsapp=referrer,
                expires_at=expires_at,
            ))
        db.session.commit()
        return referrer

    @staticmethod
    def get_attribution(ad_id, visitor_whatsapp):
        """Return the live referrer for (visitor, ad), or None if absent/expired."""
        if not ad_id or not visitor_whatsapp:
            return None
        visitor = str(visitor_whatsapp).strip()
        if not visitor:
            return None
        row = AdAttribution.query.filter_by(
            visitor_whatsapp=visitor, ad_id=ad_id).first()
        if not row:
            return None
        if row.expires_at and row.expires_at < datetime.utcnow():
            return None
        return row.referrer_whatsapp

    # ----------------------------------------------------------------- purchase
    @staticmethod
    def queue_purchase_rewards(delivery_id, buyer_whatsapp, items):
        """Create PENDING purchase-reward events for a new delivery.

        Called by ``DeliveryService.create_delivery`` inside the checkout
        transaction; the caller commits. No wallet credit happens here.
        """
        if not delivery_id or not buyer_whatsapp or not items:
            return []

        buyer = str(buyer_whatsapp).strip()
        if not buyer:
            return []

        fixed = AdRewardService._int_config('GKACH_AD_PURCHASE_REWARD', 10)
        pct = AdRewardService._int_config('GKACH_AD_PURCHASE_PCT', 5)
        created = []

        for item in items:
            if not isinstance(item, dict):
                continue
            ad_id = item.get('ad_id') or item.get('product_id')
            if not ad_id:
                continue
            try:
                quantity = max(1, int(item.get('quantity') or 1))
                price = max(0, int(item.get('price_gkach') or 0))
            except (TypeError, ValueError):
                continue

            referrer = AdRewardService.get_attribution(ad_id, buyer)
            if not referrer or referrer == buyer:
                continue

            line_total = price * quantity
            amount = fixed + int(round(line_total * pct / 100.0))
            if amount <= 0:
                continue

            event_key = f'ad-purchase:{delivery_id}:{ad_id}'
            if AdRewardService._event_exists(event_key):
                continue

            event = AdRewardEvent(
                ad_id=ad_id,
                referrer_whatsapp=referrer,
                actor_whatsapp=buyer,
                event_type='purchase',
                event_key=event_key,
                amount=amount,
                status='pending',
                delivery_id=delivery_id,
            )
            db.session.add(event)
            created.append(event)

        return created

    @staticmethod
    def settle_delivery_rewards(delivery_id):
        """Credit PENDING purchase rewards for a completed delivery.

        Called by ``DeliveryService.mark_completed`` before its commit. Returns
        a list of settled ``{referrer_whatsapp, amount, ad_id, delivery_id}``
        dicts; the caller invalidates caches and sends the notifications only
        after its own commit succeeds.
        """
        if not delivery_id:
            return []

        events = AdRewardEvent.query.filter_by(
            delivery_id=delivery_id,
            event_type='purchase',
            status='pending',
        ).all()

        settled = []
        for event in events:
            amount = int(event.amount or 0)
            if amount > 0:
                AdRewardService._credit(
                    event.referrer_whatsapp,
                    amount,
                    f"Rekonpans pataj AD: +{amount} Gkach pou vant AD {event.ad_id} (livrezon {delivery_id})",
                    AdRewardService._txid(event.event_key),
                )
                settled.append({
                    'referrer_whatsapp': event.referrer_whatsapp,
                    'amount': amount,
                    'ad_id': event.ad_id,
                    'delivery_id': delivery_id,
                })
            event.status = 'paid'
        return settled

    @staticmethod
    def notify_purchase_rewards(settled):
        """Send the real-time 'sale on your shared ad' notifications.

        Called AFTER the delivery transaction commits, so a sharer is never told
        about a reward that was rolled back.
        """
        for item in settled or []:
            referrer = item.get('referrer_whatsapp')
            if not referrer:
                continue
            AdRewardService._notify(referrer, 'ad_reward_purchase', {
                'ad_id': item.get('ad_id'),
                'title': AdRewardService._ad_title(item.get('ad_id')),
                'amount': item.get('amount') or 0,
                'delivery_id': item.get('delivery_id'),
                'balance': AdRewardService._balance_or_none(referrer),
            })

    @staticmethod
    def cancel_delivery_rewards(delivery_id):
        """Void PENDING purchase rewards for a cancelled delivery."""
        if not delivery_id:
            return 0
        events = AdRewardEvent.query.filter_by(
            delivery_id=delivery_id,
            event_type='purchase',
            status='pending',
        ).all()
        for event in events:
            event.status = 'cancelled'
        return len(events)
