"""
Gkach Service Layer
Business logic for virtual currency operations
"""
from app import db
from app.models.user_gkach import UserGkach
from app.models.gkach_transaction import GkachTransaction
from app.utils.validators import validate_amount, validate_whatsapp, ValidationError
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
import ipaddress
import uuid


class GkachService:
    """Service for Gkach operations"""

    @staticmethod
    def gkach_transaction_model():
        return GkachTransaction

    @staticmethod
    def issue_welcome_bonus(whatsapp, _commit=True):
        """Issue exactly one WELCOME_BONUS award per user.

        Idempotent and atomic: the method acquires a DB row lock, checks for an
        existing completed WELCOME_BONUS transaction, and only creates the record
        once. This prevents double-click / refresh / concurrent request issues.
        """
        whatsapp = validate_whatsapp(whatsapp)
        account = db.session.query(UserGkach).filter_by(user_whatsapp=whatsapp).with_for_update().first()
        if not account:
            account = UserGkach(user_whatsapp=whatsapp, gkach_balance=0, welcome_balance=0,
                               regular_balance=0, earned_balance=0, promotional_balance=0)
            db.session.add(account)
            db.session.flush()

        existing = db.session.query(GkachTransaction).filter_by(
            user_whatsapp=whatsapp,
            transaction_type='WELCOME_BONUS',
            status='completed',
        ).first()
        if existing:
            return int(getattr(account, 'welcome_balance', 0) or 0)

        old_total = int(getattr(account, 'gkach_balance', 0) or 0)
        old_welcome = int(getattr(account, 'welcome_balance', 0) or 0)
        bonus_amount = 50

        account.gkach_balance = old_total + bonus_amount
        account.welcome_balance = old_welcome + bonus_amount
        account.promotional_balance = int(getattr(account, 'promotional_balance', 0) or 0) + bonus_amount
        account.regular_balance = max(0, account.gkach_balance - account.welcome_balance)

        tx = GkachTransaction(
            transaction_id=str(uuid.uuid4()),
            user_whatsapp=whatsapp,
            transaction_type='WELCOME_BONUS',
            amount=bonus_amount,
            old_balance=old_total,
            new_balance=account.gkach_balance,
            description='Welcome bonus 50 Gkach',
            status='completed',
            meta_data='{"source":"welcome_bonus"}',
        )
        db.session.add(tx)

        if _commit:
            db.session.commit()
            GkachService._invalidate_balance_cache(whatsapp)

        return int(account.gkach_balance)

    @staticmethod
    def can_use_welcome_gkach_for_purchase(whatsapp, ad_id):
        """Return True if the product is certified and welcome Gkach can be used."""
        try:
            from app.models.ad import Ad
            whatsapp = validate_whatsapp(whatsapp)
            product = Ad.query.filter_by(ad_id=ad_id).first()
            if not product:
                return False
            if not getattr(product, 'is_certified', False) and getattr(product, 'certification_status', 'NONE') != 'CERTIFIED':
                return False
            account = UserGkach.query.filter_by(user_whatsapp=whatsapp).first()
            if not account:
                return False
            return int(getattr(account, 'welcome_balance', 0) or 0) > 0
        except Exception:
            return False

    @staticmethod
    def apply_welcome_priority_purchase(whatsapp, ad_id, amount):
        """Deduct welcome Gkach first and then regular Gkach for a certified product."""
        from app.models.ad import Ad
        whatsapp = validate_whatsapp(whatsapp)
        amount = validate_amount(amount, min_amount=1)
        product = Ad.query.filter_by(ad_id=ad_id).first()
        if not product:
            raise ValidationError('Podwi sa pa jwenn.')
        if not getattr(product, 'is_certified', False) and getattr(product, 'certification_status', 'NONE') != 'CERTIFIED':
            raise ValidationError('Vos Gkach Welcome peuvent uniquement être utilisés pour acheter des produits certifiés sur Glory2YahPub.')

        account = db.session.query(UserGkach).filter_by(user_whatsapp=whatsapp).with_for_update().first()
        if not account:
            raise ValidationError('Kont Gkach pa jwenn')

        welcome_available = int(getattr(account, 'welcome_balance', 0) or 0)
        if welcome_available <= 0:
            raise ValidationError('Ou pa gen Gkach Welcome disponib.')

        total_available = int(getattr(account, 'gkach_balance', 0) or 0)
        if total_available < amount:
            raise ValidationError(f'Balans ensifisan. Ou gen {total_available} Gkach, ou bezwen {amount}.')

        welcome_used = min(welcome_available, amount)
        regular_used = amount - welcome_used

        account.welcome_balance = max(0, welcome_available - welcome_used)
        account.gkach_balance = total_available - amount
        account.regular_balance = max(0, account.gkach_balance - account.welcome_balance)

        GkachTransaction(
            transaction_id=str(uuid.uuid4()),
            user_whatsapp=whatsapp,
            transaction_type='GKACH_DEBIT',
            amount=amount,
            old_balance=total_available,
            new_balance=account.gkach_balance,
            description=f'Purchase {amount} Gkach with {welcome_used} welcome + {regular_used} regular for product {ad_id}',
            status='completed',
            meta_data=f'{{"source":"purchase","welcome_used":{welcome_used},"regular_used":{regular_used},"product_id":"{ad_id}"}}'
        )

        db.session.commit()
        GkachService._invalidate_balance_cache(whatsapp)
        return {'welcome_used': welcome_used, 'regular_used': regular_used, 'remaining': account.gkach_balance}

    @staticmethod
    def get_or_create_account(whatsapp):
        """Get or create Gkach account for user
        P1 FIX: does NOT auto-commit — caller commits. Composable with other writes."""
        whatsapp = validate_whatsapp(whatsapp)

        account = UserGkach.query.filter_by(user_whatsapp=whatsapp).first()
        if not account:
            account = UserGkach(
                user_whatsapp=whatsapp,
                gkach_balance=0
            )
            db.session.add(account)
            db.session.flush()

        return account
    
    @staticmethod
    def get_balance(whatsapp):
        """Get Gkach balance with caching.

        DEFENSIVE GUARD (fixes "connected users can't load ADS"):
          - Called ONLY for logged-in users from inject_global_data / templates.
            validate_whatsapp OR redis OR missing UserGkach columns → any
            uncaught exception bubbles up into Jinja render → route's outer
            except catches it → EMPTY products=[] returned.
          - NEVER raises — always returns an int (default 0).
        """
        try:
            from app.services.redis_service import RedisService
            from app import redis_client

            # 1) Normalize whatsapp with lenient fallback (never raise)
            normalized = None
            try:
                from app.utils.validators import validate_whatsapp
                normalized = validate_whatsapp(whatsapp)
            except Exception:
                # validate_whatsapp refused the format — try a minimal
                # lenient cleanup ourselves instead of aborting.
                if whatsapp:
                    import re as _re
                    digits = _re.sub(r'[^\d+]', '', str(whatsapp))
                    if len(digits.replace('+', '')) >= 7:
                        normalized = digits if digits.startswith('+') else ('+' + digits)
            if not normalized:
                return 0

            redis_service = None
            try:
                redis_service = RedisService(redis_client)
            except Exception:
                redis_service = None

            # 2) Try cache first (ignore errors)
            if redis_service is not None:
                balance = None
                try:
                    balance = redis_service.get_gkach_balance(normalized)
                except Exception:
                    balance = None
                if balance is not None:
                    try:
                        return int(balance)
                    except (ValueError, TypeError):
                        pass

            # 3) Query database (ignore table/column errors)
            balance = 0
            try:
                from app.models.user_gkach import UserGkach
                account = UserGkach.query.filter_by(user_whatsapp=normalized).first()
                if account is not None:
                    raw = getattr(account, 'gkach_balance', 0)
                    balance = int(raw or 0)
            except Exception:
                balance = 0

            # 4) Cache for 5 minutes (ignore write errors)
            if redis_service is not None:
                try:
                    redis_service.set_gkach_balance(normalized, balance, timeout=300)
                except Exception:
                    pass

            return balance
        except Exception:
            return 0
    
    @staticmethod
    def _invalidate_balance_cache(whatsapp):
        """Helper: invalidate gkach cache after mutation (private, called after outer commit)"""
        try:
            from app.services.redis_service import RedisService
            from app import redis_client
            redis_service = RedisService(redis_client)
            redis_service.invalidate_gkach_balance(whatsapp)
        except Exception:
            pass

    @staticmethod
    def add_balance(whatsapp, amount, description='', transaction_type='credit',
                    _commit=True, transaction_id=None):
        """
        Add Gkach to account
        Thread-safe with database locking.
        P1 FIX: _commit=False by default when used inside compositions.
        """
        whatsapp = validate_whatsapp(whatsapp)
        amount = validate_amount(amount, min_amount=1)

        account = db.session.query(UserGkach).filter_by(
            user_whatsapp=whatsapp
        ).with_for_update().first()

        if not account:
            GkachService.get_or_create_account(whatsapp)
            account = db.session.query(UserGkach).filter_by(
                user_whatsapp=whatsapp
            ).with_for_update().first()

        old_balance = account.gkach_balance
        account.gkach_balance += amount

        transaction = GkachTransaction(
            transaction_id=transaction_id or str(uuid.uuid4()),
            user_whatsapp=whatsapp,
            transaction_type=transaction_type,
            amount=amount,
            old_balance=old_balance,
            new_balance=account.gkach_balance,
            description=description,
            status='completed'
        )
        db.session.add(transaction)

        if _commit:
            db.session.commit()
            GkachService._invalidate_balance_cache(whatsapp)

        return account.gkach_balance

    @staticmethod
    def deduct_balance(whatsapp, amount, description='', transaction_type='debit', _commit=True):
        """
        Deduct Gkach from account
        Thread-safe with database locking.
        P1 FIX: _commit=False by default when used inside compositions.
        """
        whatsapp = validate_whatsapp(whatsapp)
        amount = validate_amount(amount, min_amount=1)

        account = db.session.query(UserGkach).filter_by(
            user_whatsapp=whatsapp
        ).with_for_update().first()

        if not account:
            raise ValidationError("Kont Gkach pa jwenn")

        if account.gkach_balance < amount:
            raise ValidationError(f"Balans ensifisan. Ou gen {account.gkach_balance} Gkach")

        old_balance = account.gkach_balance
        account.gkach_balance -= amount

        transaction = GkachTransaction(
            transaction_id=str(uuid.uuid4()),
            user_whatsapp=whatsapp,
            transaction_type=transaction_type,
            amount=amount,
            old_balance=old_balance,
            new_balance=account.gkach_balance,
            description=description,
            status='completed'
        )
        db.session.add(transaction)

        if _commit:
            db.session.commit()
            GkachService._invalidate_balance_cache(whatsapp)

        return account.gkach_balance

    @staticmethod
    def get_platform_account():
        """Gkach account that receives platform commissions.

        Taken from PLATFORM_GKACH_WHATSAPP, else the configured admin number.
        Raises ValidationError when none is configured: a commission must
        never be debited without being credited somewhere.
        """
        import os
        from flask import current_app
        raw = os.environ.get('PLATFORM_GKACH_WHATSAPP') or current_app.config.get('ADMIN_WHATSAPP')
        if not raw:
            raise ValidationError("Kont plateforme Gkach pa konfigire (PLATFORM_GKACH_WHATSAPP).")
        return validate_whatsapp(raw)

    @staticmethod
    def transfer(from_whatsapp, to_whatsapp, amount, description='', commission_rate=None):
        """
        Transfer Gkach between accounts — ATOMIC (P1 FIX single transaction).
        Optional commission_rate (Decimal 0-1): platform commission deducted from amount,
        so receiver gets amount*(1-commission_rate).
        """
        from_whatsapp = validate_whatsapp(from_whatsapp)
        to_whatsapp = validate_whatsapp(to_whatsapp)
        amount = validate_amount(amount, min_amount=1)

        if from_whatsapp == to_whatsapp:
            raise ValidationError("Pa ka transfere bay tèt ou")

        try:
            platform_whatsapp = None
            commission_amount = 0
            if commission_rate is not None:
                from decimal import Decimal
                commission_amount = int(round(float(amount) * float(commission_rate)))
                if commission_amount < 0:
                    commission_amount = 0

            if commission_amount > 0:
                platform_whatsapp = GkachService.get_platform_account()
                if platform_whatsapp in (from_whatsapp, to_whatsapp):
                    raise ValidationError("Kont plateforme pa ka patisipe nan transfè a.")

            # Lock both accounts in a stable order so two opposite transfers
            # (A->B and B->A) cannot deadlock.
            db.session.query(UserGkach).filter(
                UserGkach.user_whatsapp.in_(sorted({from_whatsapp, to_whatsapp}))
            ).order_by(UserGkach.user_whatsapp).with_for_update().all()

            send_total = amount
            receive_amount = amount - commission_amount

            GkachService.deduct_balance(
                from_whatsapp,
                send_total,
                f"Transfer to {to_whatsapp}: {description}" + (f" (commission {commission_amount} GK)" if commission_amount else ""),
                'transfer_out',
                _commit=False
            )

            if receive_amount > 0:
                GkachService.add_balance(
                    to_whatsapp,
                    receive_amount,
                    f"Transfer from {from_whatsapp}: {description}" + (f" (after commission {commission_amount} GK)" if commission_amount else ""),
                    'transfer_in',
                    _commit=False
                )

            if commission_amount > 0:
                # No try/except: if the commission cannot be credited, the whole
                # transfer rolls back (sender is never debited for nothing).
                GkachService.add_balance(
                    platform_whatsapp,
                    commission_amount,
                    f"Commission on transfer {from_whatsapp}->{to_whatsapp}",
                    'commission',
                    _commit=False
                )

            db.session.commit()
            GkachService._invalidate_balance_cache(from_whatsapp)
            GkachService._invalidate_balance_cache(to_whatsapp)
            if commission_amount > 0:
                GkachService._invalidate_balance_cache(platform_whatsapp)
            return True
        except Exception as e:
            db.session.rollback()
            raise ValidationError(f"Transfer failed: {str(e)}")
    
    @staticmethod
    def get_transactions(whatsapp, limit=50, offset=0):
        """Get user's transaction history"""
        whatsapp = validate_whatsapp(whatsapp)
        
        transactions = GkachTransaction.query.filter_by(
            user_whatsapp=whatsapp
        ).order_by(
            GkachTransaction.created_at.desc()
        ).limit(limit).offset(offset).all()
        
        return [t.to_dict() for t in transactions]
    
    @staticmethod
    def get_transaction_summary(whatsapp):
        """Get transaction summary"""
        whatsapp = validate_whatsapp(whatsapp)
        
        summary = db.session.query(
            GkachTransaction.transaction_type,
            func.count(GkachTransaction.id).label('count'),
            func.sum(GkachTransaction.amount).label('total')
        ).filter_by(
            user_whatsapp=whatsapp,
            status='completed'
        ).group_by(GkachTransaction.transaction_type).all()
        
        return {
            s.transaction_type: {
                'count': s.count,
                'total': s.total or 0
            }
            for s in summary
        }
    
    @staticmethod
    def process_reward(whatsapp, amount, reason=''):
        """Process reward (ad share, referral, etc.)"""
        return GkachService.add_balance(
            whatsapp,
            amount,
            reason,
            'reward'
        )

    @staticmethod
    def request_withdrawal(whatsapp, amount, payment_method='moncash', payout_details='', note=''):
        """
        Request a cash withdrawal (Gkach -> real cash).
        Rules:
          - Min amount = GKACH_WITHDRAW_MIN (default 500 Gkach)
          - Balance must be >= amount
          - Creates a 'withdrawal' GkachTransaction with status='pending'.
          - The actual deduction happens ONLY when Admin approves it.
        """
        from flask import current_app as _ca
        import json as _json

        whatsapp = validate_whatsapp(whatsapp)
        amount = validate_amount(amount, min_amount=1)
        min_withdraw = int(_ca.config.get('GKACH_WITHDRAW_MIN', 500) or 500)
        if amount < min_withdraw:
            raise ValidationError(
                f"Retrait minimòm: {min_withdraw} Gkach. Ou mande {amount}."
            )

        account = db.session.query(UserGkach).filter_by(
            user_whatsapp=whatsapp
        ).with_for_update().first()
        if not account:
            raise ValidationError("Kont Gkach pa jwenn")

        # Pending withdrawals are NOT debited until an admin approves them, so
        # they must be subtracted here or a user can file several requests that
        # together exceed the balance (all would show as "pending").
        pending_total = int(
            db.session.query(func.coalesce(func.sum(GkachTransaction.amount), 0))
            .filter_by(
                user_whatsapp=whatsapp,
                transaction_type='withdrawal',
                status='pending',
            ).scalar() or 0
        )
        available = int(account.gkach_balance) - pending_total
        if available < amount:
            raise ValidationError(
                f"Balans disponib ensifisan. Ou gen {account.gkach_balance} Gkach"
                f" ({pending_total} deja mande nan retri ki an atant), ou vle retire {amount}."
            )

        payment_method = (payment_method or 'moncash').strip().lower()[:20]
        payout_details = (payout_details or '').strip()[:200]
        note = (note or '').strip()[:300]

        meta = {
            'payment_method': payment_method,
            'payout_details': payout_details,
            'note': note,
        }

        tx = GkachTransaction(
            transaction_id=str(uuid.uuid4()),
            user_whatsapp=whatsapp,
            transaction_type='withdrawal',
            amount=amount,
            old_balance=account.gkach_balance,
            new_balance=account.gkach_balance,
            description=f"Demann retriz {amount} Gkach ({payment_method})" + (f" - {note}" if note else ""),
            status='pending',
            meta_data=_json.dumps(meta, ensure_ascii=False),
        )
        db.session.add(tx)
        db.session.commit()
        return tx.transaction_id

    @staticmethod
    def get_pending_withdrawals(limit=100):
        """Admin helper: list all withdrawal requests that are still pending (newest first)."""
        return (
            GkachTransaction.query.filter_by(
                transaction_type='withdrawal',
                status='pending',
            )
            .order_by(GkachTransaction.created_at.desc())
            .limit(limit)
            .all()
        )

    @staticmethod
    def review_withdrawal(transaction_id, action, reviewer_note=''):
        """
        Admin: approve or reject a pending withdrawal.
        action in {'approve', 'reject'}
        Approve → deduct the user's balance (atomic with status update).
        Reject  → just mark status='rejected' and keep meta/reviewer_note.
        """
        import json as _json

        if action not in ('approve', 'reject'):
            raise ValidationError("Aksyon inval id: approve oubyen reject")

        tx = (
            db.session.query(GkachTransaction)
            .filter_by(transaction_id=transaction_id, transaction_type='withdrawal')
            .with_for_update().first()
        )
        if not tx:
            raise ValidationError("Demann retriz pa jwenn")
        if tx.status != 'pending':
            raise ValidationError(f"Demann sa deja trete: status={tx.status}")

        whatsapp = tx.user_whatsapp
        amount = int(tx.amount or 0)
        reviewer_note = (reviewer_note or '').strip()[:300]

        try:
            meta = {}
            if tx.meta_data:
                try:
                    meta = _json.loads(tx.meta_data) if isinstance(tx.meta_data, str) else dict(tx.meta_data)
                except Exception:
                    meta = {}
            meta['reviewer_note'] = reviewer_note

            if action == 'approve':
                account = db.session.query(UserGkach).filter_by(
                    user_whatsapp=whatsapp
                ).with_for_update().first()
                if not account:
                    raise ValidationError("Kont Gkach pa jwenn")
                if account.gkach_balance < amount:
                    # Auto-reject so the request cannot stay 'pending' forever
                    # after the balance was spent elsewhere (e.g. an earlier
                    # request was approved, or a purchase went through).
                    tx.status = 'rejected'
                    tx.description = (
                        f"Demann retriz {amount} Gkach rejete otomatikman: "
                        f"balans {account.gkach_balance} < {amount}"
                    )
                    tx.meta_data = _json.dumps(meta, ensure_ascii=False)
                    db.session.commit()
                    GkachService._invalidate_balance_cache(whatsapp)
                    raise ValidationError(
                        f"Balans kounye a pa ase ({account.gkach_balance} < {amount}). "
                        "Demann lan rejte otomatikman."
                    )

                old = account.gkach_balance
                account.gkach_balance -= amount

                tx.old_balance = old
                tx.new_balance = account.gkach_balance
                tx.status = 'completed'
                tx.description = (
                    f"Retriz {amount} Gkach apwouve"
                    + (f" - {reviewer_note}" if reviewer_note else "")
                )
                tx.meta_data = _json.dumps(meta, ensure_ascii=False)
            else:  # reject
                tx.status = 'rejected'
                tx.description = (
                    f"Demann retriz {amount} Gkach rejete"
                    + (f" - {reviewer_note}" if reviewer_note else "")
                )
                tx.meta_data = _json.dumps(meta, ensure_ascii=False)

            db.session.commit()
            GkachService._invalidate_balance_cache(whatsapp)
            return True
        except ValidationError:
            # Already a user-facing message (e.g. the auto-rejection above,
            # which was committed before raising): do not wrap it.
            db.session.rollback()
            raise
        except Exception as e:
            db.session.rollback()
            raise ValidationError(f"Revizyon retriz echwe: {str(e)}")
    
    @staticmethod
    def process_purchase(buyer_whatsapp, seller_whatsapp, amount, ad_id, delivery_id, donation_amount=0, donation_cause='general'):
        """
        Process purchase transaction with optional charitable donation + buyer cashback.
        Atomic: deduct from buyer, add to seller, process donation if any, cashback to buyer.
        """
        from flask import current_app as _ca
        buyer_whatsapp = validate_whatsapp(buyer_whatsapp)
        seller_whatsapp = validate_whatsapp(seller_whatsapp)
        amount = validate_amount(amount, min_amount=1)

        cashback_pct = float(_ca.config.get('GKACH_CASHBACK_PCT', 2) or 2)
        cashback_amount = 0
        if cashback_pct > 0:
            cashback_amount = int(round(float(amount) * (cashback_pct / 100.0)))
            if cashback_amount < 0:
                cashback_amount = 0
        
        # Validate donation amount
        if donation_amount > 0:
            donation_amount = validate_amount(donation_amount, min_amount=1)
            total_to_deduct = amount + donation_amount
        else:
            total_to_deduct = amount
        
        try:
            # Deduct total (purchase + donation) from buyer
            GkachService.deduct_balance(
                buyer_whatsapp,
                total_to_deduct,
                f"Achte piblisite {ad_id}" + (f" + don {donation_amount} Gkach" if donation_amount > 0 else ""),
                'purchase',
                _commit=False
            )
            
            # Add purchase amount to seller
            GkachService.add_balance(
                seller_whatsapp,
                amount,
                f"Vann piblisite {ad_id}",
                'sale',
                _commit=False
            )

            # Buyer cashback (2% default) on the pre-donation purchase amount
            if cashback_amount > 0:
                GkachService.add_balance(
                    buyer_whatsapp,
                    cashback_amount,
                    f"Cashback {cashback_pct:.0f}% sou achat piblisite {ad_id}",
                    'cashback',
                    _commit=False
                )
            
            # Process donation if any
            if donation_amount > 0:
                # Get or create charity account
                charity_whatsapp = '+509CHARITY'  # Compte caritatif dédié
                charity_account = UserGkach.query.filter_by(user_whatsapp=charity_whatsapp).first()
                if not charity_account:
                    # Create charity account if not exists
                    from app.models.user import User
                    charity_user = User.query.filter_by(whatsapp=charity_whatsapp).first()
                    if not charity_user:
                        charity_user = User(
                            whatsapp=charity_whatsapp,
                            pseudo='CharityFund',
                            name='Fonds Caritatif Glory2Yah',
                            auth_provider='whatsapp',
                            is_active=True
                        )
                        db.session.add(charity_user)
                        db.session.flush()
                    
                    charity_account = UserGkach(
                        user_id=charity_user.id,
                        user_whatsapp=charity_whatsapp,
                        gkach_balance=0
                    )
                    db.session.add(charity_account)
                    db.session.flush()
                
                # Add donation to charity account (use direct DB ops to avoid premature commit)
                charity_account = db.session.query(UserGkach).filter_by(
                    user_whatsapp=charity_whatsapp
                ).with_for_update().first()
                
                old_balance = charity_account.gkach_balance
                charity_account.gkach_balance += donation_amount
                
                # Log charity donation transaction
                charity_tx = GkachTransaction(
                    transaction_id=str(uuid.uuid4()),
                    user_whatsapp=charity_whatsapp,
                    transaction_type='donation',
                    amount=donation_amount,
                    old_balance=old_balance,
                    new_balance=charity_account.gkach_balance,
                    description=f"Don {donation_cause} from {buyer_whatsapp}",
                    status='completed'
                )
                db.session.add(charity_tx)
                
                # Record donation in CharityDonation model
                from app.models.charity import CharityDonation
                donation = CharityDonation(
                    donation_id=str(uuid.uuid4()),
                    donor_whatsapp=buyer_whatsapp,
                    delivery_id=delivery_id,
                    amount_gkach=donation_amount,
                    cause=donation_cause,
                    status='completed',
                    is_anonymous=False
                )
                db.session.add(donation)
            
            # Update transactions with related data
            buyer_tx = GkachTransaction.query.filter_by(
                user_whatsapp=buyer_whatsapp,
                transaction_type='purchase'
            ).order_by(GkachTransaction.created_at.desc()).first()
            
            if buyer_tx:
                buyer_tx.related_user = seller_whatsapp
                buyer_tx.ad_id = ad_id
                buyer_tx.delivery_id = delivery_id
            
            seller_tx = GkachTransaction.query.filter_by(
                user_whatsapp=seller_whatsapp,
                transaction_type='sale'
            ).order_by(GkachTransaction.created_at.desc()).first()
            
            if seller_tx:
                seller_tx.related_user = buyer_whatsapp
                seller_tx.ad_id = ad_id
                seller_tx.delivery_id = delivery_id
            
            db.session.commit()
            GkachService._invalidate_balance_cache(buyer_whatsapp)
            GkachService._invalidate_balance_cache(seller_whatsapp)
            if donation_amount > 0:
                GkachService._invalidate_balance_cache('+509CHARITY')
            return True
        except Exception as e:
            db.session.rollback()
            raise ValidationError(f"Tranzaksyon echwe: {str(e)}")

    @staticmethod
    def _normalize_ip(ip):
        """Canonical text form of an IP (compresses IPv6), or the raw value.

        Invalid/legacy values are returned unchanged so an admin can always
        see and remove them from the block list.
        """
        raw = str(ip or '').strip()
        try:
            return str(ipaddress.ip_address(raw))
        except ValueError:
            return raw

    @staticmethod
    def _is_ip_blocked(ip):
        """Return True if the given client IP is blocked by the Admin.

        Blocked IPs are stored as a comma/newline separated string in
        AdminSettings under the key 'blocked_ips' (managed from the admin panel).
        """
        target = GkachService._normalize_ip(ip)
        if not target:
            return False
        return target in GkachService.get_blocked_ips()

    @staticmethod
    def get_blocked_ips():
        """Return the currently blocked IPs as a normalized, deduplicated list."""
        try:
            from app.models.admin_settings import AdminSettings
            raw = (AdminSettings.get_setting('blocked_ips', '') or '')
            seen = set()
            result = []
            for item in raw.replace('\n', ',').split(','):
                ip = GkachService._normalize_ip(item)
                if ip and ip not in seen:
                    seen.add(ip)
                    result.append(ip)
            return result
        except Exception as exc:
            # Deliberately fail open (keep clicking) but never silently:
            # a broken settings row must be visible in the logs.
            try:
                from flask import current_app
                current_app.logger.warning('blocked_ips read failed: %s', exc)
            except Exception:
                pass
            return []

    @staticmethod
    def set_blocked_ips(ips):
        """Persist the blocked-IP list into AdminSettings as 'blocked_ips'."""
        from app.models.admin_settings import AdminSettings
        clean = []
        seen = set()
        for x in ips:
            ip = GkachService._normalize_ip(x)
            if ip and ip not in seen:
                seen.add(ip)
                clean.append(ip)
        AdminSettings.set_setting('blocked_ips', '\n'.join(clean))
        return clean

    @staticmethod
    def batch_reward_budget_allows(batch, reward):
        """True if paying `reward` more Gkach on this batch stays within budget.

        Budget = GKACH_REWARD_BUDGET_PCT % of the publication fees of the ads in
        the batch. Spent so far = batch.click_rewards (updated under the batch
        row lock). Cap disabled (0) or fees unknown (batch without ads) -> allowed,
        which keeps the previous behaviour.
        """
        from flask import current_app
        from app.models.ad import Ad
        from app.models.batch_ad import BatchAd

        pct = int(current_app.config.get('GKACH_REWARD_BUDGET_PCT', 40) or 0)
        if pct <= 0:
            return True
        rows = (db.session.query(Ad.publish_fee_gkach)
                .join(BatchAd, BatchAd.ad_id == Ad.ad_id)
                .filter(BatchAd.batch_id == batch.batch_id).all())
        if not rows:
            return True
        fees = sum(int(r[0] if r[0] is not None else 1000) for r in rows)
        budget = fees * pct / 100.0
        return (batch.click_rewards or 0) + reward <= budget

    @staticmethod
    def track_batch_click(batch_id, referrer_whatsapp, clicker_whatsapp=None, dedup_key=None, clicker_ip=None, clicker_device=None):
        """Track a UNIQUE click on a shared batch and auto-credit the Admin reward.

        Rules:
          - Each click must come from a UNIQUE person: enforced with the
            BatchClick unique constraint on (batch_id, referrer, clicker).
          - Anti-fraud IP limit: at most GKACH_MAX_CLICKS_PER_IP unique clicks
            are accepted from the same IP for a given (batch, referrer).
          - Anti-fraud device limit: at most GKACH_MAX_CLICKS_PER_DEVICE unique
            clicks accepted from the same browser/device (signed cookie).
          - Admin can block an IP outright (stored in AdminSettings 'blocked_ips').
          - The referrer (the user who SHARED the ad link) is paid automatically
            by the platform/Admin: +GKACH_REWARD_AMOUNT (10) Gkach every
            GKACH_CLICKS_REQUIRED (100) UNIQUE clicks.
          - A user cannot earn from his own click (clicker == referrer is ignored).
        """
        from flask import current_app
        from app.models.batch import Batch
        from app.models.batch_click import BatchClick
        from app.models.gkach_transaction import GkachTransaction

        if not batch_id or not referrer_whatsapp or not clicker_whatsapp:
            return False

        referrer_whatsapp = str(referrer_whatsapp).strip()
        clicker_whatsapp = str(clicker_whatsapp).strip()
        clicker_ip = GkachService._normalize_ip(clicker_ip) if clicker_ip else None
        if not referrer_whatsapp or not clicker_whatsapp:
            return False

        def _reject(reason):
            """Record why a click was refused.

            Rejections used to be completely silent: on CGNAT/mobile networks
            several real people share one public IP, so legitimate clicks were
            dropped with no trace and the sharer stayed stuck below the
            milestone forever. Keep the INFO line so this is auditable.
            """
            try:
                current_app.logger.info(
                    'BATCH CLICK rejected reason=%s batch=%s referrer=%s '
                    'clicker=%s ip=%s device=%s',
                    reason, batch_id, referrer_whatsapp, clicker_whatsapp,
                    clicker_ip or '-', (clicker_device or '-')[:16],
                )
            except Exception:
                pass
            return False

        # Serialize rewards per batch on databases that support row locks.
        batch = Batch.query.filter_by(batch_id=batch_id).with_for_update().first()
        if not batch:
            return _reject('batch_not_found')

        # Blocked-IP check (set by Admin in AdminSettings 'blocked_ips')
        if clicker_ip and GkachService._is_ip_blocked(clicker_ip):
            return _reject('blocked_ip')

        # Guard: the clicker must not be the referrer (no self-reward)
        if clicker_whatsapp == referrer_whatsapp:
            return _reject('self_referral')

        # Determine unique click count for this (batch, referrer)
        query = BatchClick.query.filter_by(
            batch_id=batch_id,
            referrer_whatsapp=referrer_whatsapp,
        )

        # Only count this click if this exact person has NOT already clicked.
        if query.filter_by(clicker_whatsapp=clicker_whatsapp).first():
            return _reject('duplicate_clicker')

        # Anti-fraud IP limit: same IP cannot feed unlimited unique clickers.
        if clicker_ip:
            max_per_ip = int(current_app.config.get('GKACH_MAX_CLICKS_PER_IP', 3) or 3)
            ip_clicks = BatchClick.query.filter_by(
                batch_id=batch_id,
                referrer_whatsapp=referrer_whatsapp,
                clicker_ip=clicker_ip,
            ).count()
            if ip_clicks >= max_per_ip:
                return _reject('ip_limit')

        # Anti-fraud device limit: one browser cannot feed multiple accounts.
        if clicker_device:
            max_per_device = int(current_app.config.get('GKACH_MAX_CLICKS_PER_DEVICE', 1) or 1)
            device_clicks = BatchClick.query.filter_by(
                batch_id=batch_id,
                referrer_whatsapp=referrer_whatsapp,
                clicker_device=clicker_device,
            ).count()
            if device_clicks >= max_per_device:
                return _reject('device_limit')

        # Optional: only OTP-verified phones count as validated clicks.
        if int(current_app.config.get('GKACH_REQUIRE_VERIFIED_CLICKER', 0) or 0):
            from app.models.user import User
            clicker = User.query.filter_by(whatsapp=clicker_whatsapp).first()
            if not clicker or not clicker.phone_verified:
                return _reject('unverified_clicker')

        # Velocity guard: an abnormal burst of unique clicks for one referrer is
        # rejected and logged instead of being rewarded automatically.
        max_per_hour = int(current_app.config.get('GKACH_MAX_CLICKS_PER_HOUR', 60) or 0)
        if max_per_hour > 0:
            from datetime import datetime as _dt, timedelta as _td
            recent = query.filter(BatchClick.created_at >= _dt.utcnow() - _td(hours=1)).count()
            if recent >= max_per_hour:
                return _reject('velocity_limit')

        click = BatchClick(
            batch_id=batch_id,
            referrer_whatsapp=referrer_whatsapp,
            clicker_whatsapp=clicker_whatsapp,
            clicker_ip=clicker_ip,
            clicker_device=clicker_device,
        )
        db.session.add(click)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            if BatchClick.query.filter_by(
                batch_id=batch_id,
                referrer_whatsapp=referrer_whatsapp,
                clicker_whatsapp=clicker_whatsapp,
            ).first():
                return False
            raise

        # Total UNIQUE clicks earned by this referrer on this batch
        unique_clicks = query.count()

        batch.share_count = BatchClick.query.filter_by(batch_id=batch_id).count()

        # Auto-credit by Admin/platform at each configured click milestone.
        required = max(1, int(current_app.config.get('GKACH_CLICKS_REQUIRED', 100) or 100))
        reward = max(1, int(current_app.config.get('GKACH_REWARD_AMOUNT', 10) or 10))
        reward_transaction_id = None

        if unique_clicks > 0 and unique_clicks % required == 0:
            milestone = unique_clicks // required
            reward_transaction_id = str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f'g2y-batch-reward:{batch_id}:{referrer_whatsapp}:{required}:{milestone}',
            ))
            legacy_rewards = GkachTransaction.query.filter_by(
                user_whatsapp=referrer_whatsapp,
                transaction_type='reward',
                status='completed',
            ).filter(
                GkachTransaction.description.like(f'%batch {batch_id}')
            ).count()
            already_paid = GkachTransaction.query.filter_by(
                transaction_id=reward_transaction_id,
            ).first()
            if (milestone > legacy_rewards and not already_paid
                    and not GkachService.batch_reward_budget_allows(batch, reward)):
                current_app.logger.info(
                    'BATCH REWARD withheld reason=budget_exhausted batch=%s referrer=%s milestone=%s',
                    batch_id, referrer_whatsapp, milestone)
                reward_transaction_id = None
            elif milestone > legacy_rewards and not already_paid:
                GkachService.add_balance(
                    referrer_whatsapp,
                    reward,
                    f"Rekonpans Admin: +{reward} Gkach pou {required} klik inik sou batch {batch_id}",
                    'reward',
                    _commit=False,
                    transaction_id=reward_transaction_id,
                )
                batch.click_rewards = (batch.click_rewards or 0) + reward

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            if BatchClick.query.filter_by(
                batch_id=batch_id,
                referrer_whatsapp=referrer_whatsapp,
                clicker_whatsapp=clicker_whatsapp,
            ).first():
                return False
            if reward_transaction_id and GkachTransaction.query.filter_by(
                transaction_id=reward_transaction_id,
            ).first():
                return False
            raise

        if reward_transaction_id:
            GkachService._invalidate_balance_cache(referrer_whatsapp)
        return True
