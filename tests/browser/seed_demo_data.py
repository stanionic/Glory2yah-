"""Seed REAL demo accounts + data in the development database for the browser tests.
Run: PYTHONPATH=. python tests/browser/seed_demo_data.py   (dev DB only; password: Demo-Pass-2026)"""
import os, uuid
os.environ.update(FLASK_ENV='development', SECRET_KEY='browser-test-secret', ADMIN_PASSWORD='Browser-Test-Pass-123',
                  KONFERANS_BILLING_WATCH_SECONDS='0')
from datetime import datetime, timedelta
from app import create_app, db
from app.models.user import User
from app.models.ad import Ad
from app.models.ad_reward_event import AdRewardEvent
from app.models.bank import Investment, InvestmentProduct, Loan, LoanProduct, LoanRepayment
from app.models.delivery import Delivery
from app.models.delivery_item import DeliveryItem
from app.services.gkach_service import GkachService
PW = 'Demo-Pass-2026'
app = create_app('development')
with app.app_context():
    def mk(pseudo, wa, admin=False, balance=0):
        u = User.query.filter_by(pseudo=pseudo).first()
        if not u:
            u = User(whatsapp=wa, pseudo=pseudo, name=pseudo.capitalize(), auth_provider='whatsapp', is_active=True, is_admin=admin)
            u.set_password(PW); db.session.add(u); db.session.commit()
        if balance:
            GkachService.add_balance(u.whatsapp, balance, 'seed', 'credit')
        return u
    a = mk('demomembre', '+50932220001', balance=8000)
    b = mk('demoacheteur', '+50932220002')
    adm = mk('demoadmin', '+50932220003', admin=True)
    v = mk('demovendeur', '+50932220004', balance=3000)
    for i in range(3):
        ad = Ad(ad_id=str(uuid.uuid4()), user_whatsapp=a.whatsapp, title=f'Sapat Demo {i+1}', description='d', ad_type='sell', price_gkach=100,
                quantity=20, publish_fee_gkach=1000, admin_status='approved', payment_status='verified' if i < 2 else 'pending',
                view_count=120 * (i + 1), like_count=9, share_count=4)
        db.session.add(ad); db.session.commit()
        for k in range(2 if i < 2 else 0):
            d = Delivery(delivery_id=str(uuid.uuid4()), ad_id=ad.ad_id, buyer_whatsapp=b.whatsapp, seller_whatsapp=a.whatsapp, total_price=210,
                         delivery_cost=10, status='completed', delivered_at=datetime.utcnow() - timedelta(days=k))
            db.session.add(d); db.session.flush()
            db.session.add(DeliveryItem(delivery_id=d.delivery_id, ad_id=ad.ad_id, quantity=2, price_gkach=100))
        for k in range(6):
            db.session.add(AdRewardEvent(ad_id=ad.ad_id, referrer_whatsapp=a.whatsapp, actor_whatsapp='+5093111%04d' % k, event_type='click',
                                         event_key='b' + uuid.uuid4().hex, amount=1, status='paid'))
        db.session.commit()
    lp = LoanProduct.query.filter_by(is_active=True).first() or LoanProduct(name='Mikwo prè', min_amount=100, max_amount=10000, interest_rate=10.0, duration_days=30, is_active=True)
    db.session.add(lp); db.session.commit()
    ip = InvestmentProduct.query.filter_by(is_active=True).first() or InvestmentProduct(name='Epay 90j', min_amount=100, interest_rate=8.0, duration_days=90, early_withdrawal_penalty=10.0, is_active=True)
    db.session.add(ip); db.session.commit()
    GkachService.add_balance(a.whatsapp, 1000, 'Prè apwouve (seed)', 'loan_disbursement')
    la = Loan(product_id=lp.id, user_id=a.id, amount=1000, interest_amount=100, total_due=1100, status='active', purpose='stock',
              approved_at=datetime.utcnow(), due_date=datetime.utcnow() + timedelta(days=25))
    lb = Loan(product_id=lp.id, user_id=b.id, amount=800, interest_amount=80, total_due=880, status='pending', purpose='machin',
              due_date=datetime.utcnow() + timedelta(days=30))
    db.session.add_all([la, lb]); db.session.commit()
    db.session.add(Investment(product_id=ip.id, user_id=a.id, amount=1000, expected_return=100, status='active', matures_at=datetime.utcnow() - timedelta(days=1)))
    db.session.add(Investment(product_id=ip.id, user_id=a.id, amount=500, expected_return=40, status='active', matures_at=datetime.utcnow() + timedelta(days=40)))
    db.session.commit()
    from app.wifi import vendor_service as vs
    try:
        vs.register_vendor(v, 'Wifi Demo Net')
    except Exception as e:
        print('vendor:', e)
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(a.id); s['_fresh'] = True
    r = c.post('/jere-biznis/api/landing-pages', json={'business_name': 'Lekòl Espwa Demo', 'business_type': 'school', 'description': 'Demo', 'phone': '+50932220001', 'address': 'Pòtoprens'})
    print('seeded: users', [a.id, b.id, adm.id, v.id], '| vitrine', r.status_code, '| loan A', la.loan_id[:8], '| loan B', lb.loan_id[:8])
