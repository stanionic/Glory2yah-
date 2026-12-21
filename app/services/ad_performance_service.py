"""Advertiser-facing performance of an ad: reach, engagement, referral clicks, orders, conversions.

Everything is read-only and computed from existing tables:
  views/likes/shares   -> ads counters
  comments, ratings    -> ad_comments, ads.average_rating
  referral clicks      -> ad_reward_events (event_type='click', unique per visitor/sharer)
  orders / conversions -> deliveries + delivery_items (a conversion = a COMPLETED delivery)
Revenue is in Gkach (the marketplace currency) and is what the buyers paid for the ad's goods.
"""
from datetime import datetime, timedelta

from sqlalchemy import func

from app import db


def _day(dt):
    return dt.date().isoformat() if dt else None


def ad_performance(ad, days=14):
    from app.models.ad_interactions import AdComment
    from app.models.ad_reward_event import AdRewardEvent
    from app.models.delivery import Delivery
    from app.models.delivery_item import DeliveryItem

    ad_id = ad.ad_id
    since = datetime.utcnow() - timedelta(days=days - 1)
    since = since.replace(hour=0, minute=0, second=0, microsecond=0)

    clicks_q = AdRewardEvent.query.filter_by(ad_id=ad_id, event_type='click').filter(
        AdRewardEvent.status != 'cancelled')
    unique_clicks = clicks_q.count()

    item_ids = {r[0] for r in db.session.query(DeliveryItem.delivery_id).filter_by(ad_id=ad_id).all()}
    direct_ids = {r[0] for r in db.session.query(Delivery.delivery_id).filter_by(ad_id=ad_id).all()}
    deliveries = Delivery.query.filter(Delivery.delivery_id.in_(item_ids | direct_ids)).all() if (item_ids | direct_ids) else []

    lines = {}
    for it in DeliveryItem.query.filter_by(ad_id=ad_id).all():
        lines.setdefault(it.delivery_id, []).append(it)

    started = [d for d in deliveries if d.status != 'cancelled']
    completed = [d for d in deliveries if d.status == 'completed']
    cancelled = [d for d in deliveries if d.status == 'cancelled']

    units = revenue = 0
    for d in completed:
        its = lines.get(d.delivery_id)
        if its:
            units += sum(i.quantity or 0 for i in its)
            revenue += sum((i.price_gkach or 0) * (i.quantity or 0) for i in its)
        else:                                   # legacy single-ad delivery without item rows
            units += 1
            revenue += max(0, (d.total_price or 0) - (d.delivery_cost or 0))

    views = ad.view_count or 0
    labels = [(since + timedelta(days=i)).date().isoformat() for i in range(days)]
    clk = {}
    for e in clicks_q.filter(AdRewardEvent.created_at >= since).all():
        clk[_day(e.created_at)] = clk.get(_day(e.created_at), 0) + 1
    sold = {}
    for d in completed:
        when = d.delivered_at or d.confirmed_at or d.created_at
        if when and when >= since:
            sold[_day(when)] = sold.get(_day(when), 0) + 1

    return {
        'ad_id': ad_id,
        'title': ad.title,
        'status': {'admin': ad.admin_status, 'payment': ad.payment_status},
        'reach': {'views': views, 'unique_referral_clicks': unique_clicks, 'shares': ad.share_count or 0},
        'engagement': {
            'likes': ad.like_count or 0,
            'comments': AdComment.query.filter_by(ad_id=ad_id).count(),
            'rating': round(ad.average_rating or 0.0, 2),
            'ratings': ad.rating_count or 0,
        },
        'funnel': {
            'orders_started': len(started),
            'conversions': len(completed),
            'cancelled': len(cancelled),
            'units_sold': units,
            'revenue_gkach': revenue,
            'conversion_rate_pct': round(100.0 * len(completed) / views, 2) if views else None,
            'order_rate_pct': round(100.0 * len(started) / views, 2) if views else None,
        },
        'series': {
            'labels': labels,
            'referral_clicks': [clk.get(d, 0) for d in labels],
            'conversions': [sold.get(d, 0) for d in labels],
        },
    }


def owner_summary(whatsapp, days=14):
    from app.models.ad import Ad
    ads = Ad.query.filter_by(user_whatsapp=whatsapp).order_by(Ad.id.desc()).limit(200).all()
    rows = [ad_performance(a, days) for a in ads]
    return {
        'ads': rows,
        'totals': {
            'ads': len(rows),
            'views': sum(r['reach']['views'] for r in rows),
            'unique_referral_clicks': sum(r['reach']['unique_referral_clicks'] for r in rows),
            'orders_started': sum(r['funnel']['orders_started'] for r in rows),
            'conversions': sum(r['funnel']['conversions'] for r in rows),
            'revenue_gkach': sum(r['funnel']['revenue_gkach'] for r in rows),
        },
    }
